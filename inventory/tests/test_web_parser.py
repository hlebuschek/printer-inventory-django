from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from inventory.web_parser import (
    apply_regex_processing,
    execute_action,
    extract_numeric_value,
    normalize_mac_address,
    safe_eval_formula,
)


class ApplyRegexProcessingTests(SimpleTestCase):
    def test_empty_pattern_returns_value_unchanged(self):
        self.assertEqual(apply_regex_processing("abc", "", ""), "abc")

    def test_replacement_then_uppercased(self):
        self.assertEqual(apply_regex_processing("abc123", r"\d+", "X"), "ABCX")

    def test_search_returns_first_group(self):
        self.assertEqual(apply_regex_processing("abc123def", r"(\d+)", ""), "123")

    def test_no_match_returns_uppercased_value(self):
        self.assertEqual(apply_regex_processing("abc", r"\d+", ""), "ABC")

    def test_invalid_pattern_returns_original(self):
        self.assertEqual(apply_regex_processing("abc", "(", ""), "abc")


class ExtractNumericValueTests(SimpleTestCase):
    def test_strips_spaces(self):
        self.assertEqual(extract_numeric_value("1 234 pages"), 1234)

    def test_strips_commas_and_decimal_tail(self):
        self.assertEqual(extract_numeric_value("12,345.67"), 12345)

    def test_no_digits_returns_zero(self):
        self.assertEqual(extract_numeric_value("no digits"), 0)

    def test_decimal_truncated(self):
        self.assertEqual(extract_numeric_value("1.999"), 1)


class NormalizeMacAddressTests(SimpleTestCase):
    def test_plain_hex(self):
        self.assertEqual(normalize_mac_address("aabbccddeeff"), "AA:BB:CC:DD:EE:FF")

    def test_already_formatted(self):
        self.assertEqual(normalize_mac_address("AA:BB:CC:DD:EE:FF"), "AA:BB:CC:DD:EE:FF")

    def test_invalid_returns_none(self):
        self.assertIsNone(normalize_mac_address("zz"))


class SafeEvalFormulaTests(SimpleTestCase):
    def test_addition(self):
        self.assertEqual(safe_eval_formula("a + b", {"a": 2, "b": 3}), 5)

    def test_integer_division_truncates(self):
        self.assertEqual(safe_eval_formula("total / 4", {"total": 10}), 2)

    def test_unresolved_variable_raises(self):
        with self.assertRaises(ValueError):
            safe_eval_formula("a + x", {"a": 1})

    def test_division_by_zero_raises(self):
        with self.assertRaises(ValueError):
            safe_eval_formula("a / b", {"a": 1, "b": 0})

    def test_prefix_variable_names_do_not_collide(self):
        # rule_1 не должен затирать часть rule_12
        self.assertEqual(safe_eval_formula("rule_1 + rule_12", {"rule_1": 100, "rule_12": 200}), 300)
        self.assertEqual(safe_eval_formula("rule_12 - rule_1", {"rule_12": 200, "rule_1": 100}), 100)


@patch("time.sleep")
class ExecuteActionRecordedStepsTests(SimpleTestCase):
    """Шаги, которые пишет «Запись кликами»: фреймы, клавиши, диалоги, учётка, запасные селекторы."""

    def driver(self):
        d = MagicMock()
        d.switch_to.alert  # диалог «открыт» у MagicMock — для клика это значит «не трогать страницу»
        return d

    def test_send_keys_substitutes_printer_credentials(self, _):
        d, el = self.driver(), MagicMock()
        with patch("inventory.web_parser._find", return_value=el):
            execute_action(d, {"type": "send_keys", "selector": "//input", "value": "{password}"}, {"password": "s3"})
        el.send_keys.assert_called_once_with("s3")

    def test_old_send_keys_value_kept_literally(self, _):
        d, el = self.driver(), MagicMock()
        with patch("inventory.web_parser._find", return_value=el):
            execute_action(d, {"type": "send_keys", "selector": "#u", "value": "admin"})
        el.send_keys.assert_called_once_with("admin")

    def test_frames_keys_alert_open(self, _):
        d = self.driver()
        execute_action(d, {"type": "switch_frame", "selector": "wlmframe"})
        d.switch_to.frame.assert_called_with("wlmframe")
        execute_action(d, {"type": "switch_frame", "selector": "index:1"})
        d.switch_to.frame.assert_called_with(1)
        execute_action(d, {"type": "switch_frame", "selector": "default"})
        d.switch_to.default_content.assert_called_once()
        execute_action(d, {"type": "key", "key": "Enter"})
        d.switch_to.active_element.send_keys.assert_called_once()
        execute_action(d, {"type": "open", "path": "/counters.htm"}, {"base_url": "http://10.0.0.5"})
        d.get.assert_called_with("http://10.0.0.5/counters.htm")

    def test_parse_is_not_an_action(self, _):
        d = self.driver()
        execute_action(d, {"type": "parse", "xpath": "//td"})
        d.get.assert_not_called()

    def test_click_falls_back_to_alt_selector(self, _):
        from selenium.common.exceptions import TimeoutException

        d, el = self.driver(), MagicMock()
        calls = []

        def until(cond):
            calls.append(cond)
            if len(calls) == 1:
                raise TimeoutException()
            return el

        with patch("inventory.web_parser.WebDriverWait") as wait:
            wait.return_value.until.side_effect = until
            execute_action(d, {"type": "click", "selector": "//a[@id='x']", "alt": ["/html/body/a"]})
        el.click.assert_called_once()
        self.assertEqual(len(calls), 2)
