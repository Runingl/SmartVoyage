"""
需求：SmartVoyage 核心对话服务，供 CLI 和 API 共同调用

架构说明：
    本模块是主对话服务门面，负责装配 LLM、ConversationMemory、A2A Agent 客户端和提示词。
    不采用 WorkflowGraph，一次用户请求直接在 ChatService.chat() 内按以下流程执行：
    1. 意图识别（intent_agent）：分析用户输入，识别意图并改写查询
    2. 启发式路由（_should_skip_planning）：单意图或独立多意图跳过任务规划
    3. 任务规划（planning_agent）：复杂任务生成执行计划
    4. 执行：简单任务直接调用 A2A 专家；复杂任务通过 react_loop 按依赖分组执行
    5. 结果汇总并写入短期记忆

A2A 子代理（需先启动对应 A2A 服务与 MCP 服务）：
    - WeatherQueryAssistant  http://127.0.0.1:5005  → Weather MCP :8002
    - TicketAssistant        http://127.0.0.1:5006  → Ticket MCP  :8001
    - TripAssistant          http://127.0.0.1:5007  → Trip MCP    :8003
    地址可通过环境变量 WEATHER_A2A_URL / TICKET_A2A_URL / TRIP_A2A_URL 覆盖。

请求处理流程：

    用户输入
       │
       ▼
    写入短期记忆 → 意图识别 → out_of_scope / follow_up 判断
       │
       ▼
    是否需要任务规划？
       ├─ 否 → 并行/串行调用 _call_agent_intent
       └─ 是 → planning_agent → react_loop 按依赖分组执行 → LLM 汇总
       │
       ▼
    写入助手回复 → 返回文本（chat_stream 按片段异步输出同一结果）
"""
# ruff: noqa: E402

import asyncio
import copy
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import pytz
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from mysql.connector import pooling
from python_a2a import Message, MessageRole, Task, TextContent

# 将项目根目录加入 sys.path，保证以脚本或模块方式运行时都能导入根目录模块
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config
from create_logger import logger
from agent.contracts import ExpertResult, parse_json_object
from agent.conversation import ConversationMemory

# 意图与专家的中文名称，用于给用户展示可读的实时进度
INTENT_LABELS = {
    "weather": "天气",
    "attraction": "景点推荐",
    "flight": "机票",
    "train": "火车票",
    "concert": "演出票",
    "order": "订单查询",
    "car_rental": "租车",
    "tour_group": "旅游团",
    "insurance": "保险",
    "trip_order": "行程订单",
    "out_of_scope": "其它咨询",
}

AGENT_LABELS = {
    "WeatherQueryAssistant": "天气专家",
    "TicketAssistant": "票务专家",
    "TicketQueryAssistant": "票务专家",
    "TripAssistant": "行程专家",
}
from agent.prompts import SmartVoyagePrompts
from agent.registry import AgentRegistry

conf = Config()
_TZ = pytz.timezone(conf.weather_timezone)

# 单用户本地演示的内存保护上限：避免服务长时间运行后对话状态无限增长
MAX_MESSAGES = 20            # 进程内消息条数上限（仅用于取最近一次用户输入等）
MAX_HISTORY_CHARS = 8000     # conversation_history 字符上限
MAX_PLAN_STEPS = 8           # 单个任务计划允许的最大步骤数
MAX_STEP_CONTEXT_CHARS = 1500  # 传给下游步骤的前置结果摘要上限


# ==================== 通用工具函数 ====================

def current_date_str() -> str:
    """返回当前北京时间日期（YYYY-MM-DD）。"""
    return datetime.now(_TZ).strftime("%Y-%m-%d")


def current_year() -> int:
    """返回当前北京时间年份。"""
    return int(datetime.now(_TZ).strftime("%Y"))


def parse_llm_json(text: str) -> dict:
    """解析 LLM 返回的 JSON，兼容 ```json 围栏和前后缀文本；解析失败返回空字典。"""
    return parse_json_object(text) or {}


def query_to_text(query: Any) -> str:
    """把 LLM 产出的查询对象统一转换成可传给 Agent 的文本。"""
    if isinstance(query, str):
        return query.strip()
    if isinstance(query, dict):
        if isinstance(query.get("query"), str):
            return query["query"].strip()
        return json.dumps(query, ensure_ascii=False)
    if isinstance(query, list):
        return "；".join(query_to_text(item) for item in query if item not in (None, ""))
    if query is None:
        return ""
    # 注意不要用 `query or ""`：数字 0 会被当成空值而丢掉
    return str(query).strip()


# 可选中英文年份前缀：已有完整年份时整段保留，避免重复补全年份
_CN_DATE_RE = re.compile(r"(?<![\d年])(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日")
_DASH_DATE_RE = re.compile(r"(?<![\d-])(\d{1,2})-(\d{1,2})(?![\d-])")


def _valid_date(year: int, month: int, day: int) -> bool:
    """校验年月日是否为真实存在的日历日期。"""
    try:
        datetime(year, month, day)
        return True
    except ValueError:
        return False


def _normalize_text_dates_in_str(text: str, year: int) -> str:
    """给字符串中的无年份日期补全年份，保留已有完整日期并校验日历合法性。"""
    def _cn_replace(match):
        existing_year = match.group(1)
        month, day = int(match.group(2)), int(match.group(3))
        target_year = int(existing_year) if existing_year else year
        if not (1 <= month <= 12 and 1 <= day <= 31):
            return match.group(0)
        if not _valid_date(target_year, month, day):
            return match.group(0)
        # 已有完整年份时原文保留，不再重复拼接
        if existing_year:
            return match.group(0)
        return f"{year}年{month}月{day}日"

    def _dash_replace(match):
        month, day = int(match.group(1)), int(match.group(2))
        if not (1 <= month <= 12 and 1 <= day <= 31):
            return match.group(0)
        if not _valid_date(year, month, day):
            return match.group(0)
        return f"{year}-{month:02d}-{day:02d}"

    text = _CN_DATE_RE.sub(_cn_replace, text)
    return _DASH_DATE_RE.sub(_dash_replace, text)


def normalize_query_payload(value: Any, default_year: Optional[int] = None) -> Any:
    """递归把查询中的无年份日期补成带年份的绝对日期。"""
    year = default_year or current_year()
    if isinstance(value, dict):
        return {key: normalize_query_payload(item, year) for key, item in value.items()}
    if isinstance(value, list):
        return [normalize_query_payload(item, year) for item in value]
    if isinstance(value, str):
        return _normalize_text_dates_in_str(value, year)
    return value


def contains_explicit_no_data_signal(text: str) -> bool:
    """判断文本是否是明确的“无数据”结论。"""
    raw = str(text or "")
    lowered = raw.lower()
    markers = (
        '"status": "no_data"', '"status":"no_data"', "status=no_data", "no_data",
        "暂无匹配", "暂无该日期", "暂无数据", "没有找到", "未找到", "无匹配", "暂无记录", "暂无相关",
    )
    return any(marker in lowered for marker in markers)


def contains_no_data_signal(text: str) -> bool:
    """判断文本是否包含无数据信号（范围比 explicit 更宽）。"""
    if contains_explicit_no_data_signal(text):
        return True
    raw = str(text or "")
    return any(marker in raw for marker in ("暂无", "没有找到", "无数据", "没有相关"))


def contains_data_source_error(text: str) -> bool:
    """判断文本是否表示具体的数据源或外部服务不可用（不包含泛化的参数错误）。"""
    raw = str(text or "")
    lowered = raw.lower()
    markers = (
        "database_unavailable", "数据源暂时不可用", "数据源不可用", "数据库连接失败",
        "连接失败", "无法连接", "service_unavailable", "服务暂时不可用",
        "weather_api_unavailable", "rag_unavailable", "embedding_unavailable",
        "milvus_unavailable", "mcp_unavailable", "mcp_tool_error", "agent_timeout",
    )
    return any(marker in lowered for marker in markers)


# 绝对日期（含中文写法）：用于从查询里回显用户已经说清楚的日期
_DATE_LABEL_RE = re.compile(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?")


def extract_date_label(text: str) -> str:
    """提取文本中的第一个绝对日期并返回 YYYY-MM-DD；没有合法日期时返回空串。"""
    match = _DATE_LABEL_RE.search(str(text or ""))
    if not match:
        return ""
    year, month, day = (int(part) for part in match.groups())
    if not _valid_date(year, month, day):
        return ""
    return f"{year}-{month:02d}-{day:02d}"


_CITY_NOISE_WORDS = (
    "天气", "气温", "预报", "情况", "怎么样", "怎样", "如何", "查询", "查一下", "查查",
    "帮我", "帮忙", "看看", "一下", "今天", "明天", "后天", "这周", "本周", "周末",
    "到达", "出发", "往返", "以及", "还有", "并且", "的", "了", "请", "到", "从", "和", "与", "在",
)


def extract_city_label(text: str) -> str:
    """从天气类查询中粗略提取城市名，仅用于生成更准确的无数据提示。"""
    raw = _DATE_LABEL_RE.sub(" ", str(text or ""))
    for word in _CITY_NOISE_WORDS:
        raw = raw.replace(word, " ")
    raw = re.sub(r"[\s，,。;；、:：!！?？\"'“”（）()]+", "", raw)
    if re.fullmatch(r"[\u4e00-\u9fa5]{2,8}", raw):
        return raw
    return ""


_CN_NUMBERS = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
# 只识别“三日游 / 3天 / N日行程”这类写法，避免把“12月3日”误判为 3 天行程
_TRIP_DAYS_RE = re.compile(r"(\d{1,2}|[一二两三四五六七八九十])\s*(?:日游|天\d*晚?|天行程|日行程)")


def format_date_label(value: str) -> str:
    """把 YYYY-MM-DD 转成“12月27日”这种更适合阅读的写法；无法解析时原样返回。"""
    text = str(value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return text
        return f"{parsed.month}月{parsed.day}日"
    return text


_WEATHER_HINT_WORDS = ("天气", "气温", "温度", "下雨", "降雨", "降温", "下雪", "穿衣", "冷", "热")


_WEATHER_NOISE_MARKERS = (
    "<未提供>",
    "未提供>",
    "本轮没有询问天气",
    "本轮未查询天气",
    "本轮无需天气",
)


def _strip_weather_noise(answer: str) -> str:
    """删掉用户没问天气时模型多写出来的天气行与占位符。

    status=skipped 表示本轮压根不需要天气，模型却可能照着字段补一行
    “天气提示：<未提供> <未提供>—<未提供>”。这里按行清理，保留正文其余内容。
    """
    kept = []
    for line in str(answer or "").rstrip().splitlines():
        body = line.strip().lstrip("*#>- ").strip()
        if body.startswith("天气提示"):
            continue
        if any(marker in body for marker in _WEATHER_NOISE_MARKERS):
            continue
        kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept).rstrip()


def _wants_weather(query: str) -> bool:
    """查询是否真的需要天气信息。

    只有出现日期或明确的天气诉求时才值得调用天气专家：专家推理要十几秒，
    而“成都必去景点”这种问题即使拿到天气也无处可用。
    """
    text = str(query or "")
    if extract_date_label(text):
        return True
    return any(word in text for word in _WEATHER_HINT_WORDS)


def normalize_weather_rows(payload: dict) -> list:
    """把天气专家返回的 data 规整成 [{date, text, temp_min, temp_max}]。

    天气 MCP 工具返回的是 {city, dates:[{date, weather, ...}]} 这种嵌套结构，
    而早期代码按 fx_date/text_day 的扁平结构处理，两种都要兼容，否则
    天气提示会拿不到真实数据、退化成模型自由发挥。
    """
    rows = []
    for item in (payload or {}).get("data") or []:
        if not isinstance(item, dict):
            continue
        dates = item.get("dates")
        if isinstance(dates, list):
            for row in dates:
                if not isinstance(row, dict):
                    continue
                rows.append({
                    "date": str(row.get("date") or row.get("fx_date") or ""),
                    "text": str(row.get("weather") or row.get("text_day") or "").strip(),
                    "temp_min": row.get("temp_min"),
                    "temp_max": row.get("temp_max"),
                })
        else:
            rows.append({
                "date": str(item.get("fx_date") or item.get("date") or ""),
                "text": str(item.get("text_day") or item.get("weather") or "").strip(),
                "temp_min": item.get("temp_min"),
                "temp_max": item.get("temp_max"),
            })
    return [row for row in rows if row["date"] or row["text"]]


def extract_trip_days(text: str) -> int:
    """识别行程天数；无法识别或超出本地演示范围（2-7 天）时返回 0。"""
    match = _TRIP_DAYS_RE.search(str(text or ""))
    if not match:
        return 0
    token = match.group(1)
    days = int(token) if token.isdigit() else _CN_NUMBERS.get(token, 0)
    return days if 2 <= days <= 7 else 0


class TraceRecorder:
    """记录最近一次请求的轻量级执行轨迹，便于调试与接口展示。"""

    def __init__(self):
        self._trace: dict = {}

    def reset(self):
        self._trace = {}

    def update(self, **kwargs):
        self._trace.update(copy.deepcopy(kwargs))

    def get(self) -> dict:
        return copy.deepcopy(self._trace)


class ChatService:
    """SmartVoyage 对话服务：意图识别 → 路由/规划 → A2A 专家执行 → 汇总。"""

    def __init__(self, *, persistent_memory: bool = True):
        # ========== 1. A2A 代理注册表 ==========
        self.agent_registry = AgentRegistry()
        # 同一专家串行、不同专家并行：一个 A2A 服务内部共用同一份 LLM 连接，
        # 并发向同一服务下发任务会放大单次 LLM 延迟，进而触发读超时。
        self._agent_locks: dict = {}

        # ========== 2. 大模型连接 ==========
        # 只有对话服务需要大模型，按组件校验配置，避免无关脚本被迫配置 LLM
        conf.require_llm()
        self.llm = ChatOpenAI(
            model=conf.model_name,
            api_key=conf.api_key,
            base_url=conf.base_url,
            temperature=conf.temperature,
            timeout=25,
            max_retries=1,
            extra_body=conf.llm_extra_body,
        )
        # 行程这类长文生成单独用更长的超时预算：慢模型下一次 300 字左右的生成
        # 很容易超过 25s，触发超时重试后总耗时翻倍，不如一次等完。
        self.llm_write = ChatOpenAI(
            model=conf.model_name,
            api_key=conf.api_key,
            base_url=conf.base_url,
            temperature=conf.temperature,
            timeout=float(os.getenv("SMARTVOYAGE_WRITE_TIMEOUT", "70")),
            max_retries=0,
            extra_body=conf.llm_extra_body,
        )

        # ========== 3. 记忆与对话状态 ==========
        self.memory = ConversationMemory(short_term_limit=10)
        self.messages = []
        self.conversation_history = ""
        self.trace_recorder = TraceRecorder()
        # 流式对话的进度回调；非流式调用时为 None
        self._progress_sink = None
        # 流式对话的正文增量回调；用于边生成边把文字推给前端
        self._text_sink = None
        # 单轮请求内的天气查询缓存，键为（城市, 开始日期, 结束日期）
        self._weather_cache: dict = {}

        # 城市提取 prompt，用于从景点推荐查询中提取目的地城市
        self._city_extract_prompt = ChatPromptTemplate.from_template(
"""从以下用户查询和对话历史中提取目的地城市（用于天气查询）。规则：
- 只输出城市名称，不要输出其他内容。
- 如果查询中没有明确城市，尝试从对话历史中推断。
- 如果无法确定城市，输出"未知"。

对话历史：{conversation_history}
用户查询：{query}
"""
        )

        # ========== 4. 数据库连接与记忆恢复 ==========
        if persistent_memory:
            self._init_db_and_load_memory()

    def _agent_lock(self, agent_name: str) -> asyncio.Lock:
        """返回某个专家对应的互斥锁；按事件循环隔离，兼容测试中的多次 asyncio.run。"""
        key = (id(asyncio.get_running_loop()), agent_name)
        lock = self._agent_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._agent_locks[key] = lock
        return lock

    @staticmethod
    def _query_to_text(query) -> str:
        return query_to_text(query)

    @staticmethod
    def _parse_llm_json(text: str) -> dict:
        return parse_llm_json(text)

    @staticmethod
    def _normalize_text_dates(value):
        return normalize_query_payload(value, default_year=current_year())

    @staticmethod
    def _today() -> str:
        return current_date_str()

    @staticmethod
    def _is_no_data_result(text: str) -> bool:
        expert_result = ExpertResult.from_text(text)
        return expert_result.status == "no_data" or contains_explicit_no_data_signal(text)

    @staticmethod
    def _parse_expert_result(agent_name: str, raw_response: str) -> ExpertResult:
        return ExpertResult.from_text(raw_response, agent=agent_name, source="a2a")

    @classmethod
    def _no_data_reply(cls, agent_name: str, query: str = "") -> str:
        """按专家类型返回无数据提示。

        城市和日期已经明确时直接说明“暂未收录”，不再要求用户重复确认，
        避免出现“请确认城市、日期或补充年份”这类答非所问的提示。
        """
        if agent_name == "WeatherQueryAssistant":
            city = extract_city_label(query)
            date_label = extract_date_label(query)
            target = " ".join(part for part in (city, date_label) if part)
            suffix = "可以换一个日期再查，或出发前查看实时天气。"
            if target:
                return f"{target} 的天气数据暂未收录（天气库只保存已入库的日期），{suffix}"
            return f"该日期范围的天气数据暂未收录，{suffix}"
        if agent_name in ("TicketQueryAssistant", "TicketAssistant"):
            return "数据库中暂无匹配的票务记录，请确认出发地、到达地、日期或预订条件。"
        if agent_name == "TripAssistant":
            return "数据库中暂无匹配的行程记录，请确认城市、日期或服务类型。"
        return "暂无匹配数据。"

    @staticmethod
    def _data_source_reply(agent_name: str) -> str:
        """按专家类型返回数据源不可用提示。"""
        if agent_name == "WeatherQueryAssistant":
            return "天气数据源暂时不可用，原因是数据库或网络连接失败，请稍后重试。"
        if agent_name in ("TicketQueryAssistant", "TicketAssistant"):
            return "票务数据源暂时不可用，原因是数据库或网络连接失败，请稍后重试。"
        if agent_name == "TripAssistant":
            return "行程数据源暂时不可用，原因是数据库或网络连接失败，请稍后重试。"
        return "数据源暂时不可用，请稍后重试。"

    @classmethod
    def _fallback_service_reply(
        cls, agent_name: str, raw_response: str = "", query: str = ""
    ) -> str:
        """区分参数追问、无数据、参数错误和数据源故障，避免 LLM 补数值或误判故障。

        query 为用户本轮的真实查询，用于把城市和日期写进无数据提示里。
        """
        expert_result = ExpertResult.from_text(raw_response, agent=agent_name)
        if expert_result.status == "input_required":
            return expert_result.message or "请补充城市、日期等必要信息。"

        if expert_result.status == "no_data":
            return cls._no_data_reply(agent_name, query)

        if expert_result.status == "error":
            code = (expert_result.error_code or "").lower()
            parameter_codes = {
                "invalid_date", "invalid_argument", "invalid_parameter",
                "invalid_city", "missing_parameter", "invalid_number",
            }
            if code in parameter_codes:
                return expert_result.message or "请求参数有误，请检查日期格式（YYYY-MM-DD）及查询条件。"
            if contains_data_source_error(raw_response):
                return cls._data_source_reply(agent_name)
            # 未分类错误：专家层已做异常脱敏，优先展示其固定提示，否则返回通用提示
            return expert_result.message or "查询服务暂时不可用，请稍后重试。"

        # 兼容非标准 JSON 的旧响应文本
        if contains_explicit_no_data_signal(raw_response):
            return cls._no_data_reply(agent_name, query)
        if contains_data_source_error(raw_response):
            return cls._data_source_reply(agent_name)
        if expert_result.message:
            return expert_result.message
        return cls._no_data_reply(agent_name, query)
    def get_collaboration_trace(self) -> dict:
        """返回最近一次对话的意图、规划与执行轨迹。"""
        return self.trace_recorder.get()

    def _append_message(self, role: str, content: str):
        """追加上下文消息，并裁剪到 MAX_MESSAGES 条以内。"""
        self.messages.append({"role": role, "content": content})
        if len(self.messages) > MAX_MESSAGES:
            self.messages = self.messages[-MAX_MESSAGES:]

    def _append_history(self, line: str):
        """追加一行对话历史，并按字符上限保留最近内容。"""
        history = f"{self.conversation_history}\n{line}" if self.conversation_history else line
        if len(history) > MAX_HISTORY_CHARS:
            history = history[-MAX_HISTORY_CHARS:]
            newline = history.find("\n")
            if 0 <= newline < 200:
                history = history[newline + 1:]
        self.conversation_history = history

    async def _record_user_message(self, user_input: str):
        # 记忆持久化是同步数据库 I/O，放到线程中执行，避免阻塞事件循环
        await asyncio.to_thread(self.memory.add_message, "user", user_input)
        self._append_message("user", user_input)
        self._append_history(f"User: {user_input}")

    async def _record_assistant_message(self, response: str):
        await asyncio.to_thread(self.memory.add_message, "assistant", response)
        self._append_message("assistant", response)
        self._append_history(f"Assistant: {response}")

    async def _record_error_message(self, error_message: str):
        await asyncio.to_thread(self.memory.add_message, "assistant", error_message)
        self._append_message("assistant", error_message)

    def get_available_tools(self) -> str:
        """返回已注册 A2A 专家的可读工具清单。"""
        return self.agent_registry.get_available_tools()

    def _init_db_and_load_memory(self):
        """创建 MySQL 连接池并注入记忆对象，自动加载历史记忆。"""
        try:
            conf.require_mysql()
            pool = pooling.MySQLConnectionPool(
                pool_name=f"chatmem{id(self) % 1000000}",
                pool_size=conf.db_pool_size,
                host=conf.db_host,
                port=conf.db_port,
                user=conf.db_user,
                password=conf.db_password,
                database=conf.db_name,
                charset="utf8mb4",
                connection_timeout=conf.db_connect_timeout,
            )
            self.memory.set_db_connection(pool)
        except Exception:
            logger.exception("数据库连接池初始化失败，记忆仅保存在内存中")
            return

        for msg in self.memory.short_term_messages:
            self._append_message(msg["role"], msg["content"])
            self._append_history(
                f"{'User' if msg['role'] == 'user' else 'Assistant'}: {msg['content']}"
            )
        logger.info(
            f"记忆加载完成: 偏好={len(self.memory.user_profile)}项, "
            f"历史={len(self.memory.entity_history)}条, 对话={len(self.memory.short_term_messages)}条"
        )

    @staticmethod
    def _artifact_text(task) -> str:
        """从 A2A Task 的 artifacts 或状态消息中提取文本。"""
        for artifact in getattr(task, "artifacts", None) or []:
            if not isinstance(artifact, dict):
                continue
            for part in artifact.get("parts") or []:
                if isinstance(part, dict) and part.get("text") is not None:
                    return str(part["text"])
        status = getattr(task, "status", None)
        message = getattr(status, "message", None) if status else None
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, dict) and content.get("text"):
                return str(content["text"])
            if isinstance(content, str):
                return content
        return ""

    @staticmethod
    def _build_task(query: str) -> Task:
        """构建发送给 A2A 专家的任务对象。"""
        message = Message(content=TextContent(text=query), role=MessageRole.USER)
        return Task(id=f"task-{uuid.uuid4()}", message=message.to_dict())

    async def _fetch_weather_for_attraction(
        self, query_str: str, *, date_hint: str = "", city_hint: str = ""
    ) -> dict:
        """为景点/行程查询目的地天气，返回结构化结果而不是纯文本。

        返回字段：status(success/no_data/unavailable)、city、start_date、end_date、
        days、data、message。同一轮请求内按（城市 + 日期范围）缓存，
        避免景点流程与天气意图对同一次查询重复调用 A2A 专家。
        """
        trip_days = extract_trip_days(query_str)
        start_date = date_hint or extract_date_label(query_str)
        payload = {
            "status": "unavailable",
            "city": "",
            "start_date": start_date,
            "end_date": start_date,
            "days": trip_days,
            "data": [],
            "message": "",
        }
        try:
            # 城市线索优先取自已改写的查询（意图识别阶段已产出），
            # 命中时省掉一次“提取城市”的 LLM 调用，直接进入天气查询。
            city = re.sub(r"[\s，,。;；、]+", "", str(city_hint or ""))[:8]
            if city and "未知" not in city:
                logger.info(f"使用查询中的城市线索: {city}")
            else:
                self._emit_progress("expert", "正在确认目的地的城市")
                chain = self._city_extract_prompt | self.llm
                city_result = await chain.ainvoke({
                    "conversation_history": self.memory.get_short_term_text(),
                    "query": query_str,
                })
                city = str(city_result.content or "").strip()
                city = re.sub(r"[\s，,。;；、]+", "", city)[:8]
            if not city or "未知" in city:
                logger.info(f"无法从查询中提取目的地城市: {query_str}")
                return payload

            logger.info(f"从景点查询中提取到城市: {city}")
            payload["city"] = city
            if start_date:
                span = max(1, min(trip_days or 1, 7)) - 1
                end_date = (
                    datetime.strptime(start_date, "%Y-%m-%d") + timedelta(days=span)
                ).strftime("%Y-%m-%d")
                payload["end_date"] = end_date
                task_query = f"{city} {start_date} 到 {end_date} 天气"
            else:
                end_date = ""
                task_query = f"{city}明天天气"

            cache_key = (city, start_date, end_date)
            cached = self._weather_cache.get(cache_key)
            if cached is not None:
                logger.info("复用本轮已有的天气查询结果: %s", cache_key)
                return dict(cached)

            self._emit_progress("expert", "正在调取目的地天气", task_query)
            # A2AClient 构造包含卡片探测（同步网络 I/O），放到线程中避免阻塞事件循环
            agent = await asyncio.to_thread(
                self.agent_registry.get_agent, "WeatherQueryAssistant"
            )
            if agent is None:
                payload["message"] = "天气专家当前不可用"
                return payload

            async with self._agent_lock("WeatherQueryAssistant"):
                raw_response = await agent.send_task_async(self._build_task(task_query))
            state = getattr(getattr(raw_response, "status", None), "state", "")
            state_value = str(getattr(state, "value", state)).lower()
            if state_value != "completed":
                payload["message"] = "天气专家本轮未返回结果"
                return payload

            text = self._artifact_text(raw_response)
            if not text:
                payload["message"] = "天气专家返回空结果"
                return payload

            expert_result = ExpertResult.from_text(text, agent="WeatherQueryAssistant")
            rows = normalize_weather_rows({"data": expert_result.data})
            if expert_result.status == "success" and not rows:
                # 专家声称查到天气却没有具体日期数据，按“取不到”处理，
                # 避免把模型自己编的天气当成事实写进答复
                logger.warning("天气专家返回 success 但缺少有效日期数据，按不可用处理")
                payload["message"] = "天气数据源暂未返回有效日期数据"
            elif expert_result.status == "success":
                payload.update(
                    status="success",
                    data=expert_result.data,
                    message=expert_result.message,
                )
            elif expert_result.status == "no_data":
                payload.update(
                    status="no_data",
                    message="该日期范围的天气数据暂未收录",
                )
            else:
                payload["message"] = expert_result.message or "天气数据源暂时不可用"
            self._weather_cache[cache_key] = dict(payload)
            return payload
        except Exception as exc:
            logger.warning(f"查询景点天气失败: {exc}")
            payload["message"] = "天气查询失败"
            return payload
    async def update_user_profile(self, profile: dict):
        """更新用户偏好设置（同步数据库写入放到线程池执行）。"""
        await asyncio.to_thread(self.memory.update_profile, profile)
        # 日志只记录键名，避免把用户偏好值写入日志文件
        logger.info("更新用户偏好字段: %s", ", ".join(map(str, profile.keys())))

    async def intent_agent(self, user_input: str):
        """意图识别：返回 (intents, user_queries, follow_up_message)。"""
        chain = SmartVoyagePrompts.intent_prompt() | self.llm
        current_date = self._today()
        normalized_query = self._normalize_text_dates(user_input)

        intent_result = await chain.ainvoke({
            "conversation_history": self.memory.get_short_term_text(),
            "query": normalized_query,
            "current_date": current_date,
            "user_profile": self.memory.get_profile_text(),
            "task_context": json.dumps(self.memory.current_task, ensure_ascii=False),
        })
        intent_response = str(intent_result.content or "").strip()

        intent_output = self._parse_llm_json(intent_response)

        raw_intents = intent_output.get("intents") or []
        if not isinstance(raw_intents, list):
            raw_intents = [raw_intents]
        intents = [str(item).strip() for item in raw_intents if str(item).strip()]

        raw_queries = intent_output.get("user_queries") or {}
        if not isinstance(raw_queries, dict):
            raw_queries = {}
        user_queries = self._normalize_text_dates(raw_queries)
        follow_up_message = str(intent_output.get("follow_up_message") or "").strip()
        logger.info("意图识别结果: intents=%s, follow_up=%s", intents, bool(follow_up_message))
        return intents, user_queries, follow_up_message

    def _should_skip_planning(self, intents: list) -> bool:
        """单意图或全部为独立查询类意图时跳过 planning_agent。"""
        if len(intents) <= 1:
            return True
        independent_intents = {
            "weather", "flight", "train", "concert", "attraction",
            "car_rental", "tour_group", "insurance",
        }
        return all(intent in independent_intents for intent in intents)

    async def planning_agent(self, intents: list, user_queries: dict) -> dict:
        """复杂任务拆解为带依赖关系的步骤计划。"""
        chain = SmartVoyagePrompts.planning_prompt() | self.llm
        planning_result = await chain.ainvoke({
            "conversation_history": self.memory.get_short_term_text(),
            "query": self._normalize_text_dates(
                self.messages[-1]["content"] if self.messages else ""
            ),
            "current_date": self._today(),
            "intents": json.dumps(intents, ensure_ascii=False),
            "user_queries": json.dumps(
                self._normalize_text_dates(user_queries), ensure_ascii=False
            ),
        })
        planning_response = str(planning_result.content or "").strip()
        plan = self._parse_llm_json(planning_response)
        if isinstance(plan, dict):
            steps = plan.get("steps") if isinstance(plan.get("steps"), list) else []
            logger.info("任务规划结果: need_plan=%s, steps=%d", bool(plan.get("need_plan")), len(steps))
            return plan
        return {}


    async def _call_agent_intent(self, intent: str, query_str: str) -> str:
        """统一执行单个意图：景点直连 LLM，其余交给对应 A2A 专家并总结。"""
        query_str = self._normalize_text_dates(self._query_to_text(query_str))
        agent_name = conf.intent.get(intent)
        intent_label = INTENT_LABELS.get(intent, intent)

        # ========== 情况1：景点推荐 ===========
        if intent == "attraction":
            weather_payload = {
                "status": "skipped",
                "city": extract_city_label(query_str),
                "start_date": "",
                "end_date": "",
                "days": 0,
                "data": [],
                "message": "用户本轮没有询问天气",
            }
            try:
                if _wants_weather(query_str):
                    self._emit_progress("attraction", "正在确认目的地天气", query_str)
                    # 查询里已经带城市时跳过“提取城市”的 LLM 调用，少等一次模型响应
                    weather_payload = await self._fetch_weather_for_attraction(
                        query_str, city_hint=extract_city_label(query_str)
                    )
                self._emit_progress("attraction", f"正在生成{intent_label}", "")
                answer = await self._stream_attraction_answer(query_str, weather_payload)
                return self._ensure_weather_note(answer, weather_payload)
            except Exception as exc:
                logger.exception(f"景点推荐生成失败: {exc}")
                # 模型超时也不要丢掉已经查到的天气信息
                return self._trip_generation_failed_reply(query_str, weather_payload)

        # ========== 情况2：A2A 子代理 ===========
        if not agent_name:
            return "暂不支持此意图。"

        if intent in {
            "flight", "train", "concert", "car_rental",
            "tour_group", "insurance", "order", "trip_order",
        }:
            await asyncio.to_thread(self.memory.extract_entities, intent, query_str)
            self.memory.update_task_context({"type": intent, "query": query_str})

        # 同步的卡片探测与客户端初始化放到线程中，避免阻塞 FastAPI 事件循环
        agent = await asyncio.to_thread(self.agent_registry.get_agent, agent_name)
        if agent is None:
            logger.warning(f"未找到代理：{agent_name}")
            return f"抱歉，{agent_name} 暂时不可用，请稍后重试。"

        try:
            # 同一专家（如 train/flight 都会路由到 TicketAssistant）串行执行，
            # 不同专家之间仍由 asyncio.gather 并行。
            self._emit_progress(
                "expert",
                f"正在咨询{AGENT_LABELS.get(agent_name, '专家')}",
                query_str,
            )
            async with self._agent_lock(agent_name):
                raw_response = await agent.send_task_async(self._build_task(query_str))
            agent_result = self._artifact_text(raw_response)
            if not agent_result:
                state = getattr(getattr(raw_response, "status", None), "state", "")
                state_value = str(getattr(state, "value", state))
                logger.warning(f"{agent_name} 返回空结果，任务状态: {state_value}")
                return f"{agent_name} 暂时不可用（任务状态：{state_value or 'unknown'}）。"
            logger.info("%s 返回响应长度: %d", agent_name, len(agent_result))
            self._emit_progress(
                "expert", f"{AGENT_LABELS.get(agent_name, '专家')}已返回结果"
            )
        except Exception as exc:
            # 异常细节只写日志，不向用户回显，避免泄露内部地址和堆栈信息
            logger.exception(f"{agent_name} 调用异常: {exc}")
            return f"{agent_name} 服务暂时不可用，请稍后重试。"

        expert_result = self._parse_expert_result(agent_name, agent_result)
        if expert_result.unavailable:
            return self._fallback_service_reply(agent_name, agent_result, query_str)

        if agent_name == "WeatherQueryAssistant":
            prompt_factory = SmartVoyagePrompts.summarize_weather_prompt
        elif agent_name in ("TicketQueryAssistant", "TicketAssistant", "TripAssistant"):
            prompt_factory = SmartVoyagePrompts.summarize_ticket_prompt
        else:
            return agent_result

        try:
            self._emit_progress("summary", "正在整理成易读的建议")
            chain = prompt_factory() | self.llm
            summary_result = await chain.ainvoke({
                "query": query_str,
                "raw_response": expert_result.summary_input(),
                "current_date": self._today(),
            })
            return str(summary_result.content or "").strip()
        except Exception as exc:
            logger.exception(f"{agent_name} 结果总结失败: {exc}")
            return expert_result.message or agent_result

    async def execute_step(
        self, step: Any, user_queries: Any, dependency_context: str = ""
    ) -> str:
        """执行计划中的单个步骤；dependency_context 为前置步骤结果摘要。"""
        if not isinstance(step, dict):
            return "步骤执行失败：步骤格式不正确。"
        intent = str(step.get("intent") or "").strip()
        if not intent:
            return "步骤执行失败：缺少 intent。"
        query_str = ""
        if isinstance(user_queries, dict):
            query_str = self._query_to_text(user_queries.get(intent, ""))
        if not query_str:
            query_str = self.messages[-1]["content"] if self.messages else ""
        if dependency_context:
            context = str(dependency_context)[:MAX_STEP_CONTEXT_CHARS]
            query_str = f"{query_str}\n\n[前置步骤结果]\n{context}"
        logger.info(f"执行步骤：{step.get('action', '')}，意图：{intent}")
        return await self._call_agent_intent(intent, query_str)

    _FAILED_STEP_MARKERS = (
        "执行失败", "步骤执行失败", "暂时不可用", "生成失败", "查询失败", "数据源暂时不可用",
    )

    @classmethod
    def _step_result_failed(cls, result: str) -> bool:
        """判断步骤结果是否属于失败，用于跳过依赖它的下游步骤。"""
        content = str(result or "").strip()
        if not content:
            return True
        return any(marker in content for marker in cls._FAILED_STEP_MARKERS)

    @staticmethod
    def _normalize_plan_steps(steps: Any) -> tuple[list, str]:
        """校验并规范化规划步骤，返回 (步骤列表, 错误说明)。

        本地演示只做必要校验：步骤数量受限、编号唯一、依赖必须存在、
        不允许自依赖与循环依赖。校验失败时由调用方回退为逐意图执行。
        """
        if not isinstance(steps, list) or not steps:
            return [], "任务计划为空"
        if len(steps) > MAX_PLAN_STEPS:
            return [], f"步骤数量超过上限（最多 {MAX_PLAN_STEPS} 步）"

        normalized = []
        seen = set()
        for index, raw in enumerate(steps):
            if not isinstance(raw, dict):
                return [], f"第 {index + 1} 个步骤格式不正确"
            try:
                step_no = int(raw.get("step", index + 1))
            except (TypeError, ValueError):
                return [], f"第 {index + 1} 个步骤编号不是整数"
            if step_no <= 0:
                return [], f"步骤编号必须为正整数：{step_no}"
            if step_no in seen:
                return [], f"步骤编号重复：{step_no}"
            intent = str(raw.get("intent") or "").strip()
            if not intent:
                return [], f"步骤 {step_no} 缺少 intent"
            try:
                depends_on = int(raw.get("depends_on") or 0)
            except (TypeError, ValueError):
                return [], f"步骤 {step_no} 的 depends_on 不是整数"
            if depends_on < 0:
                return [], f"步骤 {step_no} 的 depends_on 不能为负数"
            if depends_on == step_no:
                return [], f"步骤 {step_no} 不能依赖自身"
            seen.add(step_no)
            normalized.append({
                **raw,
                "step": step_no,
                "intent": intent,
                "depends_on": depends_on,
            })

        by_id = {item["step"]: item for item in normalized}
        for item in normalized:
            depends_on = item["depends_on"]
            if depends_on and depends_on not in by_id:
                return [], f"步骤 {item['step']} 依赖不存在的步骤 {depends_on}"

        # 沿依赖链回溯，检测环形依赖
        for item in normalized:
            visited = {item["step"]}
            cursor = item["depends_on"]
            while cursor:
                if cursor in visited:
                    return [], f"步骤 {item['step']} 的依赖存在循环"
                visited.add(cursor)
                cursor = by_id[cursor]["depends_on"]

        return normalized, ""

    async def react_loop(self, steps: Any, user_queries: Any) -> str:
        """按 depends_on 依赖执行计划：同层并行、前置失败跳过下游、最后统一汇总。"""
        normalized, error = self._normalize_plan_steps(steps)
        if error:
            logger.warning("任务计划校验失败: %s", error)
            return f"任务计划无效：{error}"

        by_id = {step["step"]: step for step in normalized}

        # 按依赖层级分层：无依赖或前置已分层的步骤进入同一层，可并行执行
        depth_map: dict = {}
        pending = set(by_id)
        level = 0
        while pending:
            ready = [
                step_no for step_no in pending
                if not by_id[step_no]["depends_on"]
                or by_id[step_no]["depends_on"] in depth_map
            ]
            if not ready:
                logger.warning("任务计划依赖无法排序，回退为单层执行")
                for step_no in pending:
                    depth_map[step_no] = level
                break
            for step_no in ready:
                depth_map[step_no] = level
                pending.discard(step_no)
            level += 1

        groups: dict = {}
        for step in normalized:
            groups.setdefault(depth_map[step["step"]], []).append(step)

        observations = []
        step_results = []
        results_by_step: dict = {}

        def _record(step: dict, result: str, ok: bool):
            result_text = str(result)
            results_by_step[step["step"]] = {"ok": ok, "result": result_text}
            observations.append(result_text)
            step_results.append({
                "step": step["step"],
                "description": step.get("description", step.get("action", "")),
                "depends_on": step["depends_on"],
                "ok": ok,
                "result": result_text,
            })
            logger.info("ReAct 步骤 %s 结果: %s...", step["step"], result_text[:100])

        for depth in sorted(groups):
            runnable = []
            for step in groups[depth]:
                depends_on = step["depends_on"]
                if depends_on and not results_by_step.get(depends_on, {}).get("ok"):
                    reason = "未执行" if depends_on not in results_by_step else "未成功"
                    _record(step, f"前置步骤 {depends_on} {reason}，本步骤已跳过。", False)
                else:
                    runnable.append(step)

            if not runnable:
                continue

            async def _run(step: dict):
                dependency_context = ""
                if step["depends_on"]:
                    dependency_context = results_by_step[step["depends_on"]]["result"]
                return await self.execute_step(step, user_queries, dependency_context)

            if len(runnable) > 1:
                logger.info("并行执行 %d 个同层步骤", len(runnable))
            results = await asyncio.gather(
                *(_run(step) for step in runnable), return_exceptions=True
            )
            for step, result in zip(runnable, results):
                if isinstance(result, Exception):
                    logger.error("ReAct 步骤 %s 执行异常: %s", step["step"], result)
                    result_text = f"执行失败：{result}"
                else:
                    result_text = str(result)
                _record(step, result_text, not self._step_result_failed(result_text))

        self.trace_recorder.update(steps=step_results)
        if len(step_results) > 1:
            try:
                self._emit_progress("summary", "正在汇总各步结论")
                summary_chain = SmartVoyagePrompts.react_summary_prompt() | self.llm
                all_obs = "\n".join(
                    f"步骤{item['step']} ({item['description']}): {item['result']}"
                    for item in step_results
                )
                summary_result = await summary_chain.ainvoke({
                    "query": self.messages[-1]["content"] if self.messages else "",
                    "all_observations": all_obs,
                    "current_date": self._today(),
                })
                return str(summary_result.content or "").strip()
            except Exception as exc:
                logger.exception(f"多步骤结果汇总失败: {exc}")
                return "\n\n".join(str(item["result"]) for item in step_results)
        return observations[0] if observations else "暂无结果"

    async def _execute_trip_with_weather(self, query_for) -> str:
        """景点 + 天气合并处理：只查一次真实天气，再生成带天气结论的行程正文。

        以前两个意图各自执行后再用换行拼接，会重复查询天气并把两段结果硬粘在一起；
        这里让行程正文直接包含天气结论，用户拿到的是一条完整答复。
        """
        attraction_query = query_for("attraction")
        weather_query = query_for("weather")
        self._emit_progress("attraction", "正在查询目的地天气", attraction_query)
        weather_payload = await self._fetch_weather_for_attraction(
            attraction_query,
            date_hint=extract_date_label(weather_query),
            city_hint=extract_city_label(weather_query) or extract_city_label(attraction_query),
        )
        answer = ""
        try:
            self._emit_progress("attraction", "正在编排行程")
            answer = await self._stream_attraction_answer(attraction_query, weather_payload)
            answer = self._ensure_weather_note(answer, weather_payload)
        except Exception as exc:
            logger.exception(f"行程生成失败: {exc}")

        if not answer:
            # 兜底只用已经取到的天气结果，不再重复调用天气专家
            self._emit_progress("attraction", "行程生成超时，先汇报天气")
            answer = self._trip_generation_failed_reply(weather_query, weather_payload)

        self.trace_recorder.update(direct_results=[
            {"intent": "weather", "result": json.dumps(weather_payload, ensure_ascii=False)},
            {"intent": "attraction", "result": answer},
        ])
        return answer

    @staticmethod
    def _ensure_weather_note(answer: str, weather_payload: dict) -> str:
        """用真实查询结果覆盖正文结尾的天气提示。

        模型偶尔会写漏城市、日期或“出发前查看实时天气”的提醒，也可能被截断；
        这里统一由代码生成规范文案，既保证要素齐全，也避免把虚构天气带进答复。
        """
        if not answer:
            return answer
        status = str(weather_payload.get("status") or "")
        if status == "skipped":
            # 本轮没有天气诉求：清掉模型自作主张补出的天气行和占位符
            return _strip_weather_noise(answer)
        city = str(weather_payload.get("city") or "").strip()
        start = format_date_label(weather_payload.get("start_date"))
        end = format_date_label(weather_payload.get("end_date")) or start
        note = ""
        if status == "no_data":
            span = f"{start}—{end}" if start and end and start != end else (start or end)
            target = " ".join(part for part in (city, span) if part)
            if target:
                note = f"天气提示：{target}的天气数据暂未收录，出发前建议查看实时天气。"
            else:
                note = "天气提示：该日期范围的天气数据暂未收录，出发前建议查看实时天气。"
        elif status == "unavailable":
            note = (
                f"天气提示：{city}的天气暂时取不到，出发前建议查看实时天气。"
                if city
                else "天气提示：目的地天气暂时取不到，出发前建议查看实时天气。"
            )
        elif status == "success":
            parts = []
            for row in normalize_weather_rows(weather_payload)[:5]:
                temp = ""
                if row["temp_min"] is not None and row["temp_max"] is not None:
                    temp = f"{row['temp_min']}~{row['temp_max']}℃"
                item = " ".join(
                    part
                    for part in (format_date_label(row["date"]), row["text"], temp)
                    if part
                )
                if item:
                    parts.append(item)
            if parts:
                note = f"天气提示：{'；'.join(parts)}。"
        if not note:
            return answer

        kept = [
            line for line in answer.rstrip().splitlines()
            if not line.strip().lstrip("*#>- ").startswith("天气提示")
        ]
        while kept and not kept[-1].strip():
            kept.pop()
        return "\n".join(kept + ["", note]).strip()

    @staticmethod
    def _trip_generation_failed_reply(weather_query: str, weather_payload: dict) -> str:
        """行程生成失败时的兜底文案：说清原因，并复用已经取到的天气结果。"""
        base = "抱歉，行程这次没能在限定时间内生成完（模型响应超时），可以再发一次请求。"
        status = str(weather_payload.get("status") or "")
        if status == "no_data":
            city = weather_payload.get("city") or extract_city_label(weather_query)
            date_label = weather_payload.get("start_date") or extract_date_label(weather_query)
            target = " ".join(part for part in (city, date_label) if part)
            if target:
                return f"{base}另外，{target} 的天气数据暂未收录，出发前建议查看实时天气。"
            return f"{base}另外，该日期范围的天气数据暂未收录，出发前建议查看实时天气。"
        if status == "success":
            lines = []
            for row in normalize_weather_rows(weather_payload)[:5]:
                temp = ""
                if row["temp_min"] is not None and row["temp_max"] is not None:
                    temp = f" {row['temp_min']}~{row['temp_max']}℃"
                lines.append(f"{format_date_label(row['date'])} {row['text']}{temp}".strip())
            if lines:
                return f"{base}已查到的天气：{'；'.join(lines)}。"
        return base

    async def _execute_intents(self, intents: list, user_queries: dict) -> str:
        """执行意图列表：单意图直接调用；景点+天气合并答复；其余并发后分段展示。"""
        queries = user_queries if isinstance(user_queries, dict) else {}
        fallback_query = self.messages[-1]["content"] if self.messages else ""

        def _query_for(intent: str) -> str:
            query_text = self._query_to_text(queries.get(intent, ""))
            return query_text or fallback_query

        if len(intents) == 1:
            return await self._call_agent_intent(intents[0], _query_for(intents[0]))

        if "attraction" in intents and "weather" in intents:
            return await self._execute_trip_with_weather(_query_for)

        tasks = [
            self._call_agent_intent(intent, _query_for(intent))
            for intent in intents
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        parts = []
        direct_results = []
        for intent, result in zip(intents, results):
            if isinstance(result, Exception):
                logger.error(f"意图 {intent} 执行异常: {result}")
                result = f"{INTENT_LABELS.get(intent, intent)}查询失败，请稍后重试。"
            result = str(result)
            # 多意图不用裸换行拼接，至少用小标题分段，便于用户区分结论来源
            parts.append(f"【{INTENT_LABELS.get(intent, intent)}】\n{result}")
            direct_results.append({"intent": intent, "result": result})
        self.trace_recorder.update(direct_results=direct_results)
        return "\n\n".join(parts)
    # ========== 阶段进度上报 ==========
    def _emit_progress(self, stage: str, label: str, detail: str = "") -> None:
        """向流式调用方推送一条阶段进度；非流式调用时静默忽略。

        进度事件只影响使用体验，任何异常都不应打断对话主流程。
        """
        sink = self._progress_sink
        if sink is None:
            return
        text = " ".join(str(detail or "").split())
        if len(text) > 40:
            text = f"{text[:40]}…"
        try:
            sink({"stage": stage, "label": label, "detail": text})
        except Exception:
            logger.debug("推送进度事件失败", exc_info=True)

    @staticmethod
    def _intents_label(intents: list) -> str:
        """把意图编码转成中文标签，用于进度展示。"""
        names = [INTENT_LABELS.get(str(item).strip(), "") for item in intents]
        return "、".join(dict.fromkeys(name for name in names if name))

    def _emit_text(self, delta: str) -> None:
        """向流式调用方推送一段正文增量；非流式调用时静默忽略。"""
        sink = self._text_sink
        if sink is None or not delta:
            return
        try:
            sink(delta)
        except Exception:
            logger.debug("正文增量推送失败，已忽略", exc_info=True)

    @staticmethod
    def _weather_info_for_prompt(weather_payload: dict) -> str:
        """把天气结果转成提示词里的 weather_info 文本。

        status=skipped 时绝不能把 JSON 直接交给模型：模型会照着 city/date 字段
        补出“天气提示：<未提供> ...”这类占位符，用户看到的是一行残渣。
        """
        status = str((weather_payload or {}).get("status") or "")
        if status == "skipped":
            return (
                "本轮用户没有询问天气。正文里不要出现任何天气、气温或穿衣内容，"
                "不要输出“天气提示”这一行，也不要使用任何占位符。"
            )
        return json.dumps(weather_payload, ensure_ascii=False)

    async def _stream_attraction_answer(self, query_str: str, weather_payload: dict) -> str:
        """流式生成景点/行程正文，返回完整文本。

        原先用 ainvoke 要等整段生成完才拿到第一个字，慢模型下用户会一直盯着
        “正在编排行程”；改成 astream 后首个分片一到就推给前端，感知等待大幅缩短。
        """
        weather_info = self._weather_info_for_prompt(weather_payload)
        chain = SmartVoyagePrompts.attraction_prompt() | self.llm_write
        parts = []
        async for chunk in chain.astream({
            "query": query_str,
            "weather_info": weather_info,
        }):
            piece = getattr(chunk, "content", "")
            if not isinstance(piece, str) or not piece:
                continue
            parts.append(piece)
            self._emit_text(piece)
        return "".join(parts).strip()

    async def chat(self, user_input: str, on_progress=None, on_text=None) -> str:
        """处理一轮用户输入，可选地实时推送阶段进度。

        on_progress: 形如 callback({"stage": ..., "label": ..., "detail": ...}) 的回调。
                     流式入口传入后，用户在推理过程中就能看到进展，而不是只看到转圈。
        """
        previous_sink = self._progress_sink
        previous_text_sink = self._text_sink
        self._progress_sink = on_progress
        self._text_sink = on_text
        try:
            return await self._chat(user_input)
        finally:
            self._progress_sink = previous_sink
            self._text_sink = previous_text_sink

    async def _chat(self, user_input: str) -> str:
        """实际对话流程：意图识别 → 路由 → 专家执行 → 写入记忆。"""
        text = str(user_input or "").strip()
        self.trace_recorder.reset()
        self._weather_cache = {}

        if not text:
            response = "请输入您的出行需求。"
            self.trace_recorder.update(user_input="", response=response, status="input_required")
            return response

        if text.lower() in {"clear", "重置", "清空记忆"}:
            cleared = await self.clear_memory()
            response = (
                "已清空所有历史记忆和当前任务上下文。"
                if cleared else
                "清空数据库记忆失败，已保留当前记忆，请稍后重试。"
            )
            self.trace_recorder.update(
                user_input=text,
                response=response,
                status="cleared" if cleared else "clear_failed",
            )
            return response

        self._emit_progress("intent", "正在理解你的需求")
        await self._record_user_message(text)
        self.trace_recorder.update(user_input=text, status="running")
        try:
            intents, user_queries, follow_up_message = await self.intent_agent(text)
            self.trace_recorder.update(
                intents=intents,
                user_queries=user_queries,
                follow_up_message=follow_up_message,
            )
            intent_text = self._intents_label(intents)
            if intent_text:
                self._emit_progress("intent", "已识别需求", intent_text)

            if "out_of_scope" in intents or not intents:
                response = follow_up_message or (
                    "抱歉，我只能处理天气、票务、租车、旅游团、保险和景点推荐相关的问题。"
                )
            elif follow_up_message:
                response = follow_up_message
            elif self._should_skip_planning(intents):
                response = await self._execute_intents(intents, user_queries)
            else:
                self._emit_progress("planning", "正在制定行程计划")
                plan = await self.planning_agent(intents, user_queries)
                self.trace_recorder.update(plan=plan)
                steps = plan.get("steps") if isinstance(plan, dict) else None
                need_plan = bool(plan.get("need_plan")) if isinstance(plan, dict) else False
                normalized_steps, plan_error = self._normalize_plan_steps(steps)
                if need_plan and normalized_steps:
                    response = await self.react_loop(normalized_steps, user_queries)
                else:
                    if need_plan and plan_error:
                        # 计划不可用时回退为逐意图执行，避免执行半截计划
                        logger.warning("任务计划不可用，回退为逐意图执行: %s", plan_error)
                        self.trace_recorder.update(plan_error=plan_error)
                    response = await self._execute_intents(intents, user_queries)

            self._emit_progress("done", "回复已生成")
            await self._record_assistant_message(response)
            self.trace_recorder.update(response=response, status="completed")
            return response
        except Exception as exc:
            logger.exception(f"处理用户请求失败: {exc}")
            error_message = "抱歉，处理您的请求时出现异常，请稍后重试。"
            await self._record_error_message(error_message)
            self.trace_recorder.update(
                response=error_message,
                status="failed",
                error=str(exc),
            )
            return error_message

    def get_agent_cards(self) -> list:
        """获取所有 A2A 代理的卡片摘要。"""
        return self.agent_registry.get_agent_cards()

    def get_memory_state(self) -> dict:
        """获取当前记忆状态的摘要信息（用于调试和展示）。"""
        snapshot = self.memory.to_dict()
        return {
            "short_term_messages": [
                {
                    "role": "用户" if msg["role"] == "user" else "助手",
                    "content": msg["content"],
                    "timestamp": msg.get("timestamp", ""),
                }
                for msg in snapshot["short_term_messages"][-5:]
            ],
            "user_profile": snapshot["user_profile"],
            "current_task": snapshot["current_task"],
            "entity_history": snapshot["entity_history"][-5:],
        }

    async def clear_memory(self) -> bool:
        """清空所有记忆；数据库清空失败时保留内存状态并返回 False。"""
        cleared = await asyncio.to_thread(self.memory.clear)
        if cleared:
            self.messages.clear()
            self.conversation_history = ""
            self.trace_recorder.reset()
        return cleared

    async def chat_stream(self, user_input: str):
        """兼容入口：等待 chat() 完成后按 24 字符分片输出。

        注意：这不是 token 级流式输出，HTTP SSE 端点会在 api/server.py 中
        等本轮对话完成后再逐片下发，用于演示打字机效果。
        """
        response = await self.chat(user_input)
        chunk_size = 24
        for index in range(0, len(response), chunk_size):
            yield response[index:index + chunk_size]
            await asyncio.sleep(0)


