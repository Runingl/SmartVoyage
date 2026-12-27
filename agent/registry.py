"""SmartVoyage A2A Agent 注册表。

AgentRegistry 是主控对话服务和独立 A2A 专家服务之间的边界层，负责维护
“有哪些专家 Agent、它们部署在哪里、声明了什么能力”，业务查询不在这里执行。

启动流程：

    ChatService
        │
        ▼
    AgentRegistry()
        ├─ 读取 WEATHER_A2A_URL / TICKET_A2A_URL / TRIP_A2A_URL
        ├─ get_available_tools() → 生成供提示词使用的工具清单
        ├─ get_agent_cards()     → 返回专家卡片摘要（配置信息 + 快速连通性探测）
        └─ get_agent(name)       → 懒加载 A2AClient 发送 A2A 任务

说明：
    A2AClient 采用懒加载并缓存，卡片探测使用短超时，且只在锁外构造网络客户端；
    探测失败或卡片名称不匹配的客户端不会进入缓存，避免长期持有“Unknown Agent”。
    三个 A2A 服务默认端口分别为 5005（天气）、5006（票务）、5007（行程）。
"""
# ruff: noqa: E402

import copy
import os
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from python_a2a import A2AClient

# 将项目根目录加入 sys.path，保证以脚本或模块方式运行时都能导入根目录日志模块
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from create_logger import logger

# 与 a2a_server 中各专家 AgentCard 保持一致的默认元数据，服务离线时也能生成工具清单
_DEFAULT_CARD_META = {
    "WeatherQueryAssistant": {
        "description": "通过 MCP 提供天气查询服务的助手",
        "skills": ["weather_service: 查询指定城市和日期范围的天气预报"],
    },
    "TicketAssistant": {
        "description": "通过 MCP 提供票务查询和预订服务的助手",
        "skills": ["ticket_service: 查询或预订火车票、机票和演出票"],
    },
    "TripAssistant": {
        "description": "通过 MCP 提供租车、旅游团和保险服务的行程助手",
        "skills": ["trip_service: 查询或预订租车、旅游团和旅行保险"],
    },
}


def _is_tcp_reachable(url: str, timeout: float = 0.4) -> bool:
    """快速 TCP 连通性探测，用于卡片状态展示，不触发 A2A 客户端构造。"""
    try:
        parsed = urlparse(url if "://" in url else f"http://{url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (ValueError, OSError):
        return False


class AgentRegistry:
    """注册 A2A 专家 Agent，并向上层暴露统一的调用与卡片查询接口。"""

    def __init__(self, timeout: float | None = None):
        """读取环境变量配置，初始化懒加载客户端缓存。"""
        self.agent_urls = {
            "WeatherQueryAssistant": (
                os.getenv("WEATHER_A2A_URL")
                or f"http://127.0.0.1:{os.getenv('WEATHER_A2A_PORT', '5005')}"
            ).rstrip("/"),
            "TicketAssistant": (
                os.getenv("TICKET_A2A_URL")
                or f"http://127.0.0.1:{os.getenv('TICKET_A2A_PORT', '5006')}"
            ).rstrip("/"),
            "TripAssistant": (
                os.getenv("TRIP_A2A_URL")
                or f"http://127.0.0.1:{os.getenv('TRIP_A2A_PORT', '5007')}"
            ).rstrip("/"),
        }
        # A2A 调用链路包含 LLM 与 MCP 查询，超时时间留给长链路调用
        self.timeout = timeout or float(os.getenv("A2A_CLIENT_TIMEOUT", "120"))
        # 卡片探测使用短超时，避免离线专家按完整调用超时等待多个端点
        self.card_timeout = min(self.timeout, float(os.getenv("A2A_CARD_TIMEOUT", "3")))
        self.probe_timeout = float(os.getenv("A2A_PROBE_TIMEOUT", "0.4"))
        self.probe_ttl = float(os.getenv("A2A_PROBE_TTL", "5"))
        self._clients: dict[str, A2AClient] = {}
        self._lock = threading.Lock()
        self._probe_cache: dict[str, tuple[bool, float]] = {}

    def _is_reachable(self, agent_name: str, agent_url: str) -> bool:
        """带短 TTL 缓存的 TCP 连通性探测，避免健康检查频繁握手。"""
        now = time.monotonic()
        with self._lock:
            cached = self._probe_cache.get(agent_name)
            if cached and cached[1] > now:
                return cached[0]
        reachable = _is_tcp_reachable(agent_url, timeout=self.probe_timeout)
        with self._lock:
            self._probe_cache[agent_name] = (reachable, now + self.probe_ttl)
        return reachable

    def _clear_probe_cache(self, agent_name: str):
        """清理探测缓存，使下次调用重新探测。"""
        with self._lock:
            self._probe_cache.pop(agent_name, None)

    def get_agent(self, agent_name: str):
        """按名称懒加载并返回 A2AClient；未注册、离线或卡片校验失败返回 None。"""
        agent_url = self.agent_urls.get(agent_name)
        if not agent_url:
            return None
        with self._lock:
            client = self._clients.get(agent_name)
        if client is not None:
            return client

        # 先做快速 TCP 探测：专家未启动时不构造 A2AClient，避免多次长超时重试
        if not self._is_reachable(agent_name, agent_url):
            logger.warning(f"A2A 专家离线，跳过客户端初始化：{agent_name} ({agent_url})")
            return None

        # 网络构造放在锁外，避免阻塞其他 Agent 的并发调用
        try:
            client = A2AClient(agent_url, timeout=self.card_timeout)
        except Exception:
            logger.exception(f"初始化 A2A 客户端失败：{agent_name} ({agent_url})")
            self._clear_probe_cache(agent_name)
            return None

        card = getattr(client, "agent_card", None)
        card_name = getattr(card, "name", "") if card else ""
        if card_name != agent_name:
            # A2AClient 卡片拉取失败时会生成 Unknown Agent，不能作为可用客户端缓存
            logger.warning(
                f"A2A 专家卡片校验失败：{agent_name} ({agent_url})，实际卡片={card_name or 'unknown'}"
            )
            self._clear_probe_cache(agent_name)
            return None

        # 构造阶段只用短超时拉卡片，实际任务调用恢复完整超时预算
        client.timeout = self.timeout
        with self._lock:
            existing = self._clients.get(agent_name)
            if existing is not None:
                return existing
            self._clients[agent_name] = client
        return client

    def get_agent_cards(self) -> list:
        """读取所有 Agent Card 摘要，状态通过快速 TCP 探测判断在线或离线。"""
        cards = []
        for agent_name, agent_url in self.agent_urls.items():
            meta = _DEFAULT_CARD_META.get(agent_name, {})
            skills = list(meta.get("skills", []))
            description = meta.get("description", "")
            status = "在线" if self._is_reachable(agent_name, agent_url) else "离线"

            with self._lock:
                client = self._clients.get(agent_name)
            if client is not None:
                card = getattr(client, "agent_card", None)
                card_name = getattr(card, "name", "") if card else ""
                if card_name == agent_name:
                    description = getattr(card, "description", description) or description
                    card_skills = getattr(card, "skills", None) or []
                    skills = [
                        f"{skill.name}: {skill.description}" for skill in card_skills
                    ] or skills

            cards.append({
                "name": agent_name,
                "skills": skills,
                "description": description,
                "url": agent_url,
                "status": status,
            })
        return copy.deepcopy(cards)

    def get_available_tools(self) -> str:
        """把 Agent Card 转换成提示词可读的工具列表文本。"""
        lines = []
        for card in self.get_agent_cards():
            lines.append(f"- Agent: {card['name']}, {card['description']}")
            for skill in card["skills"]:
                lines.append(f"  Skill: {skill}")
        return "\n".join(lines)
