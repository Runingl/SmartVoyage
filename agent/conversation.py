"""
需求：实现SmartVoyage的记忆管理模块，包括短期对话记忆、用户偏好记忆和当前任务上下文
支持 MySQL 数据库持久化，服务重启后可通过注入连接自动恢复记忆数据

架构图：

┌────────────────────────────────────────────────────────────────────────────┐
│                         ConversationMemory  类                             │
│                                                                            │
│  ┌─────────────────── 内存层 (Memory) ───────────────────┐                │
│  │                                                        │                │
│  │  short_term_messages[]  ── 短期对话 (最多10条)         │                │
│  │  user_profile{}         ── 用户偏好 (座位/舱位等)      │                │
│  │  current_task{}         ── 当前任务上下文 (类型/城市)   │                │
│  │  entity_history[]       ── 提取的实体历史 (最多20条)    │                │
│  │  _lock (RLock)          ── 串行化内存与数据库读写       │                │
│  └────────────────────┬──────────────────────────────────┘                │
│                       │ add / update / get / load                          │
│                       ▼                                                    │
│  ┌─────────────────── 持久层 (MySQL) ────────────────────┐                │
│  │                                                        │                │
│  │  _db_conn ── 连接池(MySQLConnectionPool) 或单连接       │                │
│  │  set_db_connection() / _db_session()  连接管理          │                │
│  │  _execute_write()  ── 事务提交 / 失败回滚 / 日志记录    │                │
│  │  _execute_read()   ── 查询执行 / 异常日志               │                │
│  │                                                        │                │
│  │  ┌──────────────────────────────────────────────┐     │                │
│  │  │  user_profiles 表                             │     │                │
│  │  │  (profile_key PK, profile_value)              │     │                │
│  │  │  save_profile_to_db()  ← INSERT ... UPSERT   │     │                │
│  │  │  load_profile_from_db()  ← SELECT            │     │                │
│  │  └──────────────────────────────────────────────┘     │                │
│  │  ┌──────────────────────────────────────────────┐     │                │
│  │  │  query_history 表                             │     │                │
│  │  │  (id PK, intent_type, query_content,          │     │                │
│  │  │   query_time)                                 │     │                │
│  │  │  save_entity_to_db()   ← INSERT               │     │                │
│  │  │  load_entities_from_db() ← SELECT ORDER BY    │     │                │
│  │  └──────────────────────────────────────────────┘     │                │
│  │  ┌──────────────────────────────────────────────┐     │                │
│  │  │  short_term_messages 表                       │     │                │
│  │  │  (id PK, role, content, message_time,         │     │                │
│  │  │   message_order)                              │     │                │
│  │  │  save_messages_to_db()   ← DELETE + INSERT    │     │                │
│  │  │  load_messages_from_db() ← SELECT ORDER BY    │     │                │
│  │  └──────────────────────────────────────────────┘     │                │
│  │                                                        │                │
│  │  clear_all_from_db()  ← 同一事务清空三张表             │                │
│  └────────────────────────────────────────────────────────┘                │
│                                                                            │
│  ┌─────────────────── 序列化层 ──────────────────────────┐                │
│  │                                                        │                │
│  │  to_dict()   → 导出记忆快照(深拷贝，含全部实体历史)     │                │
│  │  from_dict() ← 从 dict 恢复记忆 (@classmethod)         │                │
│  └────────────────────────────────────────────────────────┘                │
└────────────────────────────────────────────────────────────────────────────┘

数据流向：

    用户消息 → add_message() → short_term_messages[] → save_messages_to_db()
                                                      → MySQL: short_term_messages 表
                                                      → (事务内 DELETE + 批量 INSERT)

    偏好更新 → update_profile() → user_profile{}     → save_profile_to_db()
                                                      → MySQL: user_profiles 表
                                                      → (INSERT ... ON DUPLICATE KEY UPDATE)

    实体提取 → extract_entities() → entity_history[]  → save_entity_to_db()
                                                      → MySQL: query_history 表
                                                      → (单条 INSERT)

    服务重启 → set_db_connection(..., auto_load=True) / load_from_db()
              load_profile_from_db()   → 恢复 user_profile{}
              load_messages_from_db()  → 恢复 short_term_messages[]
              load_entities_from_db()  → 恢复 entity_history[]

方法分类：

    写操作 (Write)          读操作 (Read)           序列化 (Serialize)
    ──────────────────     ──────────────────      ──────────────────
    add_message()          get_short_term_text()   to_dict()
    update_profile()       get_profile_text()      from_dict()
    update_task_context()
    extract_entities()
    clear()

    持久化 (DB Write)       加载 (DB Read)          连接管理
    ──────────────────     ──────────────────      ──────────────────
    save_messages_to_db()  load_messages_from_db() set_db_connection()
    save_profile_to_db()   load_profile_from_db()  load_from_db()
    save_entity_to_db()    load_entities_from_db() _db_session() / _ensure_db()
    clear_all_from_db()
"""
import copy
import json
import sys
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytz

# 将项目根目录加入 sys.path，保证以脚本或模块方式运行时都能导入根目录日志模块
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from create_logger import logger

_SHANGHAI_TZ = pytz.timezone("Asia/Shanghai")


class ConversationMemory:
    """管理对话记忆的类，包括短期对话、用户偏好和任务上下文

    当前按单用户单会话设计：进程内使用可重入锁串行化内存与数据库操作，
    数据库连接可注入 MySQLConnectionPool 或单个 mysql.connector 连接。
    """

    def __init__(self, short_term_limit: int = 10):
        """初始化内存态记忆容器。

        参数：
            short_term_limit: 短期对话最多保留多少条，用于 prompt 上下文。

        说明：
            本类启动时只创建内存结构；数据库连接由调用方初始化成功后通过
            ``set_db_connection`` 注入，默认会自动加载数据库中的历史记忆。
        """
        if short_term_limit <= 0:
            raise ValueError("short_term_limit 必须大于 0")
        self.short_term_messages = []  # 短期对话消息列表，最多保留short_term_limit条
        self.user_profile = {}  # 用户偏好，如 {"座位喜好": "二等座", "cabin_type": "经济舱"}
        self.current_task = {}  # 当前任务上下文，如 {"type": "train", "departure_city": "北京", "arrival_city": "上海"}
        self.short_term_limit = short_term_limit  # 短期记忆最大长度
        self.entity_history = []  # 历史提取的关键实体
        self._db_conn = None  # 数据库连接或连接池
        self._lock = threading.RLock()  # 单用户并发保护：串行化内存与数据库操作

    # ==================== 连接管理 ====================

    def set_db_connection(self, db_conn, auto_load: bool = True):
        """设置数据库连接或连接池，默认立即从数据库恢复历史记忆。

        参数：
            db_conn: MySQLConnectionPool 或单个 mysql.connector 连接，传 None 表示解绑。
            auto_load: 是否在注入连接后自动加载三张表的记忆数据。
        """
        with self._lock:
            self._db_conn = db_conn
            if db_conn is not None and auto_load:
                self.load_from_db()

    def _is_pool(self) -> bool:
        """判断注入的是连接池还是单个连接。"""
        return callable(getattr(self._db_conn, "get_connection", None))

    def _ensure_db(self):
        """确保数据库连接有效，断开则自动重连。"""
        if self._db_conn is None:
            raise RuntimeError("数据库连接未初始化")
        try:
            if self._is_pool():
                conn = self._db_conn.get_connection()
                try:
                    conn.ping(reconnect=True)
                finally:
                    conn.close()
            else:
                self._db_conn.ping(reconnect=True)
        except Exception as exc:
            raise RuntimeError("数据库连接已断开") from exc

    @contextmanager
    def _db_session(self):
        """获取一个可用连接并串行执行本次数据库操作。

        - 连接池：每次从池中借用连接，结束后归还。
        - 单连接：复用注入的连接，操作全程持有可重入锁，避免跨线程并发使用。
        """
        with self._lock:
            if self._db_conn is None:
                raise RuntimeError("数据库连接未初始化")
            is_pool = self._is_pool()
            conn = None
            try:
                conn = self._db_conn.get_connection() if is_pool else self._db_conn
                conn.ping(reconnect=True)
                yield conn
            finally:
                if is_pool and conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        logger.exception("归还数据库连接失败")

    def _execute_write(self, operation, error_message: str) -> bool:
        """执行写事务：成功提交，失败回滚并记录日志。"""
        if self._db_conn is None:
            return False
        try:
            with self._db_session() as conn:
                cursor = conn.cursor()
                try:
                    operation(cursor)
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        logger.exception("数据库事务回滚失败")
                    raise
                finally:
                    try:
                        cursor.close()
                    except Exception:
                        logger.exception("关闭写游标失败")
            return True
        except Exception:
            logger.exception(error_message)
            return False

    def _execute_read(self, operation, error_message: str):
        """执行查询操作，失败时记录日志并返回 None。"""
        if self._db_conn is None:
            return None
        try:
            with self._db_session() as conn:
                cursor = conn.cursor(dictionary=True)
                try:
                    return operation(cursor)
                finally:
                    try:
                        cursor.close()
                    except Exception:
                        logger.exception("关闭读游标失败")
                    # 结束只读事务，避免单连接复用场景下保留旧数据快照
                    try:
                        conn.rollback()
                    except Exception:
                        logger.exception("结束只读事务失败")
        except Exception:
            logger.exception(error_message)
            return None

    # ==================== 内存记忆操作 ====================

    def add_message(self, role: str, content: str):
        """添加消息到短期记忆，并持久化到数据库"""
        with self._lock:
            self.short_term_messages.append({
                "role": role,
                "content": content,
                # 存完整时间戳，与 short_term_messages.message_time VARCHAR(19) 对齐
                "timestamp": datetime.now(_SHANGHAI_TZ).strftime('%Y-%m-%d %H:%M:%S')
            })
            # 超过限制则移除最旧的消息
            if len(self.short_term_messages) > self.short_term_limit:
                self.short_term_messages = self.short_term_messages[-self.short_term_limit:]
            # 持久化到数据库
            self.save_messages_to_db()

    def get_short_term_text(self, max_chars: int = 6000) -> str:
        """获取短期对话的文本格式，用于意图识别和代理调用。

        max_chars 大于 0 时只保留最近 max_chars 个字符，避免单条超长回复持续
        撑大 prompt；默认 6000 字符对本地演示足够。
        """
        with self._lock:
            lines = []
            for msg in self.short_term_messages:
                role_label = "User" if msg["role"] == "user" else "Assistant"
                lines.append(f"{role_label}: {msg['content']}")
            text = '\n'.join(lines)
        if max_chars > 0 and len(text) > max_chars:
            text = text[-max_chars:]
            # 从换行处截断，尽量不把一条消息劈成两半
            newline = text.find('\n')
            if 0 <= newline < 200:
                text = text[newline + 1:]
        return text

    def update_profile(self, profile_update: Any):
        """更新用户偏好，并持久化到数据库。

        键和值统一转为字符串，并校验字段长度以匹配 user_profiles 表结构。
        """
        if not isinstance(profile_update, dict):
            raise TypeError("profile_update 必须是字典")
        normalized = {}
        for key, value in profile_update.items():
            key_text = str(key).strip()
            value_text = str(value)
            if not key_text:
                raise ValueError("用户偏好键名不能为空")
            if len(key_text) > 50:
                raise ValueError(f"用户偏好键名过长（最多50个字符）：{key_text}")
            if len(value_text) > 200:
                raise ValueError(f"用户偏好值过长（最多200个字符）：{key_text}")
            normalized[key_text] = value_text
        with self._lock:
            self.user_profile.update(normalized)
            self.save_profile_to_db()

    def update_task_context(self, task_update: Any):
        """更新当前任务上下文"""
        if not isinstance(task_update, dict):
            raise TypeError("task_update 必须是字典")
        with self._lock:
            self.current_task.update(task_update)

    def extract_entities(self, intent_type: str, query: str):
        """从查询中提取关键实体到历史，并持久化到数据库"""
        with self._lock:
            self.entity_history.append({
                "type": intent_type,
                "query": query,
                "timestamp": datetime.now(_SHANGHAI_TZ).strftime('%Y-%m-%d %H:%M:%S')
            })
            # 只保留最近20条实体记录
            if len(self.entity_history) > 20:
                self.entity_history = self.entity_history[-20:]
            # 持久化单条到数据库
            self.save_entity_to_db(intent_type, query)

    def get_profile_text(self) -> str:
        """获取用户偏好的文本描述，用于注入到prompt中"""
        with self._lock:
            if not self.user_profile:
                return "无已知的用户偏好"
            items = [f"{k}: {v}" for k, v in self.user_profile.items()]
            return "，".join(items)

    def clear(self) -> bool:
        """清空所有记忆；有数据库时先清库成功再清内存，避免状态不一致。

        返回 True 表示内存与数据库都已清空（无数据库时仅清内存）；
        数据库清空失败时保留内存记忆并返回 False，由上层向用户提示。
        """
        with self._lock:
            if self._db_conn is not None and not self.clear_all_from_db():
                logger.warning("数据库记忆清空失败，保留内存记忆以避免状态不一致")
                return False
            self.short_term_messages = []
            self.user_profile = {}
            self.current_task = {}
            self.entity_history = []
            return True

    # ==================== 序列化 ====================

    def to_dict(self) -> dict:
        """导出记忆为字典快照（深拷贝，包含全部实体历史与短期记忆上限）。"""
        with self._lock:
            return {
                "short_term_messages": copy.deepcopy(self.short_term_messages),
                "user_profile": copy.deepcopy(self.user_profile),
                "current_task": copy.deepcopy(self.current_task),
                "entity_history": copy.deepcopy(self.entity_history),
                "short_term_limit": self.short_term_limit,
            }

    @classmethod
    def from_dict(cls, data: Any, db_connection=None) -> 'ConversationMemory':
        """从字典快照恢复记忆。

        参数：
            data: ``to_dict`` 生成的快照。
            db_connection: 可选，直接绑定数据库连接/连接池，但不自动从库加载，
                避免覆盖快照内容；需要与库同步时可再调用 ``load_from_db``。
        """
        if not isinstance(data, dict):
            raise TypeError("data 必须是字典")
        try:
            limit = int(data.get("short_term_limit", 10))
        except (TypeError, ValueError):
            limit = 10
        if limit <= 0:
            limit = 10
        memory = cls(short_term_limit=limit)

        messages = data.get("short_term_messages") or []
        if isinstance(messages, list):
            memory.short_term_messages = copy.deepcopy(messages)[-limit:]
        profile = data.get("user_profile") or {}
        if isinstance(profile, dict):
            memory.user_profile = copy.deepcopy(profile)
        task_context = data.get("current_task") or {}
        if isinstance(task_context, dict):
            memory.current_task = copy.deepcopy(task_context)
        entities = data.get("entity_history") or []
        if isinstance(entities, list):
            memory.entity_history = copy.deepcopy(entities)[-20:]
        memory._db_conn = db_connection
        return memory

    # ==================== 数据库持久化 ====================

    def load_from_db(self) -> bool:
        """从数据库加载全部记忆（偏好、短期对话、查询历史）。"""
        with self._lock:
            if self._db_conn is None:
                return False
            profile_ok = self.load_profile_from_db()
            messages_ok = self.load_messages_from_db()
            entities_ok = self.load_entities_from_db()
            return profile_ok and messages_ok and entities_ok

    def save_profile_to_db(self) -> bool:
        """将用户偏好持久化到数据库（UPSERT）"""
        with self._lock:
            snapshot = dict(self.user_profile)

        def _operation(cursor):
            for key, value in snapshot.items():
                cursor.execute(
                    "INSERT INTO user_profiles (profile_key, profile_value) "
                    "VALUES (%s, %s) ON DUPLICATE KEY UPDATE profile_value = %s",
                    (key, str(value), str(value))
                )

        return self._execute_write(_operation, "保存用户偏好到数据库失败")

    def load_profile_from_db(self) -> bool:
        """从数据库加载用户偏好"""
        with self._lock:
            def _operation(cursor):
                cursor.execute("SELECT profile_key, profile_value FROM user_profiles")
                return cursor.fetchall()

            rows = self._execute_read(_operation, "从数据库加载用户偏好失败")
            if rows is None:
                return False
            self.user_profile = {
                str(row["profile_key"]): str(row["profile_value"]) for row in rows
            }
            return True

    def save_entity_to_db(self, intent_type: str, query: str) -> bool:
        """将单条查询实体持久化到数据库"""
        now = datetime.now(_SHANGHAI_TZ).strftime('%Y-%m-%d %H:%M:%S')
        query_content = json.dumps({"query": query}, ensure_ascii=False)

        def _operation(cursor):
            cursor.execute(
                "INSERT INTO query_history (intent_type, query_content, query_time) "
                "VALUES (%s, %s, %s)",
                (intent_type, query_content, now)
            )

        return self._execute_write(_operation, "保存查询实体到数据库失败")

    def load_entities_from_db(self, limit: int = 20) -> bool:
        """从数据库加载查询历史，按时间倒序取最近N条"""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 20
        if limit <= 0:
            return False

        with self._lock:
            def _operation(cursor):
                cursor.execute(
                    "SELECT intent_type, query_content, query_time FROM query_history "
                    "ORDER BY query_time DESC, id DESC LIMIT %s",
                    (limit,)
                )
                return cursor.fetchall()

            rows = self._execute_read(_operation, "从数据库加载查询历史失败")
            if rows is None:
                return False
            # 按时间正序排列（倒序取出来后翻转）
            rows.reverse()
            history = []
            for row in rows:
                try:
                    query_data = json.loads(row["query_content"])
                    if isinstance(query_data, dict):
                        query_text = query_data.get("query", "")
                    else:
                        query_text = str(query_data)
                except Exception:
                    query_text = row["query_content"] or ""
                query_time = row.get("query_time")
                if hasattr(query_time, "strftime"):
                    timestamp = query_time.strftime('%Y-%m-%d %H:%M:%S')
                else:
                    timestamp = str(query_time or "")
                history.append({
                    "type": row["intent_type"],
                    "query": query_text,
                    "timestamp": timestamp
                })
            self.entity_history = history[-20:]
            return True

    def save_messages_to_db(self) -> bool:
        """将短期对话覆盖写入数据库（同一事务内先删除旧数据，再写入当前列表）。

        说明：这是单用户本地演示的简单实现，每条消息都会整表重写一次短期对话，
        消息量大时存在写放大；生产环境应改为增量插入并定期清理旧记录。
        """
        with self._lock:
            snapshot = copy.deepcopy(self.short_term_messages)

        def _operation(cursor):
            cursor.execute("DELETE FROM short_term_messages")
            for i, msg in enumerate(snapshot):
                timestamp = str(msg.get("timestamp") or "").strip()
                if len(timestamp) == 8 and timestamp.count(":") == 2:
                    # 兼容旧的 HH:MM:SS 格式，补上当天日期
                    timestamp = f"{datetime.now(_SHANGHAI_TZ).strftime('%Y-%m-%d')} {timestamp}"
                timestamp = timestamp[:19]
                cursor.execute(
                    "INSERT INTO short_term_messages (role, content, message_time, message_order) "
                    "VALUES (%s, %s, %s, %s)",
                    (msg["role"], msg["content"], timestamp, i)
                )

        return self._execute_write(_operation, "保存短期对话到数据库失败")

    def load_messages_from_db(self) -> bool:
        """从数据库加载短期对话"""
        with self._lock:
            def _operation(cursor):
                cursor.execute(
                    "SELECT role, content, message_time FROM short_term_messages "
                    "ORDER BY message_order ASC"
                )
                return cursor.fetchall()

            rows = self._execute_read(_operation, "从数据库加载短期对话失败")
            if rows is None:
                return False
            messages = [
                {"role": row["role"], "content": row["content"], "timestamp": row["message_time"]}
                for row in rows
            ]
            self.short_term_messages = messages[-self.short_term_limit:]
            return True

    def clear_all_from_db(self) -> bool:
        """在同一个事务中清空数据库中所有记忆数据"""
        def _operation(cursor):
            cursor.execute("DELETE FROM short_term_messages")
            cursor.execute("DELETE FROM query_history")
            cursor.execute("DELETE FROM user_profiles")

        return self._execute_write(_operation, "清空数据库记忆失败")
