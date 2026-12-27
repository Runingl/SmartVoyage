"""景点 + 天气链路的关键纯函数测试。

覆盖“成都三日游 + 明天天气”这类多意图请求依赖的三件事：
    - 从查询里回显用户已明确的日期、城市（用于无数据提示）
    - 识别“三日游 / 3天”这类行程天数（用于按天组织行程）
    - 天气无数据时不再让用户重复确认已知信息

这些用例不依赖 LLM、MySQL 和 A2A 服务，可离线运行：
    python -m unittest discover -s tests -v
"""

import json
import unittest

from agent.service import (
    ChatService,
    extract_city_label,
    extract_date_label,
    extract_trip_days,
    format_date_label,
    normalize_weather_rows,
    _wants_weather,
)


class ExtractDateLabelTests(unittest.TestCase):
    def test_dash_date(self):
        self.assertEqual(extract_date_label("成都2026-12-27天气"), "2026-12-27")

    def test_chinese_date(self):
        self.assertEqual(extract_date_label("成都2026年12月27日的天气"), "2026-12-27")

    def test_relative_date_is_not_guessed(self):
        # 相对日期在意图识别阶段才被改写成绝对日期，这里不做猜测
        self.assertEqual(extract_date_label("成都明天天气"), "")

    def test_invalid_calendar_date_returns_empty(self):
        self.assertEqual(extract_date_label("2026-02-30 天气"), "")


class ExtractCityLabelTests(unittest.TestCase):
    def test_city_with_dash_date(self):
        self.assertEqual(extract_city_label("成都2026-12-27的天气"), "成都")

    def test_city_with_noise_words(self):
        self.assertEqual(extract_city_label("帮我查一下北京明天天气"), "北京")

    def test_no_city_left_after_removing_noise(self):
        self.assertEqual(extract_city_label("明天天气怎么样"), "")


class ExtractTripDaysTests(unittest.TestCase):
    def test_chinese_days(self):
        self.assertEqual(extract_trip_days("帮我推荐成都三日游必去的景点"), 3)

    def test_arabic_days(self):
        self.assertEqual(extract_trip_days("成都3天行程"), 3)

    def test_two_days(self):
        self.assertEqual(extract_trip_days("广州两天怎么玩"), 2)

    def test_date_is_not_treated_as_days(self):
        # “12月3日”是日期，不是 3 天行程
        self.assertEqual(extract_trip_days("推荐成都2026年12月3日的景点"), 0)

    def test_out_of_range_days_ignored(self):
        self.assertEqual(extract_trip_days("成都十日游"), 0)


class WeatherNoDataReplyTests(unittest.TestCase):
    def test_reply_repeats_known_city_and_date(self):
        reply = ChatService._no_data_reply("WeatherQueryAssistant", "成都 2026-12-27 天气")
        self.assertIn("成都", reply)
        self.assertIn("2026-12-27", reply)
        self.assertIn("暂未收录", reply)

    def test_reply_does_not_ask_to_confirm_known_info(self):
        reply = ChatService._no_data_reply("WeatherQueryAssistant", "成都 2026-12-27 天气")
        self.assertNotIn("请确认城市", reply)
        self.assertNotIn("补充年份", reply)

    def test_fallback_passes_query_into_no_data_reply(self):
        raw = json.dumps(
            {"status": "no_data", "data": [], "message": "未找到天气数据，请确认城市和日期。"},
            ensure_ascii=False,
        )
        reply = ChatService._fallback_service_reply(
            "WeatherQueryAssistant", raw, "成都2026年12月27日天气"
        )
        self.assertIn("2026-12-27", reply)
        self.assertIn("成都", reply)

    def test_ticket_no_data_keeps_generic_hint(self):
        raw = json.dumps({"status": "no_data", "data": []}, ensure_ascii=False)
        reply = ChatService._fallback_service_reply(
            "TicketQueryAssistant", raw, "北京到上海 2026-12-27 高铁"
        )
        self.assertIn("票务", reply)


class FormatDateLabelTests(unittest.TestCase):
    def test_iso_date_to_chinese(self):
        self.assertEqual(format_date_label("2026-12-27"), "12月27日")

    def test_empty_and_invalid_kept_as_is(self):
        self.assertEqual(format_date_label(""), "")
        self.assertEqual(format_date_label("明天"), "明天")

    def test_impossible_date_kept_as_is(self):
        self.assertEqual(format_date_label("2026-02-30"), "2026-02-30")


class WeatherNoteTests(unittest.TestCase):
    """正文结尾的天气提示必须由代码补齐，避免模型写漏或截断。"""

    no_data = {
        "status": "no_data",
        "city": "成都",
        "start_date": "2026-12-27",
        "end_date": "2026-12-29",
        "data": [],
    }

    def test_missing_note_is_appended(self):
        answer = ChatService._ensure_weather_note("**第1天** 主题：市区漫步", self.no_data)
        self.assertIn("天气提示：成都 12月27日—12月29日", answer)
        self.assertIn("出发前建议查看实时天气", answer)

    def test_truncated_note_is_replaced_with_complete_one(self):
        answer = "**第1天** 主题：市区漫步\n天气提示：成都 2026-12-27—2026-12-29 天气数据暂未收录"
        result = ChatService._ensure_weather_note(answer, self.no_data)
        self.assertEqual(result.count("天气提示"), 1)
        self.assertIn("出发前建议查看实时天气", result)

    def test_single_day_range_prints_one_date(self):
        payload = dict(self.no_data, end_date="2026-12-27")
        result = ChatService._ensure_weather_note("第1天：宽窄巷子", payload)
        self.assertIn("天气提示：成都 12月27日", result)
        self.assertNotIn("12月27日—12月27日", result)

    def test_success_note_uses_real_rows_only(self):
        payload = {
            "status": "success",
            "city": "成都",
            "start_date": "2026-12-27",
            "end_date": "2026-12-27",
            "data": [{"fx_date": "2026-12-27", "text_day": "多云", "temp_min": 5, "temp_max": 12}],
        }
        result = ChatService._ensure_weather_note("第1天：宽窄巷子", payload)
        self.assertIn("12月27日 多云 5~12℃", result)

    def test_unavailable_note_mentions_city(self):
        result = ChatService._ensure_weather_note(
            "第1天：宽窄巷子", {"status": "unavailable", "city": "成都"}
        )
        self.assertIn("天气提示：成都的天气暂时取不到", result)

    def test_unknown_status_leaves_answer_untouched(self):
        answer = "第1天：宽窄巷子"
        self.assertEqual(ChatService._ensure_weather_note(answer, {"status": ""}), answer)


class NormalizeWeatherRowsTests(unittest.TestCase):
    """天气 MCP 工具返回嵌套结构，早期代码按扁平结构解析，两种都必须能用。"""

    def test_nested_schema(self):
        payload = {"data": [{"city": "成都", "dates": [
            {"date": "2026-12-27", "weather": "多云", "temp_min": 5, "temp_max": 12},
            {"date": "2026-12-28", "weather": "阴", "temp_min": 4, "temp_max": 10},
        ]}]}
        rows = normalize_weather_rows(payload)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["date"], "2026-12-27")
        self.assertEqual(rows[0]["text"], "多云")
        self.assertEqual(rows[1]["temp_max"], 10)

    def test_flat_schema(self):
        payload = {"data": [{"fx_date": "2026-12-27", "text_day": "晴", "temp_min": 1, "temp_max": 8}]}
        rows = normalize_weather_rows(payload)
        self.assertEqual(rows[0]["text"], "晴")
        self.assertEqual(rows[0]["date"], "2026-12-27")

    def test_empty_or_broken_data(self):
        self.assertEqual(normalize_weather_rows({"data": []}), [])
        self.assertEqual(normalize_weather_rows({"data": [None, 1, "x"]}), [])

    def test_success_note_works_with_nested_payload(self):
        payload = {
            "status": "success",
            "city": "成都",
            "start_date": "2026-12-27",
            "end_date": "2026-12-28",
            "data": [{"city": "成都", "dates": [
                {"date": "2026-12-27", "weather": "多云", "temp_min": 5, "temp_max": 12},
                {"date": "2026-12-28", "weather": "小雨", "temp_min": 3, "temp_max": 9},
            ]}],
        }
        result = ChatService._ensure_weather_note("第1天：宽窄巷子", payload)
        self.assertIn("12月27日 多云 5~12℃", result)
        self.assertIn("12月28日 小雨 3~9℃", result)


class WantsWeatherTests(unittest.TestCase):
    """只有提日期或明确天气诉求时才值得等一次天气专家。"""

    def test_pure_attraction_query_skips_weather(self):
        self.assertFalse(_wants_weather("推荐成都必去的3个景点"))

    def test_date_makes_weather_worthwhile(self):
        self.assertTrue(_wants_weather("成都2026-12-27三日游推荐"))

    def test_explicit_weather_words(self):
        self.assertTrue(_wants_weather("成都三日游，顺便看看天气"))
        self.assertTrue(_wants_weather("去成都需要带伞吗，会不会下雨"))

    def test_empty_query(self):
        self.assertFalse(_wants_weather(""))


class SkippedWeatherNoteTests(unittest.TestCase):
    def test_skipped_status_adds_no_note(self):
        answer = "1. 宽窄巷子：老成都慢生活"
        result = ChatService._ensure_weather_note(answer, {"status": "skipped", "city": "成都"})
        self.assertEqual(result, answer)
        self.assertNotIn("天气提示", result)

    def test_placeholder_weather_line_is_removed(self):
        answer = (
            "1. 宽窄巷子：老成都慢生活\n"
            "2. 武侯祠：三国文化\n"
            "天气提示：<未提供> <未提供>—<未提供> 用户本轮没有询问天气"
        )
        result = ChatService._ensure_weather_note(answer, {"status": "skipped", "city": "成都"})
        self.assertNotIn("天气提示", result)
        self.assertNotIn("未提供", result)
        self.assertIn("武侯祠", result)
        self.assertTrue(result.endswith("三国文化"))

    def test_placeholder_inside_content_is_removed(self):
        answer = "1. 宽窄巷子：<未提供>"
        result = ChatService._ensure_weather_note(answer, {"status": "skipped"})
        self.assertNotIn("未提供", result)

    def test_skipped_prompt_payload_is_plain_instruction(self):
        payload = ChatService._weather_info_for_prompt({"status": "skipped", "city": "成都"})
        self.assertNotIn("{", payload)
        self.assertNotIn("<未提供>", payload)
        self.assertIn("没有询问天气", payload)

    def test_other_status_still_passes_json(self):
        payload = ChatService._weather_info_for_prompt({"status": "no_data", "city": "成都"})
        self.assertIn('"city": "成都"', payload)

    def test_no_date_no_data_note_has_no_dangling_space(self):
        payload = {"status": "no_data", "city": "成都", "start_date": "", "end_date": ""}
        result = ChatService._ensure_weather_note("1. 宽窄巷子", payload)
        self.assertIn("天气提示：成都的天气数据暂未收录", result)


if __name__ == "__main__":
    unittest.main()
