"""agent/contracts.py 跨层契约的单元测试。"""

import json
import unittest
from types import SimpleNamespace

from agent.contracts import (
    ExpertResult,
    extract_message_text,
    extract_task_query,
    normalize_error_code,
    normalize_status,
    parse_json_object,
)


class ParseJsonObjectTests(unittest.TestCase):
    def test_plain_object(self):
        self.assertEqual(parse_json_object('{"a": 1}'), {"a": 1})

    def test_fenced_object(self):
        text = "```json\n{\"status\": \"success\", \"data\": []}\n```"
        self.assertEqual(parse_json_object(text)["status"], "success")

    def test_object_with_surrounding_text(self):
        self.assertEqual(parse_json_object('结果如下：{"a": 2} 以上。'), {"a": 2})

    def test_invalid_returns_none(self):
        self.assertIsNone(parse_json_object("not json"))
        self.assertIsNone(parse_json_object(""))
        self.assertIsNone(parse_json_object(None))

    def test_json_array_returns_none(self):
        self.assertIsNone(parse_json_object("[1, 2, 3]"))


class StatusNormalizationTests(unittest.TestCase):
    def test_aliases(self):
        cases = {
            "ok": "success",
            "COMPLETED": "success",
            "no-data": "no_data",
            "not_found": "no_data",
            "failed": "error",
            "service_unavailable": "error",
            "input-required": "input_required",
            "need_more_info": "input_required",
        }
        for raw, expected in cases.items():
            self.assertEqual(normalize_status(raw), expected, raw)

    def test_unknown_status_with_error_code_is_error(self):
        self.assertEqual(normalize_status("weird", "E100"), "error")

    def test_unknown_status_without_code_defaults_success(self):
        self.assertEqual(normalize_status(None), "success")
        self.assertEqual(normalize_status("weird"), "success")


class ErrorCodeTests(unittest.TestCase):
    def test_success_codes_ignored(self):
        for value in (None, "", "0", "200", "OK", " success ", "null"):
            self.assertIsNone(normalize_error_code(value), value)

    def test_real_code_kept(self):
        self.assertEqual(normalize_error_code("E100"), "E100")
        self.assertEqual(normalize_error_code(5001), "5001")


class ExpertResultTests(unittest.TestCase):
    def test_plain_text_is_success_message(self):
        result = ExpertResult.from_text("成都明日多云", agent="WeatherQueryAssistant")
        self.assertEqual(result.status, "success")
        self.assertEqual(result.message, "成都明日多云")
        self.assertEqual(result.agent, "WeatherQueryAssistant")

    def test_json_success_parsed(self):
        payload = {"status": "success", "data": [{"city": "成都"}], "message": "ok", "source": "mcp"}
        result = ExpertResult.from_text(json.dumps(payload), agent="WeatherQueryAssistant")
        self.assertEqual(result.status, "success")
        self.assertEqual(result.data, [{"city": "成都"}])
        self.assertEqual(result.source, "mcp")
        self.assertFalse(result.unavailable)

    def test_single_object_data_wrapped_in_list(self):
        payload = {"status": "success", "data": {"city": "成都"}}
        self.assertEqual(ExpertResult.from_text(json.dumps(payload)).data, [{"city": "成都"}])

    def test_error_code_forces_error_status(self):
        payload = {"status": "success", "code": "E500", "message": "写入失败"}
        result = ExpertResult.from_text(json.dumps(payload))
        self.assertEqual(result.status, "error")
        self.assertEqual(result.error_code, "E500")
        self.assertTrue(result.unavailable)
        self.assertIn("写入失败", result.summary_input())

    def test_non_error_code_does_not_flip_status(self):
        payload = {"status": "success", "code": 200, "data": []}
        self.assertEqual(ExpertResult.from_text(json.dumps(payload)).status, "success")

    def test_not_found_maps_to_no_data(self):
        result = ExpertResult.from_text('{"status": "not_found"}')
        self.assertEqual(result.status, "no_data")
        self.assertTrue(result.unavailable)

    def test_agent_name_from_caller_wins(self):
        payload = {"status": "success", "agent": "FakeAgent"}
        self.assertEqual(ExpertResult.from_text(json.dumps(payload), agent="TicketAssistant").agent, "TicketAssistant")

    def test_factories(self):
        self.assertEqual(ExpertResult.input_required("A", "请补充城市").status, "input_required")
        error = ExpertResult.error("A", "失败了", error_code="mcp_tool_error")
        self.assertEqual(error.status, "error")
        self.assertEqual(error.error_code, "mcp_tool_error")
        self.assertEqual(error.source, "mcp")

    def test_task_state_mapping(self):
        self.assertEqual(ExpertResult(status="success").task_state(), "completed")
        self.assertEqual(ExpertResult(status="no_data").task_state(), "completed")
        self.assertEqual(ExpertResult(status="input_required").task_state(), "input_required")
        self.assertEqual(ExpertResult(status="error").task_state(), "failed")

    def test_to_dict_keys_are_stable(self):
        self.assertEqual(
            set(ExpertResult().to_dict()),
            {"status", "agent", "data", "message", "source", "error_code"},
        )


class MessageExtractionTests(unittest.TestCase):
    def test_string(self):
        self.assertEqual(extract_message_text("  成都天气  "), "成都天气")

    def test_none(self):
        self.assertEqual(extract_message_text(None), "")

    def test_content_dict_text(self):
        self.assertEqual(extract_message_text({"content": {"text": "高铁票"}}), "高铁票")

    def test_content_dict_parts(self):
        message = {"content": {"parts": [{"text": "北京"}, {"text": "天气"}]}}
        self.assertEqual(extract_message_text(message), "北京天气")

    def test_top_level_parts(self):
        message = {"parts": [{"text": "上海"}, {"text": "到成都"}]}
        self.assertEqual(extract_message_text(message), "上海到成都")

    def test_object_with_content_attribute(self):
        message = SimpleNamespace(content=SimpleNamespace(text="租车"))
        self.assertEqual(extract_message_text(message), "租车")

    def test_task_query(self):
        task = {"message": {"content": {"text": "春节去成都"}}}
        self.assertEqual(extract_task_query(task), "春节去成都")
        self.assertEqual(extract_task_query(None), "")


if __name__ == "__main__":
    unittest.main()