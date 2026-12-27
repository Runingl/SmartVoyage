# ============================================================
# MCP 票务服务模块
# 功能：把火车票 / 机票 / 演唱会票的查询与预定封装成 MCP 工具，供上层 Agent 调用
# 数据源：本地 MySQL travel_rag 库的 train_tickets / flight_tickets /
#         concert_tickets 表（表中为模拟数据，由 sql/insert_dec31_data.sql 预置）
# 启动：python -m mcp_server.mcp_ticket_server
# 地址：http://127.0.0.1:8001/mcp（MCP 协议端点）
#       http://127.0.0.1:8001/tools（GET，浏览器查看工具清单）
# 返回：{"status": "success" | "no_data" | "error", ...} 的 JSON 字符串
#
# 调用流程图：
#
#   AI 智能体（如 Claude）
#        │
#        ▼
#   ┌──────────────────────────────┐
#   │  MCP Server (端口 8001)       │
#   │  create_ticket_mcp_server()   │
#   │  MCPServer("TicketTools")     │
#   └──────────────┬───────────────┘
#                  │
#                  ▼
#      query_train / query_flight / query_concert
#      order_train / order_flight / order_concert
#                  │
#        ┌─────────┴──────────┐
#        │                    │
#      查询类                预定类
#        │                    │
#        ▼                    ▼
#   TicketService        聊天不执行预订
#   从连接池借出连接       直接返回 input_required
#   参数化 SQL 查询        提示，不写任何数据
#   train_tickets 等三表       │
#        │                    │
#        └─────────┬──────────┘
#                  ▼
#   DateEncoder 序列化为 JSON 字符串返回给 AI 智能体
#
#   返回格式示例：
#   {
#     "status": "success",
#     "data": [
#       {
#         "id": 1,
#         "departure_city": "北京",
#         "arrival_city": "成都",
#         "departure_time": "2026-12-31 08:00:00",
#         "arrival_time": "2026-12-31 20:00:00",
#         "train_number": "G351",
#         "seat_type": "二等座",
#         "price": 796.0,
#         "remaining_seats": 128
#       }
#     ]
#   }
#
#   异常情况统一返回 {"status": "error", "message": "..."}
#   日期格式非法、缺少必填参数、数据库不可用均走该分支。
# ============================================================

import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import mysql.connector
from mcp.server.mcpserver import MCPServer
from mysql.connector import pooling
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# 兼容 `python -m mcp_server.mcp_ticket_server` 和直接运行本文件两种启动方式
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config
from create_logger import logger
from utils.format import DateEncoder

# 加载全局配置对象
conf = Config()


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
                    pool_name="ticket_pool",
                    pool_size=conf.db_pool_size,
                    charset="utf8mb4",
                    **TicketService._connection_kwargs(),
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


def _date_range(value: str) -> tuple[str, str]:
    """把 YYYY-MM-DD 转为半开区间 [当天 00:00, 次日 00:00)，便于使用时间索引。"""
    start = datetime.strptime(value, "%Y-%m-%d")
    end = start + timedelta(days=1)
    return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


def _normalize_optional_text(value) -> str | None:
    """把模型可能传入的 None/null/不限等占位文本归一为空，避免被当成真实筛选条件。"""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in {
        "", "none", "null", "n/a", "na", "any", "all",
        "不限", "不限座位", "不限舱位", "不限票类型", "不限类型", "未指定", "全部", "任意",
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


class TicketService:
    """票务服务：封装火车票、机票、演唱会票的查询与预定提示。

    查询使用 mysql.connector 连接池：借出连接 → 参数化查询 → close() 归还，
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
        执行参数化查询的通用方法，返回 JSON 字符串

        参数:
            sql:    SQL 语句，使用 %s 作为参数占位符
            params: 参数列表，按顺序填充 %s 占位符

        返回:
            JSON 字符串，包含三种可能的结构：
              - {"status": "success", "data": [...]}       查询到数据
              - {"status": "no_data", "message": "..."}    无匹配数据
              - {"status": "error", "message": "..."}      数据库异常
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
            if results:
                return json.dumps(
                    {"status": "success", "data": results},
                    cls=DateEncoder, ensure_ascii=False
                )
            return _no_data_result("未找到票务数据，请确认查询条件。")
        except mysql.connector.Error as exc:
            logger.error(f"票务查询错误: {exc}")
            return _error_result(
                "database_unavailable",
                "票务数据源暂时不可用：数据库连接或查询失败。",
            )
        finally:
            # 游标与连接分别保护：游标关闭失败也必须归还池化连接
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    logger.exception("关闭票务查询游标失败")
            # 池化连接 close() 是归还连接池，不是真正断开
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    logger.exception("归还票务数据库连接失败")

    def query_train(
        self,
        departure_city: str,
        arrival_city: str,
        date: str,
        seat_type: str | None = None,
    ) -> str:
        """
        查询火车票：按出发城市、到达城市、出发日期（可选座位类型）查询 train_tickets 表。

        返回 JSON 字符串，包含车次、时间、价格、余票等信息
        """
        seat_type = _normalize_optional_text(seat_type)
        logger.info(f"查询火车票: {departure_city} -> {arrival_city}, {date}, {seat_type or '不限座位'}")
        if not _is_valid_date(date):
            return _error_result("invalid_date", "日期必须使用 YYYY-MM-DD 格式。")

        start_time, next_day = _date_range(date)
        sql = ("SELECT id, departure_city, arrival_city, departure_time, arrival_time, "
               "train_number, seat_type, price, remaining_seats FROM train_tickets "
               "WHERE departure_city = %s AND arrival_city = %s "
               "AND departure_time >= %s AND departure_time < %s")
        params = [departure_city, arrival_city, start_time, next_day]
        if seat_type:
            sql += " AND seat_type = %s"
            params.append(seat_type)
        return self._execute_query(sql, params)

    def query_flight(
        self,
        departure_city: str,
        arrival_city: str,
        date: str,
        cabin_type: str | None = None,
    ) -> str:
        """
        查询机票：按出发城市、到达城市、出发日期（可选舱位类型）查询 flight_tickets 表。

        返回 JSON 字符串，包含航班号、时间、价格、余票等信息
        """
        cabin_type = _normalize_optional_text(cabin_type)
        logger.info(f"查询机票: {departure_city} -> {arrival_city}, {date}, {cabin_type or '不限舱位'}")
        if not _is_valid_date(date):
            return _error_result("invalid_date", "日期必须使用 YYYY-MM-DD 格式。")

        start_time, next_day = _date_range(date)
        sql = ("SELECT id, departure_city, arrival_city, departure_time, arrival_time, "
               "flight_number, cabin_type, price, remaining_seats FROM flight_tickets "
               "WHERE departure_city = %s AND arrival_city = %s "
               "AND departure_time >= %s AND departure_time < %s")
        params = [departure_city, arrival_city, start_time, next_day]
        if cabin_type:
            sql += " AND cabin_type = %s"
            params.append(cabin_type)
        return self._execute_query(sql, params)

    def query_concert(
        self,
        city: str,
        artist: str,
        date: str,
        ticket_type: str | None = None,
    ) -> str:
        """
        查询演唱会票：按城市、艺人、演出日期（可选票类型）查询 concert_tickets 表。

        返回 JSON 字符串，包含艺人、场馆、时间、票价、余票等信息
        """
        ticket_type = _normalize_optional_text(ticket_type)
        logger.info(f"查询演唱会票: {city}, {artist}, {date}, {ticket_type or '不限票类型'}")
        if not _is_valid_date(date):
            return _error_result("invalid_date", "日期必须使用 YYYY-MM-DD 格式。")

        start_time, next_day = _date_range(date)
        sql = ("SELECT id, artist, city, venue, start_time, end_time, "
               "ticket_type, price, remaining_seats FROM concert_tickets "
               "WHERE city = %s AND artist = %s "
               "AND start_time >= %s AND start_time < %s")
        params = [city, artist, start_time, next_day]
        if ticket_type:
            sql += " AND ticket_type = %s"
            params.append(ticket_type)
        return self._execute_query(sql, params)

    # --------------------------------------------------------
    # 预定方法（模拟实现：聊天不执行预订，不写任何数据）
    # --------------------------------------------------------

    def order_train(self, departure_date: str, train_number: str, seat_type: str, number: int) -> str:
        """模拟火车票预定：回显提示，不创建订单。"""
        logger.info(f"火车票预定请求: {train_number}, {departure_date}, {seat_type}, {number}张")
        invalid = _validate_order_args(departure_date, number)
        if invalid:
            return invalid
        return json.dumps({"status": "input_required", "data": [], "message": "聊天不执行预订。请在行程方案页核对报价，再确认创建模拟订单；本工具未创建任何订单。"}, ensure_ascii=False)

    def order_flight(self, departure_date: str, flight_number: str, cabin_type: str, number: int) -> str:
        """模拟机票预定：回显提示，不创建订单。"""
        logger.info(f"机票预定请求: {flight_number}, {departure_date}, {cabin_type}, {number}张")
        invalid = _validate_order_args(departure_date, number)
        if invalid:
            return invalid
        return json.dumps({"status": "input_required", "data": [], "message": "聊天不执行预订。请在行程方案页核对报价，再确认创建模拟订单；本工具未创建任何订单。"}, ensure_ascii=False)

    def order_concert(self, start_date: str, artist: str, venue: str, ticket_type: str, number: int) -> str:
        """模拟演唱会票预定：回显提示，不创建订单。"""
        logger.info(f"演唱会票预定请求: {artist}, {start_date}, {venue}, {ticket_type}, {number}张")
        invalid = _validate_order_args(start_date, number)
        if invalid:
            return invalid
        return json.dumps({"status": "input_required", "data": [], "message": "演唱会预订暂未纳入订单范围，本工具未创建任何订单。"}, ensure_ascii=False)


def create_ticket_mcp_server():
    """
    创建并启动票务 MCP 服务器

    MCP（Model Context Protocol）：一种协议，允许 AI 模型（如 Claude）通过标准接口调用外部工具
    本模块将票务查询与预定提示封装为 MCP 工具，供 AI 智能体调用
    """
    # 创建 MCP 服务实例
    bind_host = os.getenv("TICKET_MCP_BIND_HOST", "127.0.0.1")
    port = int(os.getenv("TICKET_MCP_PORT", "8001"))
    ticket_mcp = MCPServer(name="TicketTools")

    # 启动期建立数据库连接池，数据库不可达时在服务启动就暴露
    service = TicketService()

    # 查询类工具：Agent 根据工具描述自动生成参数并调用对应方法
    @ticket_mcp.tool(
        name="query_train",
        description="查询火车票信息，参数：departure_city(出发城市), arrival_city(到达城市), date(日期), seat_type(座位类型，可选)"
    )
    def query_train(
        departure_city: str,
        arrival_city: str,
        date: str,
        seat_type: str | None = None,
    ) -> str:
        """MCP 工具入口：查询指定日期的火车票余票和价格。"""
        return service.query_train(departure_city, arrival_city, date, seat_type)

    @ticket_mcp.tool(
        name="query_flight",
        description="查询机票信息，参数：departure_city(出发城市), arrival_city(到达城市), date(日期), cabin_type(舱位类型，可选)"
    )
    def query_flight(
        departure_city: str,
        arrival_city: str,
        date: str,
        cabin_type: str | None = None,
    ) -> str:
        """MCP 工具入口：查询指定日期的航班余票和舱位价格。"""
        return service.query_flight(departure_city, arrival_city, date, cabin_type)

    @ticket_mcp.tool(
        name="query_concert",
        description="查询演唱会票信息，参数：city(城市), artist(艺人), date(日期), ticket_type(票类型，可选)"
    )
    def query_concert(
        city: str,
        artist: str,
        date: str,
        ticket_type: str | None = None,
    ) -> str:
        """MCP 工具入口：查询城市、艺人、日期对应的演唱会票。"""
        return service.query_concert(city, artist, date, ticket_type)

    # 预订类工具：聊天不执行预订，返回提示信息
    @ticket_mcp.tool(
        name="order_train",
        description="根据车次号、日期、座位类型和数量预定火车票。参数：train_number(车次号，如G123), departure_date(出发日期，格式YYYY-MM-DD), seat_type(座位类型，如二等座/一等座/商务座), number(订票数量)"
    )
    def order_train(departure_date: str, train_number: str, seat_type: str, number: int) -> str:
        """MCP 工具入口：演示火车票预订流程。"""
        return service.order_train(departure_date, train_number, seat_type, number)

    @ticket_mcp.tool(
        name="order_flight",
        description="根据航班号、日期、舱位类型和数量预定机票。参数：flight_number(航班号，如CA4101), departure_date(出发日期，格式YYYY-MM-DD), cabin_type(舱位类型，如经济舱/商务舱/头等舱), number(订票数量)"
    )
    def order_flight(departure_date: str, flight_number: str, cabin_type: str, number: int) -> str:
        """MCP 工具入口：演示机票预订流程。"""
        return service.order_flight(departure_date, flight_number, cabin_type, number)

    @ticket_mcp.tool(
        name="order_concert",
        description="根据艺人、日期、场馆、票类型和数量预定演唱会门票。参数：artist(艺人/乐队名), start_date(演出日期，格式YYYY-MM-DD), venue(演出场馆名), ticket_type(票类型，如VIP/普通票), number(订票数量)"
    )
    def order_concert(start_date: str, artist: str, venue: str, ticket_type: str, number: int) -> str:
        """MCP 工具入口：演示演唱会票预订流程。"""
        return service.order_concert(start_date, artist, venue, ticket_type, number)

    # 调试入口：浏览器直接打开 http://127.0.0.1:8001/tools 查看已注册的工具清单
    @ticket_mcp.custom_route("/tools", methods=["GET"])
    async def list_tools_route(request: Request) -> Response:
        tools = await ticket_mcp.list_tools()
        return JSONResponse([
            {"name": tool.name, "description": tool.description, "parameters": tool.input_schema}
            for tool in tools
        ])

    logger.info("=== 票务MCP服务器信息 ===")
    logger.info(f"名称: {ticket_mcp.name}")

    # 使用官方 Streamable HTTP 传输启动 MCP 服务
    try:
        print(f"服务器已启动，请访问 http://{bind_host}:{port}/mcp")
        ticket_mcp.run(
            transport="streamable-http",
            host=bind_host,
            port=port,
            streamable_http_path="/mcp",
        )
    except Exception:
        logger.exception("票务 MCP 服务器启动失败")
        raise


if __name__ == '__main__':
    create_ticket_mcp_server()
