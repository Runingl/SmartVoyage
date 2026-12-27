# ============================================================
# MCP 天气服务模块
# 功能：把天气查询封装成 MCP 工具，供上层 Agent 调用
# 数据源：由 .env 的 weather_source 切换
#   api → 和风天气 v1：城市名先查经纬度，再按经纬度取每日预报
#   db  → 本地 MySQL weather_data 表（由 utils/spider_weather.py 定时入库）
# 启动：python -m mcp_server.mcp_weather_server
# 地址：http://127.0.0.1:8002/mcp（MCP 协议端点）
#       http://127.0.0.1:8002/tools（GET，浏览器查看工具清单）
# 返回：{"status": "success" | "no_data" | "error", ...} 的 JSON 字符串
#
# 调用流程图：
#
#   AI 智能体（如 Claude）
#        │
#        ▼
#   ┌──────────────────────────────┐
#   │  MCP Server (端口 8002)       │
#   │  create_weather_mcp_server()  │
#   │  MCPServer("WeatherTools")    │
#   └──────────────┬───────────────┘
#                  │
#                  ▼
#           query_weather(city, start_date, end_date)
#                  │
#        ┌─────────┴──────────┐
#        │ 检查 weather_source │
#        └─────────┬──────────┘
#                  │
#        ┌─────────┴──────────┐
#        │                    │
#     "api"              其他（"db"）
#        │                    │
#        ▼                    ▼
#   ┌──────────────┐   ┌────────────────────┐
#   │ fetch_weather│   │ WeatherService     │
#   │ _from_api()  │   │ .query_weather()   │
#   └──────┬───────┘   └─────────┬──────────┘
#          │                     │
#          ▼                     ▼
#   ① geo 接口：城市→经纬度   从连接池借出 MySQL 连接
#          │                  SELECT ... FROM weather_data
#          ▼                   WHERE city = ? AND
#   ② v1 每日预报接口：           fx_date BETWEEN ? AND ?
#      /weather/v1/daily/{lat}/{lon}    │
#          │                     ▼
#          ▼                  DateEncoder 序列化为 JSON 字符串
#   ③ 过滤日期范围              close() 归还连接池（finally）
#   ④ 字段名映射，与库表字段一致        │
#          │                     │
#          └──────────┬──────────┘
#                     ▼
#            JSON 字符串返回给 AI 智能体
#
#   返回格式示例：
#   {
#     "status": "success",
#     "data": [
#       {
#         "city": "成都",
#         "fx_date": "2026-04-29",
#         "temp_max": 28,
#         "temp_min": 18,
#         "text_day": "多云",
#         "text_night": "晴",
#         "humidity": 65,
#         "wind_dir_day": "南风",
#         "wind_scale_day": "3级",
#         "precip": 0.0
#       }
#     ]
#   }
#
#   异常情况统一返回 {"status": "error", "message": "..."}
#   日期格式非法、开始日期晚于结束日期、接口请求/解析失败均走该分支。
# ============================================================

import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import mysql.connector
import requests
from mcp.server.mcpserver import MCPServer
from mysql.connector import pooling
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# 兼容 `python -m mcp_server.mcp_weather_server` 和直接运行本文件两种启动方式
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


def _is_valid_date(value: str) -> bool:
    """严格校验 YYYY-MM-DD 格式且为真实日历日期。"""
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") == value
    except (TypeError, ValueError):
        return False


def _validate_weather_query(city: str, start_date: str, end_date: str) -> str | None:
    """校验天气查询参数，返回错误 JSON 字符串；通过校验返回 None。"""
    if not isinstance(city, str) or not city.strip():
        return _error_result("invalid_argument", "城市不能为空。")
    if not _is_valid_date(start_date) or not _is_valid_date(end_date):
        return _error_result("invalid_date", "日期必须使用 YYYY-MM-DD 格式。")
    if start_date > end_date:
        return _error_result("invalid_date", "开始日期不能晚于结束日期。")
    return None


# 和风风向代码 → 中文，与爬虫入库的 wind_dir 口径保持一致
COMPASS_TEXT = {
    "n": "北风", "nne": "北东北风", "ne": "东北风", "ene": "东东北风",
    "e": "东风", "ese": "东东南风", "se": "东南风", "sse": "南东南风",
    "s": "南风", "ssw": "南西南风", "sw": "西南风", "wsw": "西西南风",
    "w": "西风", "wnw": "西西北风", "nw": "西北风", "nnw": "北西北风",
}


def _to_int(value):
    """把浮点或数字字符串收敛成整数，无法转换时返回 None。"""
    if value is None or value == "":
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _qvalue(obj, *path, default=None):
    """按路径取嵌套值，任一层缺失就返回默认值。"""
    current = obj
    for key in path:
        if not isinstance(current, dict):
            return default
        current = current.get(key)
        if current is None:
            return default
    return current


_pool = None
_pool_lock = threading.Lock()


def _get_pool() -> pooling.MySQLConnectionPool:
    """懒加载进程级 MySQL 连接池：首次查询建立，后续复用池内连接。"""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = pooling.MySQLConnectionPool(
                    pool_name="weather_pool",
                    pool_size=conf.db_pool_size,
                    charset="utf8mb4",
                    **WeatherService._connection_kwargs(),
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


class WeatherService:
    """从 MySQL weather_data 表查询天气数据。

    使用 mysql.connector 连接池：查询时从池中借出连接，用完 close() 归还，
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

    def query_weather(self, city: str, start_date: str, end_date: str) -> str:
        """
        参数化查询数据库天气数据，返回 JSON 字符串

        参数：
            city: 城市名称，如 "成都"
            start_date: 开始日期，格式 "YYYY-MM-DD"
            end_date: 结束日期，格式 "YYYY-MM-DD"

        返回：
            JSON 字符串，包含 status（状态）和 data（天气数据列表）
        """
        # 数据库分支同样校验参数，避免非法日期进入 SQL 查询
        validation_error = _validate_weather_query(city, start_date, end_date)
        if validation_error:
            return validation_error

        conn = None
        cursor = None
        try:
            conn = _borrow_connection(self._pool)
            # dictionary=True 让返回结果是字典而不是元组
            cursor = conn.cursor(dictionary=True)
            # %s 占位符由驱动转义，避免 SQL 注入
            sql = ("SELECT city, fx_date, temp_max, temp_min, text_day, text_night, "
                   "humidity, wind_dir_day, wind_scale_day, precip FROM weather_data "
                   "WHERE city = %s AND fx_date BETWEEN %s AND %s ORDER BY fx_date")
            cursor.execute(sql, [city.strip(), start_date, end_date])
            results = cursor.fetchall()

            # 有数据返回 data 列表，无数据返回提示信息；date/Decimal 由 DateEncoder 转换
            return json.dumps(
                {"status": "success", "data": results} if results
                else {"status": "no_data", "data": [], "message": "未找到天气数据，请确认城市和日期。"},
                cls=DateEncoder, ensure_ascii=False
            )
        except mysql.connector.Error as exc:
            logger.error(f"天气查询错误: {exc}")
            return _error_result(
                "database_unavailable",
                "天气数据源暂时不可用：数据库连接或查询失败。",
            )
        finally:
            # 游标与连接分别保护：游标关闭失败也必须归还池化连接
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    logger.exception("关闭天气查询游标失败")
            # 池化连接 close() 是归还连接池，不是真正断开
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    logger.exception("归还天气数据库连接失败")


def _lookup_coordinates(city: str, headers: dict):
    """城市名 → (lat, lon)，查不到返回 None；接口返回非 200 时抛 ValueError。"""
    if not conf.weather_city_lookup_url:
        raise ValueError("未配置 weather_api_host，无法查询城市")

    response = requests.get(
        conf.weather_city_lookup_url,
        headers=headers,
        params={"location": city},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("城市查询响应不是 JSON 对象")

    if str(payload.get("code")) != "200":
        raise ValueError(f"城市查询失败：{payload.get('code', 'unknown')}")

    locations = payload.get("location") or []
    if not isinstance(locations, list) or not locations:
        return None
    first = locations[0]
    if not isinstance(first, dict):
        raise ValueError("城市查询结果结构异常")
    return first.get("lat"), first.get("lon")


def fetch_weather_from_api(city: str, start_date: str, end_date: str) -> str:
    """
    从和风天气 v1 接口获取天气数据

    工作流程：
        1. 用城市名调用 geo 接口取经纬度
        2. 用经纬度调用 /weather/v1/daily 取每日预报（v7 与城市 ID 入参已废弃）
        3. 过滤出指定日期范围，字段名映射为与数据库一致后返回

    参数：
        city: 城市名称，如 "成都"
        start_date: 开始日期，格式 "YYYY-MM-DD"
        end_date: 结束日期，格式 "YYYY-MM-DD"

    返回：
        JSON 字符串，格式与数据库查询一致
    """
    logger.info(f"从和风天气API获取数据: {city}, {start_date} ~ {end_date}")
    validation_error = _validate_weather_query(city, start_date, end_date)
    if validation_error:
        return validation_error

    end = datetime.strptime(end_date, "%Y-%m-%d")
    if not conf.weather_api_key or not conf.weather_api_base_url:
        return _error_result(
            "weather_api_unavailable",
            "未配置天气 API 凭据或地址，无法调用天气接口。",
        )

    headers = {"X-QW-Api-Key": conf.weather_api_key}
    # v1 接口的 days 从今天起算（1-30 天），必须覆盖到 end_date 才能查到未来日期
    today = datetime.now(ZoneInfo(conf.weather_timezone)).date()
    days = min(max((end.date() - today).days + 1, 1), 30)

    try:
        coordinates = _lookup_coordinates(city.strip(), headers)
        if not coordinates:
            return _no_data_result(f"未找到城市：{city.strip()}")
        lat, lon = coordinates

        response = requests.get(
            f"{conf.weather_api_base_url}/weather/v1/daily/{lat}/{lon}",
            headers=headers,
            params={"days": days, "localTime": "true"},
            timeout=15,
        )
        if response.status_code != 200:
            logger.error("天气 API 返回非 200 状态码: %s", response.status_code)
            return _error_result("weather_api_unavailable", "天气接口暂时不可用，请稍后重试。")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("天气接口响应不是 JSON 对象")
        # 和风接口在 HTTP 200 时也可能携带业务错误码
        if payload.get("code") not in (None, "200", 200):
            logger.error("天气 API 返回业务错误码: %s", payload.get("code"))
            return _error_result("weather_api_unavailable", "天气接口返回业务错误，请稍后重试。")
        days_data = payload.get("days")
        if not isinstance(days_data, list):
            raise ValueError("天气接口响应缺少 days 列表")

        results = []
        for day in days_data:
            if not isinstance(day, dict):
                continue
            # 预报日期形如 2026-12-25T00:00+08:00，取日期部分后按字符串比较即可
            fx_date = (day.get("forecastStartTime") or "")[:10]
            if not fx_date or not (start_date <= fx_date <= end_date):
                continue

            daytime = day.get("daytime") or {}
            nighttime = day.get("nighttime") or {}
            wind = daytime.get("wind") or {}
            direction = wind.get("direction") or {}
            humidity = daytime.get("humidity")

            results.append({
                "city": city.strip(),
                "fx_date": fx_date,
                "temp_max": _to_int(_qvalue(day, "temperatureMax", "value")),
                "temp_min": _to_int(_qvalue(day, "temperatureMin", "value")),
                "text_day": _qvalue(daytime, "condition", "text", default=""),
                "text_night": _qvalue(nighttime, "condition", "text", default=""),
                # v1 湿度是 0-1 小数，统一换算成百分比
                "humidity": _to_int(humidity * 100) if humidity is not None else None,
                "wind_dir_day": COMPASS_TEXT.get(direction.get("compass"), ""),
                "wind_scale_day": f"{wind.get('scale')}级" if wind.get("scale") is not None else "",
                "precip": _qvalue(daytime, "precipitation", "amount", "value"),
            })
    except requests.RequestException as exc:
        logger.error(f"天气 API 请求失败: {exc}")
        return _error_result("weather_api_unavailable", "天气接口请求失败，请稍后重试。")
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        logger.error(f"天气 API 响应解析失败: {exc}")
        return _error_result("weather_api_unavailable", "天气接口返回数据异常，请稍后重试。")

    if results:
        return json.dumps({"status": "success", "data": results}, ensure_ascii=False)
    return _no_data_result("未找到天气数据。")


def create_weather_mcp_server():
    """
    创建并启动天气 MCP 服务器

    MCP（Model Context Protocol）：一种协议，允许 AI 模型（如 Claude）通过标准接口调用外部工具
    本模块将天气查询功能封装为 MCP 工具，供 AI 智能体调用
    """
    # 创建 MCP 服务实例
    bind_host = os.getenv("WEATHER_MCP_BIND_HOST", "127.0.0.1")
    port = int(os.getenv("WEATHER_MCP_PORT", "8002"))
    weather_mcp = MCPServer(name="WeatherTools")

    # API 数据源不依赖 MySQL，只有数据库模式才实例化服务
    service = WeatherService() if conf.weather_source == "db" else None

    # 使用 @tool 装饰器注册 MCP 工具，description 明确约束日期格式
    @weather_mcp.tool(
        name="query_weather",
        description="查询天气数据，参数：city(城市), start_date(开始日期YYYY-MM-DD), end_date(结束日期YYYY-MM-DD)"
    )
    def query_weather(city: str, start_date: str, end_date: str) -> str:
        """
        MCP 工具入口函数：根据配置选择从数据库或 API 获取天气数据

        参数：
            city: 城市名称，如 "成都"
            start_date: 开始日期，格式 "YYYY-MM-DD"
            end_date: 结束日期，格式 "YYYY-MM-DD"

        返回：
            JSON 字符串，包含天气数据
        """
        logger.info(f"执行天气查询: {city}, {start_date} ~ {end_date}")

        # 两个数据源入口统一校验，保证参数错误返回 invalid_argument / invalid_date
        validation_error = _validate_weather_query(city, start_date, end_date)
        if validation_error:
            return validation_error
        if conf.weather_source == "api":
            return fetch_weather_from_api(city, start_date, end_date)
        return service.query_weather(city, start_date, end_date)

    # 调试入口：浏览器直接打开 http://127.0.0.1:8002/tools 查看已注册的工具清单
    @weather_mcp.custom_route("/tools", methods=["GET"])
    async def list_tools_route(request: Request) -> Response:
        tools = await weather_mcp.list_tools()
        return JSONResponse([
            {"name": tool.name, "description": tool.description, "parameters": tool.input_schema}
            for tool in tools
        ])

    logger.info("=== 天气MCP服务器信息 ===")
    logger.info(f"名称: {weather_mcp.name}")

    # 使用官方 Streamable HTTP 传输启动 MCP 服务
    try:
        print(f"服务器已启动，请访问 http://{bind_host}:{port}/mcp")
        weather_mcp.run(
            transport="streamable-http",
            host=bind_host,
            port=port,
            streamable_http_path="/mcp",
        )
    except Exception:
        logger.exception("天气 MCP 服务器启动失败")
        raise


if __name__ == '__main__':
    create_weather_mcp_server()
