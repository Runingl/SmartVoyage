"""agent/service.py 纯函数与计划校验的单元测试。

这些测试不实例化 ChatService，因此不需要 LLM、MySQL 或 A2A 服务，
可以直接在本地离线运行：
    python -m unittest discover -s tests -v
"""

import asyncio
import unittest

from agent.service import (
    MAX_PLAN_STEPS,
    ChatService,
    contains_data_source_error,
    contains_explicit_no_data_signal,
    normalize_query_payload,
    query_to_text,
)


class QueryToTextTests(unittest.TestCase):
    def test_string_is_stripped(self):
        self.assertEqual(query_to_text("  北京天气  "), "北京天气")

    def test_dict_prefers_query_key(self):
        self.assertEqual(query_to_text({"query": " 上海 到 成都 "}), "上海 到 成都")

    def test_dict_without_query_key_is_json(self):
        result = query_to_text({"city": "成都", "date": "2026-12-31"})
        self.assertIn('"city": "成都"', result)

    def test_list_is_joined_and_empty_items_skipped(self):
        self.assertEqual(query_to_text(["北京天气", "", None, "高铁"]), "北京天气；高铁")

    def test_none_and_numbers(self):
        self.assertEqual(query_to_text(None), "")
        self.assertEqual(query_to_text(0), "0")


class DateNormalizationTests(unittest.TestCase):
    def test_chinese_date_gets_year(self):
        self.assertEqual(normalize_query_payload("12月31日", 2026), "2026年12月31日")

    def test_existing_year_is_preserved(self):
        self.assertEqual(normalize_query_payload("2027年1月2日", 2026), "2027年1月2日")

    def test_dash_date_gets_year(self):
        self.assertEqual(normalize_query_payload("12-31", 2026), "2026-12-31")

    def test_full_dash_date_not_rewritten(self):
        self.assertEqual(normalize_query_payload("2026-12-31", 2026), "2026-12-31")

    def test_invalid_calendar_date_is_kept(self):
        self.assertEqual(normalize_query_payload("2月30日", 2026), "2月30日")

    def test_nested_structures_are_normalized(self):
        payload = {"city": "成都", "range": ["12月31日", {"start": "1月1日"}]}
        self.assertEqual(
            normalize_query_payload(payload, 2026),
            {"city": "成都", "range": ["2026年12月31日", {"start": "2026年1月1日"}]},
        )

    def test_non_string_values_pass_through(self):
        self.assertEqual(normalize_query_payload(12, 2026), 12)
        self.assertIsNone(normalize_query_payload(None, 2026))


class PlanValidationTests(unittest.TestCase):
    @staticmethod
    def _valid_steps():
        return [
            {"step": 1, "intent": "weather", "action": "查天气", "depends_on": 0},
            {"step": 2, "intent": "attraction", "action": "推景点", "depends_on": 1},
            {"step": 3, "intent": "trip_order", "action": "下单", "depends_on": 2},
        ]

    def test_valid_plan_keeps_order_and_fields(self):
        steps, error = ChatService._normalize_plan_steps(self._valid_steps())
        self.assertEqual(error, "")
        self.assertEqual([s["step"] for s in steps], [1, 2, 3])
        self.assertEqual(steps[1]["depends_on"], 1)
        self.assertEqual(steps[0]["intent"], "weather")

    def test_depends_on_defaults_to_zero(self):
        steps, error = ChatService._normalize_plan_steps([{"intent": "weather"}])
        self.assertEqual(error, "")
        self.assertEqual(steps[0]["depends_on"], 0)
        self.assertEqual(steps[0]["step"], 1)

    def test_empty_plan_rejected(self):
        self.assertEqual(ChatService._normalize_plan_steps([]), ([], "任务计划为空"))
        self.assertEqual(ChatService._normalize_plan_steps(None), ([], "任务计划为空"))

    def test_duplicate_step_number_rejected(self):
        steps = self._valid_steps()
        steps[1]["step"] = 1
        _, error = ChatService._normalize_plan_steps(steps)
        self.assertIn("重复", error)

    def test_missing_dependency_rejected(self):
        steps = self._valid_steps()
        steps[2]["depends_on"] = 9
        _, error = ChatService._normalize_plan_steps(steps)
        self.assertIn("不存在的步骤", error)

    def test_self_dependency_rejected(self):
        steps = self._valid_steps()
        steps[0]["depends_on"] = 1
        _, error = ChatService._normalize_plan_steps(steps)
        self.assertIn("不能依赖自身", error)

    def test_cycle_rejected(self):
        steps = [
            {"step": 1, "intent": "weather", "depends_on": 2},
            {"step": 2, "intent": "attraction", "depends_on": 1},
        ]
        _, error = ChatService._normalize_plan_steps(steps)
        self.assertIn("循环", error)

    def test_too_many_steps_rejected(self):
        steps = [
            {"step": i + 1, "intent": "weather", "depends_on": 0}
            for i in range(MAX_PLAN_STEPS + 1)
        ]
        _, error = ChatService._normalize_plan_steps(steps)
        self.assertIn("超过上限", error)

    def test_missing_intent_rejected(self):
        _, error = ChatService._normalize_plan_steps([{"step": 1, "intent": "  "}])
        self.assertIn("缺少 intent", error)

    def test_non_integer_step_rejected(self):
        _, error = ChatService._normalize_plan_steps([{"step": "第一步", "intent": "weather"}])
        self.assertIn("不是整数", error)

    def test_negative_dependency_rejected(self):
        _, error = ChatService._normalize_plan_steps(
            [{"step": 1, "intent": "weather", "depends_on": -1}]
        )
        self.assertIn("不能为负数", error)

    def test_non_dict_step_rejected(self):
        _, error = ChatService._normalize_plan_steps(["查天气"])
        self.assertIn("格式不正确", error)


class AgentConcurrencyTests(unittest.TestCase):
    """验证「同一专家串行、不同专家并行」的加锁策略。"""

    def _service(self) -> ChatService:
        # 不触发 __init__，避免依赖 LLM / MySQL / A2A
        service = object.__new__(ChatService)
        service._agent_locks = {}
        return service

    def test_same_agent_reuses_one_lock(self):
        service = self._service()

        async def _run():
            first = service._agent_lock("TicketAssistant")
            second = service._agent_lock("TicketAssistant")
            other = service._agent_lock("WeatherQueryAssistant")
            return first is second, first is other, other is service._agent_lock("WeatherQueryAssistant")

        same, differs, stable = asyncio.run(_run())
        self.assertTrue(same)
        self.assertFalse(differs)
        self.assertTrue(stable)

    def test_same_agent_tasks_are_serialized(self):
        service = self._service()

        async def _run():
            events = []

            async def worker(tag: str, delay: float):
                async with service._agent_lock("TicketAssistant"):
                    events.append(f"{tag}-start")
                    await asyncio.sleep(delay)
                    events.append(f"{tag}-end")

            await asyncio.gather(worker("train", 0.05), worker("flight", 0.0))
            return events

        self.assertEqual(
            asyncio.run(_run()),
            ["train-start", "train-end", "flight-start", "flight-end"],
        )

    def test_different_agents_run_in_parallel(self):
        service = self._service()

        async def _run():
            events = []

            async def worker(agent: str, tag: str):
                async with service._agent_lock(agent):
                    events.append(f"{tag}-start")
                    await asyncio.sleep(0.02)
                    events.append(f"{tag}-end")

            await asyncio.gather(
                worker("TicketAssistant", "ticket"),
                worker("WeatherQueryAssistant", "weather"),
            )
            return events

        events = asyncio.run(_run())
        # 两个不同专家的任务都应先开始，再各自结束
        self.assertEqual(set(events[:2]), {"ticket-start", "weather-start"})
        self.assertEqual(set(events[2:]), {"ticket-end", "weather-end"})


class StepResultTests(unittest.TestCase):
    def test_failures_detected(self):
        for text in ("", "   ", "执行失败：超时", "查询失败，请稍后", "数据源暂时不可用，请稍后重试。"):
            self.assertTrue(ChatService._step_result_failed(text), text)

    def test_success_not_marked_failed(self):
        for text in ("成都 12 月 31 日多云，5~12℃", "已为你推荐 3 个景点。"):
            self.assertFalse(ChatService._step_result_failed(text), text)


class SignalDetectionTests(unittest.TestCase):
    def test_explicit_no_data(self):
        self.assertTrue(contains_explicit_no_data_signal("暂无匹配的航班"))
        self.assertTrue(contains_explicit_no_data_signal('{"status": "no_data"}'))
        self.assertFalse(contains_explicit_no_data_signal("G1234 二等座有票"))

    def test_data_source_error(self):
        self.assertTrue(contains_data_source_error("数据库连接失败"))
        self.assertTrue(contains_data_source_error("milvus_unavailable"))
        self.assertFalse(contains_data_source_error("参数有误，请检查日期格式"))


if __name__ == "__main__":
    unittest.main()