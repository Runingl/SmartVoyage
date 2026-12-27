"""agent/conversation.py 记忆模块的单元测试（不依赖真实数据库）。"""

import unittest

from agent.conversation import ConversationMemory


class _BrokenPool:
    """模拟数据库连接池损坏：借连接时直接抛错。"""

    def get_connection(self):
        raise RuntimeError("数据库连接已断开")


class ShortTermMemoryTests(unittest.TestCase):
    def test_messages_trimmed_to_limit(self):
        memory = ConversationMemory(short_term_limit=3)
        for i in range(5):
            memory.add_message("user", f"msg{i}")
        self.assertEqual(len(memory.short_term_messages), 3)
        self.assertEqual([m["content"] for m in memory.short_term_messages], ["msg2", "msg3", "msg4"])

    def test_message_has_full_timestamp(self):
        memory = ConversationMemory()
        memory.add_message("user", "你好")
        timestamp = memory.short_term_messages[-1]["timestamp"]
        self.assertEqual(len(timestamp), 19)
        self.assertRegex(timestamp, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_full_text_when_no_limit(self):
        memory = ConversationMemory()
        memory.add_message("user", "北京天气")
        memory.add_message("assistant", "晴")
        text = memory.get_short_term_text(max_chars=0)
        self.assertIn("User: 北京天气", text)
        self.assertIn("Assistant: 晴", text)

    def test_text_keeps_recent_content(self):
        memory = ConversationMemory()
        memory.add_message("user", "A" * 50)
        memory.add_message("assistant", "B" * 50)
        text = memory.get_short_term_text(max_chars=10)
        self.assertEqual(text, "B" * 10)

    def test_text_respects_char_budget(self):
        memory = ConversationMemory()
        memory.add_message("user", "hi")
        memory.add_message("assistant", "hello")
        text = memory.get_short_term_text(max_chars=12)
        self.assertLessEqual(len(text), 12)
        self.assertTrue(text.endswith("hello"))


class ProfileTests(unittest.TestCase):
    def test_update_profile_normalizes_to_strings(self):
        memory = ConversationMemory()
        memory.update_profile({"seat": "二等座", "bags": 2})
        self.assertEqual(memory.user_profile["seat"], "二等座")
        self.assertEqual(memory.user_profile["bags"], "2")
        self.assertIn("seat: 二等座", memory.get_profile_text())

    def test_empty_profile_text(self):
        self.assertEqual(ConversationMemory().get_profile_text(), "无已知的用户偏好")

    def test_non_dict_rejected(self):
        with self.assertRaises(TypeError):
            ConversationMemory().update_profile(["seat"])

    def test_key_too_long_rejected(self):
        with self.assertRaises(ValueError):
            ConversationMemory().update_profile({"k" * 51: "v"})

    def test_empty_key_rejected(self):
        with self.assertRaises(ValueError):
            ConversationMemory().update_profile({"  ": "v"})

    def test_value_too_long_rejected(self):
        with self.assertRaises(ValueError):
            ConversationMemory().update_profile({"seat": "v" * 201})


class SnapshotTests(unittest.TestCase):
    def test_roundtrip_and_truncation(self):
        memory = ConversationMemory(short_term_limit=10)
        for i in range(5):
            memory.add_message("user", f"m{i}")
        memory.update_profile({"cabin": "经济舱"})
        memory.extract_entities("weather", "成都天气")

        data = memory.to_dict()
        data["short_term_limit"] = 2
        restored = ConversationMemory.from_dict(data)

        self.assertEqual(len(restored.short_term_messages), 2)
        self.assertEqual(restored.short_term_messages[-1]["content"], "m4")
        self.assertEqual(restored.user_profile, {"cabin": "经济舱"})
        self.assertEqual(len(restored.entity_history), 1)

    def test_to_dict_is_deep_copy(self):
        memory = ConversationMemory()
        memory.update_profile({"seat": "二等座"})
        snapshot = memory.to_dict()
        snapshot["user_profile"]["seat"] = "头等舱"
        self.assertEqual(memory.user_profile["seat"], "二等座")

    def test_entity_history_capped_at_20(self):
        data = {
            "short_term_limit": 10,
            "entity_history": [{"type": "weather", "query": str(i)} for i in range(25)],
        }
        self.assertEqual(len(ConversationMemory.from_dict(data).entity_history), 20)

    def test_from_dict_requires_dict(self):
        with self.assertRaises(TypeError):
            ConversationMemory.from_dict("not-a-dict")

    def test_invalid_limit_falls_back_to_default(self):
        self.assertEqual(ConversationMemory.from_dict({"short_term_limit": "abc"}).short_term_limit, 10)
        self.assertEqual(ConversationMemory.from_dict({"short_term_limit": 0}).short_term_limit, 10)


class ClearTests(unittest.TestCase):
    def test_clear_without_db_returns_true(self):
        memory = ConversationMemory()
        memory.add_message("user", "hi")
        memory.update_profile({"seat": "二等座"})
        self.assertTrue(memory.clear())
        self.assertEqual(memory.short_term_messages, [])
        self.assertEqual(memory.user_profile, {})

    def test_clear_failure_keeps_memory(self):
        """数据库清库失败时必须保留内存记忆，避免前端显示已清空但库里仍有数据。"""
        memory = ConversationMemory()
        memory.set_db_connection(_BrokenPool(), auto_load=False)
        # 该场景预期会记录错误日志，用 assertLogs 捕获，避免预期的 traceback 污染测试输出
        with self.assertLogs("SmartVoyage", level="ERROR"):
            memory.add_message("user", "hi")
            self.assertFalse(memory.clear())
        self.assertEqual(len(memory.short_term_messages), 1)

    def test_save_messages_without_db_returns_false(self):
        self.assertFalse(ConversationMemory().save_messages_to_db())


if __name__ == "__main__":
    unittest.main()