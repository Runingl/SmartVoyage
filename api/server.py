"""SmartVoyage 后端 API 服务（FastAPI）。

适配当前单用户架构：
    用户请求 → FastAPI → ChatService（意图识别 / 规划 / A2A 专家调用 / 记忆持久化）
    本文件只负责 HTTP 协议、请求校验、并发保护与响应封装，不包含业务逻辑。

启动方式（在项目根目录执行）：
    python -m api.server
或：
    uvicorn api.server:app --host 127.0.0.1 --port 8080

环境变量：
    SMARTVOYAGE_API_HOST  监听地址，默认 127.0.0.1
    SMARTVOYAGE_API_PORT  监听端口，默认 8080

主要接口：
    GET  /                         静态首页（存在 static/index.html 时返回，否则返回服务信息）
    GET  /api/health               服务健康检查
    GET  /api/config               非敏感运行配置与 Agent 卡片
    GET  /api/health/dependencies  MySQL / Milvus / MCP / A2A 依赖连通性检查
    GET  /api/agents               已注册 A2A 专家卡片列表
    GET  /api/agents/tools         提示词可读的专家工具清单
    POST /api/chat                 非流式对话
    POST /api/chat/stream          流式对话（SSE，按分片返回同一结果）
    GET  /api/memory               当前记忆状态摘要
    POST /api/memory/clear         清空记忆（内存 + MySQL）
    POST /api/memory/profile       更新用户偏好
    GET  /api/runs                 最近执行记录列表
    GET  /api/runs/{run_id}        单次执行记录详情（含轨迹）
"""
from __future__ import annotations

# ruff: noqa: E402

import asyncio
import copy
import json
import os
import socket
import sys
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import pytz
import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

# 将项目根目录加入 sys.path，保证 `python api/server.py` 和 `python -m api.server` 都能运行
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config
from create_logger import logger

if TYPE_CHECKING:
    # 仅用于类型检查，运行时在 lifespan 内延迟导入，避免导入即加载 LangChain/数据库
    from agent.service import ChatService

conf = Config()
_TZ = pytz.timezone(conf.weather_timezone)
STATIC = PROJECT_ROOT / "static"
API_VERSION = "1.0.0"
MAX_BODY_BYTES = 65536
# SSE 参数：推理过程中实时下发阶段进度，结果生成后再按固定大小分片回放打字机效果
STREAM_CHUNK_SIZE = 24
STREAM_CHUNK_DELAY_SECONDS = 0.02


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChatRequest(StrictModel):
    message: str = Field(min_length=1, max_length=4000)
    # 单用户单会话模式下不需要 conversation_id，保留可选字段兼容旧调用方透传
    conversation_id: str | None = Field(default=None, max_length=100)


class ProfileRequest(StrictModel):
    profile: dict[str, str] = Field(default_factory=dict, max_length=20)
    conversation_id: str | None = Field(default=None, max_length=100)


class APIError(Exception):
    """业务层可预期的 HTTP 错误，统一转换为错误响应。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def ok(data=None):
    """统一成功响应结构。"""
    return {"status": "success", "data": data}


def _uid(prefix: str) -> str:
    """生成短 ID，用于请求追踪与执行记录。"""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _now_str() -> str:
    """返回当前上海时间字符串。"""
    return datetime.now(_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _check_tcp(host: str, port: int, timeout: float = 1.0) -> bool:
    """检测目标 TCP 端口是否可连接，用于依赖健康检查。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _check_url(url: str, timeout: float = 1.0) -> bool:
    """解析 URL 并检测对应主机端口是否可连接。"""
    try:
        parsed = urlparse(url if "://" in url else f"http://{url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return _check_tcp(host, port, timeout=timeout)
    except (ValueError, OSError):
        return False


def _dependency_health(service: ChatService) -> dict:
    """检查当前项目依赖的 MySQL、Milvus、MCP 与 A2A 服务连通性。"""
    checks = {
        "mysql": {
            "ok": _check_tcp(conf.db_host, conf.db_port),
            "host": conf.db_host,
            "port": conf.db_port,
        },
        "milvus": {
            "ok": _check_tcp(conf.milvus_host, conf.milvus_port),
            "host": conf.milvus_host,
            "port": conf.milvus_port,
        },
        "mcp_servers": {},
        "a2a_agents": {},
    }

    mcp_default_ports = {"ticket": "8001", "weather": "8002", "trip": "8003"}
    for name, default_port in mcp_default_ports.items():
        prefix = name.upper()
        # 优先使用完整 MCP URL，未配置时再回退到 127.0.0.1 + 端口
        url = (
            os.getenv(f"{prefix}_MCP_URL")
            or f"http://127.0.0.1:{os.getenv(f'{prefix}_MCP_PORT', default_port)}"
        ).rstrip("/")
        checks["mcp_servers"][name] = {"ok": _check_url(url), "url": url}

    for name, url in service.agent_registry.agent_urls.items():
        checks["a2a_agents"][name] = {"ok": _check_url(url), "url": url}

    all_ok = (
        checks["mysql"]["ok"]
        and checks["milvus"]["ok"]
        and all(item["ok"] for item in checks["mcp_servers"].values())
        and all(item["ok"] for item in checks["a2a_agents"].values())
    )
    return {"status": "ok" if all_ok else "degraded", "checks": checks}


def create_app(persistent_memory: bool = True, chat_service: ChatService | None = None) -> FastAPI:
    """创建 FastAPI 应用并装配 ChatService、并发锁与执行记录。

    未传入 chat_service 时延迟到 lifespan 启动阶段再导入并初始化，
    避免仅导入 api.server 模块就加载 LangChain、初始化 MySQL 和恢复记忆。
    测试可传入 fake chat_service 直接跳过真实初始化。
    """
    service = chat_service

    def _get_service() -> ChatService:
        """获取已初始化的 ChatService；未初始化时返回 503。"""
        if service is None:
            raise APIError("service_not_ready", "服务尚未初始化，请稍后重试", 503)
        return service

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal service
        if service is None:
            from agent.service import ChatService as _ChatService

            service = _ChatService(persistent_memory=persistent_memory)
            _app.state.chat_service = service
        agents = await asyncio.to_thread(service.get_agent_cards)
        logger.info(
            "SmartVoyage API 启动: 单用户模式, 持久化记忆=%s, 专家 Agent 数=%d",
            persistent_memory,
            len(agents),
        )
        yield
        logger.info("SmartVoyage API 已停止")

    app = FastAPI(title="SmartVoyage · 智能旅行助手", version=API_VERSION, lifespan=lifespan)
    app.state.chat_service = service
    app.state.persistent_memory = persistent_memory
    app.state.chat_lock = asyncio.Lock()
    app.state.runs = deque(maxlen=100)
    # 持有流式对话后台任务的强引用，避免客户端断开后任务被垃圾回收
    app.state.stream_tasks = set()

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        request_id = _uid("req")
        start = time.monotonic()
        length = request.headers.get("content-length", "0")
        # API 只接受小体积 JSON；同时限制真实流式读取大小，避免绕过 Content-Length。
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            try:
                declared = int(length)
            except ValueError:
                return JSONResponse(
                    {"status": "error", "code": "invalid_length", "message": "请求格式错误"}, 400
                )
            if declared > MAX_BODY_BYTES:
                return JSONResponse(
                    {"status": "error", "code": "body_too_large", "message": "请求内容过长"}, 413
                )
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_BODY_BYTES:
                    return JSONResponse(
                        {"status": "error", "code": "body_too_large", "message": "请求内容过长"}, 413
                    )
            request._body = bytes(body)
        response = await call_next(request)
        response.headers.update({
            "X-Request-ID": request_id,
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        })
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        logger.info(
            "%s %s %s %s %dms",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            round((time.monotonic() - start) * 1000),
        )
        return response

    @app.exception_handler(APIError)
    async def api_error_handler(_request, exc):
        return JSONResponse(
            {"status": "error", "code": exc.code, "message": exc.message}, exc.status
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_request, exc):
        # 不回显密码、完整请求体或全部输入字段，避免敏感信息泄漏。
        errors = [
            {"field": ".".join(map(str, error["loc"])), "message": error["msg"]}
            for error in exc.errors()
        ]
        return JSONResponse(
            {"status": "error", "code": "validation_error", "message": "请检查填写内容", "errors": errors},
            422,
        )

    @app.exception_handler(Exception)
    async def unexpected_handler(_request, exc):
        logger.exception(f"API 未处理异常: {exc}")
        return JSONResponse(
            {"status": "error", "code": "internal_error", "message": "服务内部错误，请稍后重试"},
            500,
        )

    if STATIC.exists():
        app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index():
        index_file = STATIC / "index.html"
        if index_file.is_file():
            return FileResponse(index_file)
        return ok({
            "service": "SmartVoyage",
            "version": API_VERSION,
            "docs": "/docs",
            "message": "后端 API 已启动；如需页面请放置 static/index.html。",
        })

    @app.get("/api/health")
    def health():
        return {
            "status": "ok",
            "version": API_VERSION,
            "mode": "single-user",
            "persistent_memory": persistent_memory,
            "agents": len(_get_service().get_agent_cards()),
        }

    @app.get("/api/config")
    def config():
        return ok({
            "mode": "single-user",
            "version": API_VERSION,
            "model": conf.model_name,
            "persistent_memory": persistent_memory,
            "weather_timezone": conf.weather_timezone,
            "supported_intents": list(conf.intent.keys()) + ["attraction", "out_of_scope"],
            "agents": _get_service().get_agent_cards(),
            "notice": "当前为单用户单会话模式，记忆持久化到 MySQL（连接不可用时降级为内存）。",
        })

    @app.get("/api/health/dependencies")
    def dependency_health():
        return ok(_dependency_health(_get_service()))

    @app.get("/api/agents")
    def agents():
        return ok(_get_service().get_agent_cards())

    @app.get("/api/agents/tools")
    def agent_tools():
        return ok({"tools": _get_service().get_available_tools()})

    async def _execute_chat(message: str, on_progress=None, on_text=None):
        """在并发锁保护下调用 ChatService，并记录一次执行轨迹。

        on_progress 仅在流式入口传入，用于把阶段进度实时推给前端；
        on_text 用于把正文增量实时推给前端，实现真正的逐字输出。
        """
        svc = _get_service()
        start = time.monotonic()
        async with app.state.chat_lock:
            if on_progress is None and on_text is None:
                reply = await svc.chat(message)
            else:
                reply = await svc.chat(message, on_progress=on_progress, on_text=on_text)

            trace = svc.get_collaboration_trace()
            duration_ms = round((time.monotonic() - start) * 1000)
            run = {
                "id": _uid("run"),
                "status": trace.get("status", "completed"),
                "mode": "single-user",
                "duration_ms": duration_ms,
                "created_at": _now_str(),
                "user_input": message,
                "message": reply,
                "trace": trace,
            }
            app.state.runs.append(run)
            return run

    @app.post("/api/chat")
    async def chat(payload: ChatRequest):
        message = payload.message.strip()
        if not message:
            raise APIError("empty_message", "消息不能为空", 422)
        run = await _execute_chat(message)
        return ok({
            "message": run["message"],
            "run_id": run["id"],
            "duration_ms": run["duration_ms"],
            "trace": run["trace"],
        })

    def _sse(event: dict) -> str:
        """把一条事件编码成 SSE 数据帧。"""
        return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    @app.post("/api/chat/stream")
    async def chat_stream(payload: ChatRequest):
        # 进度流：对话放到后台任务里跑，推理每推进一步就下发一条阶段事件，
        # 结果生成后再按分片回放打字机效果，避免整轮等待期间页面只有“正在思考”。
        message = payload.message.strip()
        if not message:
            raise APIError("empty_message", "消息不能为空", 422)

        async def events():
            queue: asyncio.Queue = asyncio.Queue()

            streamed = {"chars": 0}

            async def worker():
                try:
                    def _on_text(delta: str) -> None:
                        if not delta:
                            return
                        streamed["chars"] += len(delta)
                        queue.put_nowait(("delta", delta))

                    run = await _execute_chat(
                        message,
                        on_progress=lambda event: queue.put_nowait(("progress", event)),
                        on_text=_on_text,
                    )
                    await queue.put(("done", run))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception(f"流式对话执行失败: {exc}")
                    await queue.put(("error", "处理您的请求时出现异常，请稍后重试。"))
                finally:
                    await queue.put(("end", None))

            task = asyncio.create_task(worker())
            app.state.stream_tasks.add(task)
            task.add_done_callback(app.state.stream_tasks.discard)
            try:
                yield _sse({
                    "type": "progress",
                    "stage": "accepted",
                    "label": "需求已收到，正在处理",
                    "detail": "",
                })
                while True:
                    kind, payload_data = await queue.get()
                    if kind == "end":
                        break
                    if kind == "progress":
                        yield _sse({"type": "progress", **payload_data})
                        continue
                    if kind == "delta":
                        yield _sse({"type": "delta", "chunk": payload_data})
                        continue
                    if kind == "error":
                        yield _sse({"type": "error", "message": payload_data})
                        continue
                    run = payload_data
                    reply = run["message"]
                    yield _sse({
                        "type": "meta",
                        "run_id": run["id"],
                        "duration_ms": run["duration_ms"],
                    })
                    if streamed["chars"]:
                        # 正文已经边生成边推过去了，这里只对齐一次权威文本，
                        # 避免兜底改写或收尾替换时前端残留旧内容
                        yield _sse({"type": "reset", "text": reply, "run_id": run["id"]})
                    else:
                        # 没有流式正文的意图（如车票查询）仍用分片回放打字机效果
                        for index in range(0, len(reply), STREAM_CHUNK_SIZE):
                            yield _sse({
                                "type": "chunk",
                                "chunk": reply[index:index + STREAM_CHUNK_SIZE],
                                "run_id": run["id"],
                            })
                            await asyncio.sleep(STREAM_CHUNK_DELAY_SECONDS)
                    yield "data: [DONE]\n\n"
            finally:
                if not task.done():
                    # 客户端断开时让后台任务跑完，保证记忆与执行记录完整
                    task.add_done_callback(
                        lambda item: item.cancelled() or item.exception()
                    )

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.get("/api/memory")
    async def memory():
        svc = _get_service()
        async with app.state.chat_lock:
            return ok(svc.get_memory_state())

    @app.post("/api/memory/clear")
    async def clear_memory():
        svc = _get_service()
        async with app.state.chat_lock:
            cleared = await svc.clear_memory()
        if not cleared:
            raise APIError(
                "memory_clear_failed", "清空数据库记忆失败，已保留当前记忆，请稍后重试", 503
            )
        return ok()

    @app.post("/api/memory/profile")
    async def profile(payload: ProfileRequest):
        if any(
            len(str(key)) > 50 or len(str(value)) > 200
            for key, value in payload.profile.items()
        ):
            raise APIError("invalid_profile", "偏好内容过长", 422)
        svc = _get_service()
        try:
            async with app.state.chat_lock:
                await svc.update_user_profile(payload.profile)
                state = svc.get_memory_state()
        except (TypeError, ValueError) as exc:
            raise APIError("invalid_profile", str(exc), 422)
        return ok(state["user_profile"])

    @app.get("/api/runs")
    async def runs():
        async with app.state.chat_lock:
            return ok([
                {
                    "id": run["id"],
                    "status": run["status"],
                    "mode": run["mode"],
                    "duration_ms": run["duration_ms"],
                    "created_at": run["created_at"],
                }
                for run in reversed(app.state.runs)
            ])

    @app.get("/api/runs/{run_id}")
    async def run_detail(run_id: str):
        async with app.state.chat_lock:
            run = next((item for item in app.state.runs if item["id"] == run_id), None)
            if run is None:
                raise APIError("run_not_found", "执行记录不存在", 404)
            return ok(copy.deepcopy(run))

    return app


app = create_app()


def run():
    host = os.getenv("SMARTVOYAGE_API_HOST", "127.0.0.1")
    port = int(os.getenv("SMARTVOYAGE_API_PORT", "8080"))
    logger.info(f"启动 SmartVoyage API: http://{host}:{port}")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run()
