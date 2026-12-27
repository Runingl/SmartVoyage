# ============================================================
# MCP 行程服务模块
# 功能：把租车、旅游团、旅行保险的查询与预定封装成 MCP 工具，供上层 Agent 调用
# 数据源：
#   租车 / 保险 → 本地 MySQL travel_rag 库的 car_rentals / insurances 表
#   旅游团      → Milvus 向量数据库语义检索（Qwen Embedding 生成查询向量）
# 启动：python -m mcp_server.mcp_trip_server
# 地址：http://127.0.0.1:8003/mcp（MCP 协议端点）
#       http://127.0.0.1:8003/tools（GET，浏览器查看工具清单）
# 返回：{"status": "success" | "no_data" | "error", ...} 的 JSON 字符串
#
# 调用流程图：
#
#   AI 智能体（如 Claude）
#        │
#        ▼
#   ┌──────────────────────────────┐
#   │  MCP Server (端口 8003)       │
#   │  create_trip_mcp_server()     │
#   │  MCPServer("TripTools")       │
#   └──────────────┬───────────────┘
#                  │
#                  ▼
#   query_car_rental / query_tour_group / query_insurance
#   order_car_rental / order_tour_group / order_insurance
#                  │
#        ┌─────────┼──────────────┬─────────────┐
#        │         │              │             │
#     租车/保险  旅游团语义检索    预定类
#        │         │              │
#        ▼         ▼              ▼
#   TripService  search_tour_   聊天不执行预订
#   从连接池借出  groups_in_     返回 input_required
#   MySQL 连接    milvus()       提示，不写任何数据
#   参数化 SQL   ① get_embedding()
#   car_rentals    调 Qwen Embedding API
#   insurances     ② Milvus COSINE
#        │           相似度检索
#        │           ③ 返回旅游团列表
#        └─────────┬──────────────┘
#                  ▼
#   DateEncoder 序列化为 JSON 字符串返回给 AI 智能体
#
#   返回格式示例：
#   {
#     "status": "success",
#     "data": [
#       {
#         "id": 1,
#         "company": "神州租车",
#         "pickup_city": "北京",
#         "return_city": "北京",
#         "pickup_date": "2026-12-31",
#         "car_type": "经济型",
#         "car_model": "大众朗逸",
#         "price_per_day": 228.0,
#         "total_available": 12,
#         "transmission": "自动挡",
#         "seats": 5,
#         "deposit": 3000.0
#       }
#     ]
#   }
#
#   异常情况统一返回 {"status": "error", "message": "..."}
#   日期格式非法、缺少必填参数、数据库不可用、Milvus 或 Embedding 接口失败
#   均走该分支。
# ============================================================

import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import mysql.connector
import requests
from mcp.server.mcpserver import MCPServer
from mysql.connector import pooling
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# 兼容 `python -m mcp_server.mcp_trip_server` 和直接运行本文件两种启动方式
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config
from create_logger import logger
from utils.format import DateEncoder

# 加载全局配置对象
conf = Config()


class EmbeddingUnavailableError(RuntimeError):
    """Embedding 服务不可用或返回结构异常。"""


class RagUnavailableError(RuntimeError):
    """Milvus 连接、加载或检索不可用。"""


def _error_result(error_code: str, message: str) -> str:
    """构造统一错误 JSON，上层按 error_code 区分参数错误与数据源故障。"""
    return json.dumps(
        {"status": "error", "error_code": error_code, "message": message, "data": []},
        ensure_ascii=False,
    )


def _no_data_result(message: str) -> str:
    """构造统一无数据 JSON，始终携带空 data 列表。"""
    return json.dumps(
        {"status": "no_data", "data": [], "message": message},
        ensure_ascii=False,
    )


_pool = None
_pool_lock = threading.Lock()


def _get_pool() -> pooling.MySQLConnectionPool:
    """懒加载进程级 MySQL 连接池：首次查询建立，后续复用池内连接。"""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = pooling.MySQLConnectionPool(
                    pool_name="trip_pool",
                    pool_size=conf.db_pool_size,
                    charset="utf8mb4",
                    **TripService._connection_kwargs(),
                )
    return _pool


def _borrow_connection(pool, wait_seconds: float = 5.0):
    """从池中借出连接；池被瞬时占满时短暂等待重试，避免并发调用直接失败。"""
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return pool.get_connection()
        except mysql.connector.errors.PoolError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _is_valid_date(value: str) -> bool:
    """严格校验日期是否为 YYYY-MM-DD 格式且为真实日历日期。"""
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") == value
    except (TypeError, ValueError):
        return False


def _normalize_optional_text(value) -> str | None:
    """把模型可能传入的 None/null/不限等占位文本归一为空，避免被当成真实筛选条件。"""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in {
        "", "none", "null", "n/a", "na", "any", "all",
        "不限", "不限车型", "不限类型", "未指定", "全部", "任意",
    }:
        return None
    return text


def _validate_order_args(date_value: str, number: int) -> str | None:
    """校验预订类工具的日期和数量参数。"""
    if not _is_valid_date(date_value):
        return _error_result("invalid_date", "日期必须使用 YYYY-MM-DD 格式。")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        return _error_result("invalid_argument", "预订数量必须为大于等于 1 的整数。")
    return None


# 进程级 Milvus 单例连接：避免每次查询 connect 产生 gRPC channel 泄漏和并发覆盖
_milvus_lock = threading.Lock()
_milvus_connected = False


def _milvus_has_connection(connections_obj) -> bool:
    """兼容不同 pymilvus 版本检查 default 连接是否已存在。"""
    checker = getattr(connections_obj, "has_connection", None)
    if not callable(checker):
        return False
    try:
        return bool(checker("default"))
    except Exception:
        return False


def _ensure_milvus_connection(connections_obj) -> None:
    """确保进程级 Milvus 连接存在；首次或断线后加锁重连。"""
    global _milvus_connected
    if _milvus_connected and _milvus_has_connection(connections_obj):
        return
    with _milvus_lock:
        if _milvus_connected and _milvus_has_connection(connections_obj):
            return
        # 先清理可能残留的旧连接，防止覆盖 default handler 导致 channel 泄漏
        if _milvus_has_connection(connections_obj):
            try:
                connections_obj.disconnect("default")
            except Exception:
                pass
        connections_obj.connect(alias="default", host=conf.milvus_host, port=conf.milvus_port)
        _milvus_connected = True


def _reset_milvus_connection(connections_obj) -> None:
    """检索异常后重置连接标记，下次调用重新建连，避免复用坏连接。"""
    global _milvus_connected
    with _milvus_lock:
        try:
            if _milvus_has_connection(connections_obj):
                connections_obj.disconnect("default")
        except Exception:
            pass
        _milvus_connected = False


def get_embedding(text: str) -> list:
    """调用 Qwen Embedding API 生成旅游团语义检索向量。

    参数：
        text: 需要向量化的文本，如 "想看雪山的地方"。

    返回：
        list: 浮点数向量，维度等于 conf.embedding_dim（默认 1024）。
    """
    try:
        conf.require_embedding()
    except Exception as exc:
        logger.error("Embedding 配置缺失: %s", exc)
        raise EmbeddingUnavailableError("Embedding 配置缺失") from exc

    headers = {
        "Authorization": f"Bearer {conf.embedding_api_key}",
        "Content-Type": "application/json",
    }
    # 向量维度必须与 Milvus collection 的 embedding 字段保持一致
    payload = {
        "model": conf.embedding_model,
        "input": [text],
        "dimensions": conf.embedding_dim,
    }
    try:
        response = requests.post(conf.embedding_url, headers=headers, json=payload, timeout=30)
        response.raise_for_status()
        body = response.json()
        embedding = body["data"][0]["embedding"]
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
        logger.error("生成旅游团查询向量失败: %s", exc)
        raise EmbeddingUnavailableError("生成查询向量失败") from exc

    if not isinstance(embedding, list) or len(embedding) != conf.embedding_dim:
        logger.error("Embedding 返回维度异常: 期望 %d", conf.embedding_dim)
        raise EmbeddingUnavailableError("查询向量维度不匹配")
    return embedding


def _parse_departure_dates(value):
    """Milvus JSON 字段可能是 JSON 字符串，解析失败时保留原值兜底。"""
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return value
        return parsed if isinstance(parsed, list) else value
    return value


def search_tour_groups_in_milvus(query_text: str, city: str | None = None, limit: int = 5) -> list:
    """在 Milvus 中按语义相似度检索旅游团。

    工作流程：
        1. 调用 Embedding API 把查询文本转为向量
        2. 复用进程级 Milvus 连接并加载旅游团 Collection
        3. 执行 COSINE 相似度检索，可选按城市过滤
    """
    try:
        from pymilvus import Collection, connections
    except ImportError as exc:
        raise RagUnavailableError("pymilvus 未安装") from exc

    # 先生成查询向量，Embedding 失败时无需访问 Milvus
    vector = get_embedding(query_text)

    try:
        _ensure_milvus_connection(connections)
        collection = Collection(conf.tour_group_name)
        collection.load(timeout=5)

        # 转义城市名中的反斜杠与双引号，避免 Milvus 表达式解析错误
        expr = None
        if city:
            escaped_city = str(city).replace("\\", "\\\\").replace('"', '\\"')
            expr = f'city == "{escaped_city}"'

        results = collection.search(
            data=[vector],
            anns_field="embedding",
            param={"metric_type": "COSINE", "params": {"nprobe": 10}},
            limit=limit,
            output_fields=["tour_id", "tour_name", "city", "days", "price",
                           "total_seats", "remaining_seats", "agency", "rating",
                           "departure_dates", "highlights"],
            expr=expr,
            timeout=10,
        )
    except Exception as exc:
        logger.exception("Milvus 旅游团检索失败: %s", exc)
        _reset_milvus_connection(connections)
        raise RagUnavailableError("旅游团检索服务不可用") from exc

    tour_list = []
    for hits in results:
        for hit in hits:
            entity = hit.entity
            tour_list.append({
                "tour_id": entity.get("tour_id"),
                "tour_name": entity.get("tour_name"),
                "city": entity.get("city"),
                "days": entity.get("days"),
                "price": entity.get("price"),
                "total_seats": entity.get("total_seats"),
                "remaining_seats": entity.get("remaining_seats"),
                "agency": entity.get("agency"),
                "rating": entity.get("rating"),
                "departure_dates": _parse_departure_dates(entity.get("departure_dates")),
                "highlights": entity.get("highlights"),
                # COSINE 度量下 distance 即余弦相似度，越大越相关
                "similarity": round(float(hit.distance), 4),
            })
    return tour_list


class TripService:
    """行程服务：封装租车、旅游团、保险的查询与预定提示。

    MySQL 查询使用连接池：借出连接 → 参数化查询 → close() 归还，
    避免每次请求重新握手，也避免多线程共享同一条连接。
    """

    @staticmethod
    def _connection_kwargs() -> dict:
        """返回完整数据库连接参数，来自 config.get_mysql_config 与 .env 配置。"""
        conf.require_mysql()
        host, user, password, database = conf.get_mysql_config()
        return {
            "host": host,
            "port": conf.db_port,
            "user": user,
            "password": password,
            "database": database,
            "connection_timeout": conf.db_connect_timeout,
        }

    def __init__(self):
        # 启动期先建立连接池，配置错误或数据库不可达在服务启动时就暴露
        self._pool = _get_pool()

    def _execute_query(self, sql: str, params: list = None) -> str:
        """
        执行参数化查询，返回 JSON 字符串。

        参数:
            sql:    SQL 语句，使用 %s 作为参数占位符
            params: 参数列表，按顺序填充 %s 占位符
        """
        conn = None
        cursor = None
        try:
            conn = _borrow_connection(self._pool)
            # dictionary=True 让游标返回字典而不是元组
            cursor = conn.cursor(dictionary=True)
            # %s 占位符由驱动转义，避免 SQL 注入
            cursor.execute(sql, params or [])
            results = cursor.fetchall()

            # 有数据返回 data 列表，无数据返回提示信息；date/Decimal 由 DateEncoder 转换
            return json.dumps(
                {"status": "success", "data": results} if results
                else {"status": "no_data", "data": [], "message": "未找到行程数据，请确认查询条件。"},
                cls=DateEncoder, ensure_ascii=False
            )
        except mysql.connector.Error as exc:
            logger.error(f"行程查询错误: {exc}")
            return _error_result(
                "database_unavailable",
                "行程数据源暂时不可用：数据库连接或查询失败。",
            )
        finally:
            # 游标与连接分别保护：游标关闭失败也必须归还池化连接
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    logger.exception("关闭行程查询游标失败")
            # 池化连接 close() 是归还连接池，不是真正断开
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    logger.exception("归还行程数据库连接失败")

    # ========== 租车查询（MySQL） ==========

    def query_car_rental(
        self,
        pickup_city: str,
        return_city: str,
        date: str,
        car_type: str | None = None,
    ) -> str:
        """查询租车信息：按取车城市、还车城市、取车日期（可选车型）查询 car_rentals 表。"""
        car_type = _normalize_optional_text(car_type)
        logger.info(f"查询租车: {pickup_city} -> {return_city}, {date}, {car_type or '不限车型'}")
        if not _is_valid_date(date):
            return _error_result("invalid_date", "日期必须使用 YYYY-MM-DD 格式。")

        sql = ("SELECT id, company, pickup_city, return_city, pickup_date, car_type, "
               "car_model, price_per_day, total_available, transmission, seats, deposit "
               "FROM car_rentals "
               "WHERE pickup_city = %s AND return_city = %s AND pickup_date = %s")
        params = [pickup_city, return_city, date]
        if car_type:
            sql += " AND car_type = %s"
            params.append(car_type)
        return self._execute_query(sql, params)

    # ========== 旅游团查询（Milvus RAG） ==========

    def query_tour_group(self, query_text: str, city: str | None = None) -> str:
        """查询旅游团：通过 Milvus 向量检索做语义匹配（RAG）。"""
        logger.info(f"查询旅游团: query='{query_text}', city='{city}'")
        if not isinstance(query_text, str) or not query_text.strip():
            return _error_result("invalid_argument", "query_text 不能为空。")
        normalized_city = _normalize_optional_text(city)

        try:
            tour_list = search_tour_groups_in_milvus(query_text.strip(), normalized_city, limit=5)
            if tour_list:
                return json.dumps({"status": "success", "data": tour_list}, ensure_ascii=False)
            message = (
                f"未找到匹配的旅游团。{'请确认城市名称，' if normalized_city else ''}或尝试其他搜索条件。"
            )
            return _no_data_result(message)
        except EmbeddingUnavailableError as exc:
            # 内部细节只写日志，对外返回固定错误码与脱敏提示
            logger.error("旅游团查询向量生成失败: %s", exc)
            return _error_result("embedding_unavailable", "旅游团检索所需的向量服务暂时不可用，请稍后重试。")
        except RagUnavailableError as exc:
            logger.error("旅游团 RAG 查询不可用: %s", exc)
            return _error_result("rag_unavailable", "旅游团检索服务暂时不可用，请稍后重试。")
        except Exception as exc:
            logger.exception("旅游团 RAG 查询未知错误: %s", exc)
            return _error_result("rag_unavailable", "旅游团检索服务暂时不可用，请稍后重试。")

    # ========== 保险查询（MySQL） ==========

    def query_insurance(self, insurance_type: str | None = None) -> str:
        """查询旅行保险产品：按保险类型（可选）查询 insurances 表。"""
        insurance_type = _normalize_optional_text(insurance_type)
        logger.info(f"查询保险: {insurance_type or '不限类型'}")
        sql = ("SELECT id, insurance_type, name, company, coverage, price, "
               "duration_days, max_coverage, medical_coverage, baggage_coverage, flight_delay "
               "FROM insurances")
        params = []
        if insurance_type:
            sql += " WHERE insurance_type = %s"
            params.append(insurance_type)
        return self._execute_query(sql, params)

    # ========== 预定方法（聊天不执行预订，不写任何数据） ==========

    def order_car_rental(self, date: str, car_type: str, number: int) -> str:
        """模拟租车预订：回显提示，不创建订单。"""
        logger.info(f"租车预定请求: {date}, {car_type}, {number}辆")
        invalid = _validate_order_args(date, number)
        if invalid:
            return invalid
        return json.dumps({"status": "input_required", "data": [], "message": "租车预订暂未纳入订单范围，本工具未创建任何订单。"}, ensure_ascii=False)

    def order_tour_group(self, date: str, tour_name: str, number: int) -> str:
        """模拟旅游团报名：回显提示，不创建订单。"""
        logger.info(f"旅游团报名请求: {date}, {tour_name}, {number}人")
        invalid = _validate_order_args(date, number)
        if invalid:
            return invalid
        return json.dumps({"status": "input_required", "data": [], "message": "旅游团预订暂未纳入订单范围，本工具未创建任何订单。"}, ensure_ascii=False)

    def order_insurance(self, insurance_type: str, date: str, number: int) -> str:
        """模拟保险购买：回显提示，不创建订单。"""
        logger.info(f"保险购买请求: {insurance_type}, {date}, {number}份")
        invalid = _validate_order_args(date, number)
        if invalid:
            return invalid
        return json.dumps({"status": "input_required", "data": [], "message": "聊天不执行投保。请在行程方案页确认模拟保障；本工具未创建订单或保险合同。"}, ensure_ascii=False)


def create_trip_mcp_server():
    """
    创建并启动行程 MCP 服务器

    MCP（Model Context Protocol）：一种协议，允许 AI 模型（如 Claude）通过标准接口调用外部工具
    本模块将租车、旅游团、保险的查询与预定提示封装为 MCP 工具，供 AI 智能体调用
    """
    # 创建 MCP 服务实例
    bind_host = os.getenv("TRIP_MCP_BIND_HOST", "127.0.0.1")
    port = int(os.getenv("TRIP_MCP_PORT", "8003"))
    trip_mcp = MCPServer(name="TripTools")

    # 启动期建立数据库连接池，数据库不可达时在服务启动就暴露
    service = TripService()

    # 结构化查询工具
    @trip_mcp.tool(
        name="query_car_rental",
        description="查询租车信息，参数：pickup_city(取车城市), return_city(还车城市), date(日期，格式YYYY-MM-DD), car_type(车型类型，可选：经济型/SUV/豪华型/MPV)"
    )
    def query_car_rental(
        pickup_city: str,
        return_city: str,
        date: str,
        car_type: str | None = None,
    ) -> str:
        """MCP 工具入口：查询取车/还车城市、日期和车型对应的租车库存。"""
        return service.query_car_rental(pickup_city, return_city, date, car_type)

    @trip_mcp.tool(
        name="query_tour_group",
        description="查询旅游团信息（语义搜索），参数：query_text(查询描述，如'想看雪山的地方')，city(城市过滤，可选)"
    )
    def query_tour_group(query_text: str, city: str | None = None) -> str:
        """MCP 工具入口：通过 Milvus RAG 语义检索旅游团产品。"""
        return service.query_tour_group(query_text, city)

    @trip_mcp.tool(
        name="query_insurance",
        description="查询旅行保险产品，参数：insurance_type(保险类型，可选：综合型/意外型/医疗型/境外型)"
    )
    def query_insurance(insurance_type: str | None = None) -> str:
        """MCP 工具入口：查询旅行保险产品，可按保险类型过滤。"""
        return service.query_insurance(insurance_type)

    # 预订类工具：聊天不执行预订，返回提示信息
    @trip_mcp.tool(
        name="order_car_rental",
        description="根据日期、车型和数量预订租车服务。参数：date(租车日期，格式YYYY-MM-DD), car_type(车型，如经济型/SUV/豪华型/MPV), number(租车数量)"
    )
    def order_car_rental(date: str, car_type: str, number: int) -> str:
        """MCP 工具入口：演示租车预订流程。"""
        return service.order_car_rental(date, car_type, number)

    @trip_mcp.tool(
        name="order_tour_group",
        description="根据出发日期、旅游团名称和人数报名旅游团。参数：date(出发日期，格式YYYY-MM-DD), tour_name(旅游团名称，需与查询结果中的团名一致), number(报名人数)"
    )
    def order_tour_group(date: str, tour_name: str, number: int) -> str:
        """MCP 工具入口：演示旅游团报名流程。"""
        return service.order_tour_group(date, tour_name, number)

    @trip_mcp.tool(
        name="order_insurance",
        description="根据保险类型、生效日期和份数购买旅行保险。参数：insurance_type(保险类型，如综合型/意外型/医疗型/境外型), date(生效日期，格式YYYY-MM-DD), number(购买份数)"
    )
    def order_insurance(insurance_type: str, date: str, number: int) -> str:
        """MCP 工具入口：演示旅行保险购买流程。"""
        return service.order_insurance(insurance_type, date, number)

    # 调试入口：浏览器直接打开 http://127.0.0.1:8003/tools 查看已注册的工具清单
    @trip_mcp.custom_route("/tools", methods=["GET"])
    async def list_tools_route(request: Request) -> Response:
        tools = await trip_mcp.list_tools()
        return JSONResponse([
            {"name": tool.name, "description": tool.description, "parameters": tool.input_schema}
            for tool in tools
        ])

    logger.info("=== 行程MCP服务器信息 ===")
    logger.info(f"名称: {trip_mcp.name}")

    # 使用官方 Streamable HTTP 传输启动 MCP 服务
    try:
        print(f"服务器已启动，请访问 http://{bind_host}:{port}/mcp")
        trip_mcp.run(
            transport="streamable-http",
            host=bind_host,
            port=port,
            streamable_http_path="/mcp",
        )
    except Exception:
        logger.exception("行程 MCP 服务器启动失败")
        raise


if __name__ == '__main__':
    create_trip_mcp_server()
