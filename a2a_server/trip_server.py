"""行程 A2A 服务：通过独立 MCP 服务处理租车、旅游团和保险。"""
# ruff: noqa: E402

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

# 行程 A2A 负责理解用户任务，租车、旅游团和保险能力由远程 MCP 提供。
from langchain.agents import create_agent
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from mcp import Client
from python_a2a import (
    A2AServer,
    AgentCard,
    AgentSkill,
    TaskState,
    TaskStatus,
    run_server,
)

# 将项目根目录加入 sys.path，保证以脚本或模块方式运行时都能导入根目录配置
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.contracts import (
    ExpertResult,
    close_llm_clients,
    current_date_str,
    extract_task_query,
)
from config import Config
from create_logger import logger

conf = Config()
# 通过环境变量覆盖地址，支持多个实例并行部署。
MCP_URL = os.getenv("TRIP_MCP_URL", "http://127.0.0.1:8003").rstrip("/")
A2A_PORT = int(os.getenv("TRIP_A2A_PORT", "5007"))
A2A_URL = os.getenv("TRIP_A2A_URL", f"http://127.0.0.1:{A2A_PORT}")

# 统一超时预算：LLM 单次 45s、最多重试 1 次，MCP 读 30s，整体任务 90s。
LLM_TIMEOUT = float(os.getenv("A2A_LLM_TIMEOUT", "45"))
LLM_MAX_RETRIES = int(os.getenv("A2A_LLM_MAX_RETRIES", "1"))
MCP_READ_TIMEOUT = float(os.getenv("MCP_READ_TIMEOUT_SECONDS", "30"))
AGENT_TIMEOUT = float(os.getenv("A2A_AGENT_TIMEOUT", "90"))

AGENT_NAME = "TripAssistant"
MAX_TASKS = 100

agent_card = AgentCard(
    name=AGENT_NAME,
    description="通过 MCP 提供租车、旅游团和保险服务的行程助手",
    url=A2A_URL,
    version="3.0.0",
    skills=[
        AgentSkill(
            name="trip_service",
            description="查询或预订租车、旅游团和旅行保险",
            examples=["查询北京租车", "购买综合型旅行保险"],
        )
    ],
)


def text_artifact(text: str):
    """将 Agent 回复包装成 python_a2a 的 artifacts 结构。"""
    return [{"parts": [{"type": "text", "text": str(text)}]}]


def message_text(message) -> str:
    """把 LangChain 的消息对象或内容块列表统一转换为字符串。"""
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in content
        )
    return str(content)


def extract_tool_text(result) -> str:
    """提取 MCP CallToolResult 中的文本内容。"""
    parts = []
    for item in getattr(result, "content", None) or []:
        text = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
        if text is not None:
            parts.append(str(text))
    if parts:
        return "\n".join(parts)
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    return str(result)


def _mcp_error_payload(error_code: str, message: str) -> str:
    """构造供模型读取的统一 MCP 错误 JSON。"""
    return json.dumps(
        {"status": "error", "error_code": error_code, "message": message, "data": []},
        ensure_ascii=False,
    )


async def call_trip_mcp_tool(tool_name: str, arguments: dict[str, Any]) -> str:
    """调用远程行程 MCP 工具。

    每次调用建立独立 MCP 会话，避免在不同 asyncio.run 事件循环之间复用连接；
    设置读超时并过滤值为 None 的可选参数，同时检查 CallToolResult.is_error。
    """
    clean_args = {key: value for key, value in arguments.items() if value is not None}
    try:
        async with Client(
            f"{MCP_URL}/mcp", read_timeout_seconds=MCP_READ_TIMEOUT
        ) as client:
            result = await client.call_tool(tool_name, clean_args)
    except Exception:
        logger.exception("调用行程 MCP 工具失败: %s", tool_name)
        return _mcp_error_payload("mcp_unavailable", "MCP 工具服务暂时不可用，请稍后重试。")

    if getattr(result, "is_error", False) or getattr(result, "isError", False):
        logger.warning("行程 MCP 工具返回错误标记: %s", tool_name)
        return _mcp_error_payload("mcp_tool_error", "MCP 工具调用失败，请检查参数或稍后重试。")
    return extract_tool_text(result)


def build_langchain_tool(tool) -> StructuredTool:
    """把 MCP 工具描述转换为 LangChain 可调用的工具。"""

    async def _invoke(**kwargs) -> str:
        return await call_trip_mcp_tool(tool.name, kwargs)

    return StructuredTool.from_function(
        coroutine=_invoke,
        name=tool.name,
        description=tool.description or tool.name,
        args_schema=tool.input_schema or {"type": "object", "properties": {}},
    )


async def get_trip_tools() -> list[StructuredTool]:
    """从远程 MCP 服务拉取工具清单并转换为 LangChain 工具。"""
    async with Client(
        f"{MCP_URL}/mcp", read_timeout_seconds=MCP_READ_TIMEOUT
    ) as client:
        result = await client.list_tools()
    return [build_langchain_tool(tool) for tool in result.tools]


async def run_trip_agent(query: str) -> str:
    """通过远程行程 MCP 工具处理一次租车、旅游团或保险任务。"""
    # 按组件校验 LLM 配置，只有 A2A 推理需要模型凭据
    conf.require_llm()
    # 运行时获取工具，确保 Agent 与 MCP 服务端实际暴露的能力一致。
    tools = await get_trip_tools()
    system_prompt = f"""你是行程管家，只能通过提供的 MCP 工具处理租车、旅游团和保险。
先判断用户是在查询还是预订，再提取工具所需参数。
租车需要上车城市、还车城市和日期，车型可选；旅游团需要描述需求的 query_text，城市可选；保险类型可选。
缺少必要参数时向用户追问，不能编造价格、余票、库存或旅游团信息。
如果工具返回 status=no_data，只能说明数据库中暂无匹配行程记录。
如果工具返回 status=error，必须原样保留 error_code 和 message，说明对应原因（参数错误或数据源不可用）。
无数据或错误时禁止补写租车价格、保险价格、旅游团价格、库存或所谓参考均价。
最终只输出 JSON 对象，不要使用 Markdown。字段固定为 status、agent、data、message、source、error_code，其中 agent 固定为 TripAssistant。
status 只能是 success、no_data、error、input_required；查询成功时 data 必须来自工具返回的 data 原文。
当前日期是 {current_date_str(conf.weather_timezone)}。"""
    # 每次调用新建模型实例，避免 httpx 异步客户端缓存绑定到已关闭的事件循环
    llm = ChatOpenAI(
        model=conf.model_name,
        base_url=conf.base_url,
        api_key=conf.api_key,
        temperature=conf.temperature,
        timeout=LLM_TIMEOUT,
        max_retries=LLM_MAX_RETRIES,
    )
    try:
        agent = create_agent(model=llm, tools=tools, system_prompt=system_prompt)
        response = await agent.ainvoke({
            "messages": [{"role": "user", "content": query}]
        })
        # A2A 只需要最终文本，不把工具调用中间消息继续向上游传递。
        return message_text(response["messages"][-1])
    finally:
        # 释放模型内部的同步/异步 HTTP 客户端，避免每次请求泄漏连接
        await close_llm_clients(llm)


class TripServer(A2AServer):
    """处理行程查询和预订任务的 A2A 服务。"""

    def __init__(self):
        """绑定 TripAssistant 的 Agent Card。

        该卡片声明租车、旅游团、保险相关能力，主服务据此把行程类意图路由到本服务。
        """
        super().__init__(agent_card=agent_card)
        # 当前未实现流式响应，显式声明为 false，避免误导客户端调用流式接口
        if isinstance(getattr(self.agent_card, "capabilities", None), dict):
            self.agent_card.capabilities["streaming"] = False

    def _prune_tasks(self, current_task_id=None):
        """限制内存中的任务缓存数量，避免长期运行无限增长。"""
        while len(self.tasks) >= MAX_TASKS:
            removed = False
            for task_id in list(self.tasks.keys()):
                if task_id == current_task_id:
                    continue
                self.tasks.pop(task_id, None)
                removed = True
                break
            if not removed:
                break

    def handle_task(self, task):
        """处理 A2A 任务并根据 Agent 结果设置任务状态。"""
        self._prune_tasks(getattr(task, "id", None))
        # 兼容 python-a2a 消息结构、字符串内容以及 Google A2A parts 数组
        query = extract_task_query(task)
        if not query:
            # 缺少用户问题时等待补充输入，避免触发无效的 MCP 调用。
            task.artifacts = text_artifact(
                ExpertResult.input_required(
                    AGENT_NAME,
                    "请提供行程查询或预订内容。",
                    source="mcp",
                ).to_json()
            )
            task.status = TaskStatus(state=TaskState.INPUT_REQUIRED)
            return task

        try:
            # 外层总超时兜底，防止 MCP 或 LLM 长时间挂起
            result = asyncio.run(
                asyncio.wait_for(run_trip_agent(query), timeout=AGENT_TIMEOUT)
            )
            if not str(result or "").strip():
                expert_result = ExpertResult.error(
                    AGENT_NAME,
                    "行程查询返回空结果，请稍后重试。",
                    error_code="agent_empty_response",
                    source="mcp",
                )
            else:
                expert_result = ExpertResult.from_text(
                    result,
                    agent=AGENT_NAME,
                    source="mcp",
                )
            task.artifacts = text_artifact(expert_result.to_json())
            state_map = {
                "input_required": TaskState.INPUT_REQUIRED,
                "failed": TaskState.FAILED,
                "completed": TaskState.COMPLETED,
            }
            task.status = TaskStatus(state=state_map[expert_result.task_state()])
        except asyncio.TimeoutError:
            logger.error("行程查询超时（超过 %.1fs）", AGENT_TIMEOUT)
            task.artifacts = text_artifact(
                ExpertResult.error(
                    AGENT_NAME,
                    "行程查询超时，请稍后重试。",
                    error_code="agent_timeout",
                    source="mcp",
                ).to_json()
            )
            task.status = TaskStatus(state=TaskState.FAILED)
        except Exception as exc:
            # 异常细节只写日志，不向调用方回显堆栈或内部地址
            logger.exception("行程 MCP 查询失败: %s", exc)
            task.artifacts = text_artifact(
                ExpertResult.error(
                    AGENT_NAME,
                    "行程处理失败，请稍后重试。",
                    error_code="agent_execution_failed",
                    source="mcp",
                ).to_json()
            )
            task.status = TaskStatus(state=TaskState.FAILED)
        return task


if __name__ == "__main__":
    # A2A 与行程 MCP 分开启动，两个进程之间通过 Streamable HTTP 通信。
    server = TripServer()
    bind_host = os.getenv("TRIP_A2A_BIND_HOST", "127.0.0.1")
    print(f"[{server.agent_card.name}] 已启动，在 {A2A_URL}")
    print(f"[{server.agent_card.name}] MCP 地址: {MCP_URL}/mcp")
    run_server(server, host=bind_host, port=A2A_PORT)
