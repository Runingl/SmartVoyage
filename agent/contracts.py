"""SmartVoyage 跨层共享契约。

主控对话服务 agent/service.py 与三个 A2A 专家服务共用本模块，
统一专家结果结构、状态归一化、错误码读取以及任务消息解析，
避免各层对 status / error_code / TaskState 的理解不一致。
"""
import inspect
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

import pytz

VALID_STATUSES = ("success", "no_data", "error", "input_required")

# 各层可能出现的状态别名，统一归一到四种标准状态
_STATUS_ALIASES = {
    "success": "success",
    "ok": "success",
    "completed": "success",
    "no_data": "no_data",
    "no-data": "no_data",
    "not_found": "no_data",
    "empty": "no_data",
    "error": "error",
    "failed": "error",
    "failure": "error",
    "database_unavailable": "error",
    "service_unavailable": "error",
    "unavailable": "error",
    "input_required": "input_required",
    "input-required": "input_required",
    "inputrequired": "input_required",
    "need_more_info": "input_required",
}

# 这些 code 不是错误码（如接口成功码 200），解析错误码时需要忽略
_NON_ERROR_CODES = {"", "0", "200", "ok", "success", "none", "null"}


def current_date_str(tz_name: str = "Asia/Shanghai") -> str:
    """返回指定时区的当前日期（YYYY-MM-DD），默认北京时间。"""
    return datetime.now(pytz.timezone(tz_name)).strftime("%Y-%m-%d")


def parse_json_object(text: str) -> Optional[dict]:
    """解析文本中的 JSON 对象，兼容 ```json 围栏和前后缀说明文本。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    candidate = raw
    if candidate.startswith("```"):
        candidate = candidate.strip("`").strip()
        if candidate.lower().startswith("json"):
            candidate = candidate[4:].strip()
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        payload = json.loads(candidate[start:end + 1])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def normalize_error_code(value: Any) -> Optional[str]:
    """把错误码规范为字符串；空值、成功码等返回 None。"""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in _NON_ERROR_CODES:
        return None
    return text


def normalize_status(raw_status: Any, error_code: Optional[str] = None) -> str:
    """把各层返回的状态归一为 success / no_data / error / input_required。"""
    if isinstance(raw_status, str):
        key = raw_status.strip().lower().replace(" ", "_")
        mapped = _STATUS_ALIASES.get(key)
        if mapped:
            return mapped
    # 状态缺失或无法识别，但携带真实错误码时按错误处理，避免吞掉故障
    if error_code:
        return "error"
    return "success"


@dataclass
class ExpertResult:
    """A2A 专家 Agent 返回给主服务的统一结果结构。"""

    agent: str = ""
    status: str = "success"
    data: list = field(default_factory=list)
    message: str = ""
    source: str = "a2a"
    error_code: Optional[str] = None

    def to_dict(self) -> dict:
        """按固定字段输出，便于上游稳定解析。"""
        return {
            "status": self.status,
            "agent": self.agent,
            "data": self.data,
            "message": self.message,
            "source": self.source,
            "error_code": self.error_code,
        }

    def to_json(self) -> str:
        """序列化为 JSON 字符串。"""
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @property
    def unavailable(self) -> bool:
        """无数据、参数追问或错误时不再交给 LLM 自由总结。"""
        return self.status != "success"

    def summary_input(self) -> str:
        """提供给总结 prompt 的输入：只保留真实数据和固定说明。"""
        if self.status == "success":
            return json.dumps(
                {"status": self.status, "data": self.data, "message": self.message},
                ensure_ascii=False,
            )
        return self.message or self.to_json()

    def task_state(self) -> str:
        """转换为 A2A 任务状态语义：input_required / failed / completed。"""
        if self.status == "input_required":
            return "input_required"
        if self.status == "error":
            return "failed"
        return "completed"

    @classmethod
    def input_required(cls, agent: str, message: str, source: str = "a2a") -> "ExpertResult":
        """参数不足时返回 input_required，提示调用方补充信息。"""
        return cls(agent=agent, status="input_required", message=message, source=source)

    @classmethod
    def error(
        cls,
        agent: str,
        message: str,
        error_code: str = "agent_execution_failed",
        source: str = "mcp",
    ) -> "ExpertResult":
        """执行异常时返回 error 及错误码。"""
        return cls(
            agent=agent,
            status="error",
            message=message,
            source=source,
            error_code=error_code,
        )

    @classmethod
    def from_text(cls, text: str, agent: str = "", source: str = "a2a") -> "ExpertResult":
        """把文本解析为统一结果结构；非 JSON 文本按成功原文保存。"""
        raw = str(text or "").strip()
        payload = parse_json_object(raw)
        if not isinstance(payload, dict):
            return cls(agent=agent, status="success", data=[], message=raw, source=source)

        # error_code 优先，兼容旧工具返回的 code 字段
        error_code = (
            normalize_error_code(payload.get("error_code"))
            or normalize_error_code(payload.get("code"))
        )
        status = normalize_status(payload.get("status"), error_code)
        if error_code and status == "success":
            # 成功结果不应携带错误码，出现错误码说明工具实际执行失败
            status = "error"

        data = payload.get("data")
        if data is None:
            data = []
        if not isinstance(data, list):
            data = [data]

        return cls(
            # agent 优先使用调用方指定的当前专家身份，避免模型自行编造名称
            agent=agent or str(payload.get("agent") or ""),
            status=status,
            data=data,
            message=str(payload.get("message") or ""),
            source=str(payload.get("source") or source),
            error_code=error_code,
        )


def _join_parts(parts: Any) -> str:
    """拼接 Google A2A / LangChain 风格的内容块列表。"""
    if not isinstance(parts, list):
        return ""
    texts = []
    for item in parts:
        text = None
        if isinstance(item, dict):
            text = item.get("text")
        else:
            text = getattr(item, "text", None)
        if isinstance(text, str) and text:
            texts.append(text)
    return "".join(texts).strip()


def extract_message_text(message: Any) -> str:
    """从 A2A 消息对象或字典中提取用户文本，兼容字符串、content 字典与 parts 数组。"""
    if message is None:
        return ""
    if isinstance(message, str):
        return message.strip()

    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    if isinstance(message, dict) and isinstance(message.get("parts"), list):
        text = _join_parts(message.get("parts"))
        if text:
            return text
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text.strip()
        if isinstance(content.get("parts"), list):
            return _join_parts(content.get("parts"))
        message_text = content.get("message")
        if isinstance(message_text, str):
            return message_text.strip()
    if isinstance(content, list):
        return _join_parts(content)
    text_attr = getattr(content, "text", None)
    if isinstance(text_attr, str):
        return text_attr.strip()
    if content is not None:
        return str(content).strip()
    return ""


def extract_task_query(task: Any) -> str:
    """从 A2A Task 中提取用户查询文本，兼容 python-a2a 与 Google parts 格式。"""
    if task is None:
        return ""
    message = task.get("message") if isinstance(task, dict) else getattr(task, "message", None)
    return extract_message_text(message)


async def close_llm_clients(llm: Any) -> None:
    """关闭 LangChain ChatOpenAI 内部缓存的同步/异步 HTTP 客户端，避免连接泄漏。"""
    for attr in ("root_async_client", "root_client"):
        client = getattr(llm, attr, None)
        close = getattr(client, "close", None) if client is not None else None
        if not callable(close):
            continue
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:
            try:
                from create_logger import logger
                logger.warning("关闭 LLM 客户端失败(%s): %s", attr, exc)
            except Exception:
                pass
