"""
Регрессии security review (декабрь 2026, docs/SECURITY_REVIEW_2026-12.md): SSRF через адрес и путь страницы
принтера, proxy_page, XSS через data-атрибуты, mass assignment и имя XML-файла в poll_printer,
формулы в Excel, IP в журнале аудита, OpenAPI-схема.
"""

import json
import os
import shutil
import tempfile
from io import BytesIO
from unittest import mock

from openpyxl import Workbook, load_workbook

from django.contrib.auth.models import Permission, User
from django.test import RequestFactory, SimpleTestCase, TestCase, modify_settings, override_settings

from inventory.models import Printer, WebParsingRule
from inventory.web_parser import join_printer_url, printer_base_url, validate_printer_url
from printer_inventory.excel_safety import neutralize_formulas

NO_OIDC_REFRESH = {
    "remove": [
        "mozilla_django_oidc.middleware.SessionRefresh",
        "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
    ]
}


def grant(user, *codenames):
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))


class ValidatePrinterUrlTests(SimpleTestCase):
    def test_printer_addresses_allowed(self):
        for url in ("http://10.0.0.5/", "https://192.168.1.10:8443/x?a=1", "http://172.16.3.4/"):
            self.assertEqual(validate_printer_url(url), (True, ""), url)

    def test_loopback_metadata_and_tricky_forms_blocked(self):
        for url in (
            "http://127.0.0.1/",
            "http://127.1/",
            "http://2130706433/",
            "http://0.0.0.0:8000/",
            "http://[::]:8000/",
            "http://[::1]/",
            "http://169.254.169.254/",
            "http://[::ffff:169.254.169.254]/",
            "http://[::ffff:127.0.0.1]/",
            "http://100.100.100.200/",
            "http://[fd00:ec2::254]/",
            "http://224.0.0.1/",
            "http://10.0.0.5@127.1/",
            "http://10.0.0.5\\@127.1/",
            "file:///etc/passwd",
            "",
        ):
            self.assertFalse(validate_printer_url(url)[0], url)

    def test_hostname_checked_by_resolved_address(self):
        with mock.patch("inventory.web_parser.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 0))]):
            self.assertFalse(validate_printer_url("http://rebind.example/")[0])
        with mock.patch("inventory.web_parser.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.1.2.3", 0))]):
            self.assertTrue(validate_printer_url("http://printer.example/")[0])
        with mock.patch("inventory.web_parser.socket.getaddrinfo", side_effect=OSError("no such host")):
            self.assertFalse(validate_printer_url("http://nope.example/")[0])

    def test_join_printer_url_keeps_host(self):
        base = "http://10.0.0.5"
        self.assertEqual(join_printer_url(base, "/a/b?x=1#y"), "http://10.0.0.5/a/b?x=1#y")
        self.assertEqual(join_printer_url(base, ""), "http://10.0.0.5/")
        for path in ("@0x7f000001:8000/admin/", "//evil.example/", "/\\evil", "/a b", "/x@y", "x", 5):
            with self.assertRaises(ValueError, msg=repr(path)):
                join_printer_url(base, path)

    def test_printer_base_url_protocol(self):
        printer = Printer(ip_address="10.0.0.5")
        self.assertEqual(printer_base_url(printer, "https"), "https://10.0.0.5")
        for protocol in ("http://127.1:8080/#", "javascript", "file"):
            with self.assertRaises(ValueError):
                printer_base_url(printer, protocol)


class RebootScenarioUrlTests(TestCase):
    """Сценарии перезагрузки и запись кликами не уводят браузер с аппарата."""

    def setUp(self):
        self.printer = Printer.objects.create(ip_address="10.9.9.9", serial_number="SN-SEC-1", snmp_community="public")

    def test_run_scenario_rejects_userinfo_path_before_browser(self):
        from inventory.services_reboot import run_scenario

        factory = mock.Mock()
        for data in (
            {"protocol": "http", "start_path": "@0x7f000001:8000/admin/", "actions": [{"type": "wait"}]},
            {"protocol": "http://127.1:8080/#", "start_path": "/", "actions": [{"type": "wait"}]},
        ):
            res = run_scenario(self.printer, data, mode="preview", driver_factory=factory)
            self.assertTrue(res["error"], data)
        factory.assert_not_called()

    def test_open_step_cannot_leave_printer(self):
        from inventory.services_reboot import _do_step, validate_scenario

        driver = mock.Mock()
        with self.assertRaises(ValueError):
            _do_step(driver, {"type": "open", "path": "@127.1/"}, "http://10.9.9.9", self.printer, "", "", {})
        driver.get.assert_not_called()
        errors = validate_scenario([], [{"type": "open", "path": "@127.1/"}])
        self.assertTrue(any("путь страницы" in e for e in errors), errors)

    def test_live_start_and_navigate_reject_foreign_path(self):
        from inventory import services_reboot_live as live

        factory = mock.Mock()
        with self.assertRaises(ValueError):
            live.start(1, self.printer, {"protocol": "http", "start_path": "@127.1/"}, "", "", "reboot", factory)
        factory.assert_not_called()

        sess = live.LiveSession(1, self.printer, mock.Mock(), "http://10.9.9.9", "", "", "reboot")
        with self.assertRaises(ValueError):
            live.navigate(sess, "restart", "@127.1:8000/")
        sess.driver.get.assert_not_called()

    def test_parser_open_action_stays_on_printer(self):
        from inventory.web_parser import execute_action

        driver = mock.Mock()
        with self.assertRaises(ValueError):
            execute_action(driver, {"type": "open", "path": "@127.1/"}, {"base_url": "http://10.9.9.9"})
        driver.get.assert_not_called()


@modify_settings(MIDDLEWARE=NO_OIDC_REFRESH)
class WebParserEndpointsTests(TestCase):
    def setUp(self):
        self.printer = Printer.objects.create(ip_address="10.9.9.10", serial_number="SN-SEC-2", snmp_community="public")
        self.user = User.objects.create_user("sec", password="x")
        grant(self.user, "access_inventory_app", "view_web_parsing", "manage_web_parsing", "view_printer")
        self.client.force_login(self.user)

    def save_rule(self, **data):
        payload = {"printer_id": self.printer.id, "field_name": "serial_number", "url_path": "/", **data}
        return self.client.post(
            "/inventory/api/web-parser/save-rule/", json.dumps(payload), content_type="application/json"
        )

    def test_save_rule_validates_field_path_and_open_steps(self):
        self.assertEqual(self.save_rule().status_code, 200)
        self.assertEqual(self.save_rule(field_name="organization_id").status_code, 400)
        self.assertEqual(self.save_rule(url_path="@0x7f000001:8000/").status_code, 400)
        bad_open = [{"type": "open", "path": "@127.1/"}]
        self.assertEqual(self.save_rule(actions=bad_open).status_code, 400)
        self.assertEqual(self.save_rule(actions=json.dumps(bad_open)).status_code, 400)
        self.assertEqual(self.save_rule(actions=[{"type": "open", "path": "/status.html"}]).status_code, 200)

    def test_fetch_page_only_known_printers(self):
        for url in ("http://10.9.9.99/", "http://127.1/"):
            resp = self.client.post(
                "/inventory/api/web-parser/fetch-page/", json.dumps({"url": url}), content_type="application/json"
            )
            self.assertEqual(resp.status_code, 400, url)

    def proxy(self, url):
        return self.client.get("/inventory/api/web-parser/proxy-page/", {"url": url})

    def test_proxy_rejects_unknown_host(self):
        for url in ("http://10.9.9.99/", "http://2130706433/", "https://example.com/"):
            self.assertEqual(self.proxy(url).status_code, 400, url)

    def test_proxy_error_does_not_reflect_url(self):
        payload = "http://10.9.9.10:<svg onload=alert(1)>/"
        with mock.patch("requests.Session.get", side_effect=ValueError(f"Invalid URL {payload}")):
            resp = self.proxy("http://10.9.9.10/<svg onload=alert(1)>")
        self.assertNotIn(b"<svg", resp.content)
        self.assertTrue(resp["Content-Type"].startswith("text/plain"))

    def test_proxy_sandboxes_printer_html_and_blocks_foreign_redirect(self):
        page = mock.Mock(is_redirect=False, content=b"<html><head></head><body>ok</body></html>")
        page.headers = {"Content-Type": "text/html"}
        with mock.patch("requests.Session.get", return_value=page):
            resp = self.proxy("http://10.9.9.10/index.html")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("sandbox", resp["Content-Security-Policy"])
            self.assertNotIn("allow-same-origin", resp["Content-Security-Policy"])
            self.assertEqual(resp["X-Frame-Options"], "SAMEORIGIN")
            # второй запрос — из кеша (раньше cache.set(bytes) падал на JSON-сериализаторе)
            self.assertEqual(self.proxy("http://10.9.9.10/index.html").status_code, 200)

        redirect = mock.Mock(is_redirect=True, content=b"")
        redirect.headers = {"Location": "http://127.0.0.1:6379/"}
        with mock.patch("requests.Session.get", return_value=redirect) as get:
            resp = self.proxy("http://10.9.9.10/redir")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(get.call_count, 1)

    def test_printer_list_filters_are_not_injected_into_attribute(self):
        resp = self.client.get("/inventory/", {"q_ip": "x' onfocus='alert(1)' autofocus x='"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(b"x' onfocus='alert(1)'", resp.content)
        self.assertIn(b"&#x27; onfocus=&#x27;alert(1)&#x27;", resp.content)


@modify_settings(MIDDLEWARE=NO_OIDC_REFRESH)
class PollPrinterTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        self.printer = Printer.objects.create(ip_address="10.9.9.11", serial_number="SN-SEC-3", snmp_community="public")
        WebParsingRule.objects.create(printer=self.printer, field_name="serial_number", url_path="/")
        user = User.objects.create_user("poller", password="x")
        grant(user, "access_inventory_app", "change_printer")
        self.client.force_login(user)

    def test_only_rule_fields_written_and_xml_name_sanitized(self):
        results = {"serial_number": "../../evil", "ip_address": "127.0.0.1", "is_active": False}
        with (
            override_settings(MEDIA_ROOT=self.media),
            mock.patch("inventory.views.printer_views.execute_web_parsing", return_value=(True, results, "")),
        ):
            resp = self.client.post(f"/inventory/{self.printer.id}/poll/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.printer.refresh_from_db()
        self.assertEqual(self.printer.ip_address, "10.9.9.11")
        self.assertTrue(self.printer.is_active)
        self.assertEqual(self.printer.serial_number, "../../evil")
        exported = os.listdir(os.path.join(self.media, "xml_exports"))
        self.assertEqual(exported, ["______evil.xml"])


class ExcelFormulaTests(SimpleTestCase):
    def test_strings_starting_with_equals_saved_as_text(self):
        wb = Workbook()
        wb.active.append(['=HYPERLINK("http://evil","x")', "Kyocera", 5])
        buf = BytesIO()
        neutralize_formulas(wb).save(buf)
        cell = load_workbook(BytesIO(buf.getvalue())).active["A1"]
        self.assertEqual(cell.data_type, "s")
        self.assertEqual(cell.value, '=HYPERLINK("http://evil","x")')


class AuditIpTests(SimpleTestCase):
    def test_forwarded_for_trusted_only_from_proxy(self):
        from access.services.change_log_service import ChangeLogService

        rf = RequestFactory()
        spoofed = rf.get("/", HTTP_X_FORWARDED_FOR="1.2.3.4", REMOTE_ADDR="10.20.30.40")
        self.assertEqual(ChangeLogService.get_ip_from_request(spoofed), "10.20.30.40")
        with override_settings(TRUSTED_PROXY_IPS=["127.0.0.1"]):
            proxied = rf.get("/", HTTP_X_FORWARDED_FOR="1.2.3.4, 10.20.30.40", REMOTE_ADDR="127.0.0.1")
            self.assertEqual(ChangeLogService.get_ip_from_request(proxied), "10.20.30.40")


@modify_settings(MIDDLEWARE=NO_OIDC_REFRESH)
class ApiSchemaTests(TestCase):
    def test_schema_requires_login(self):
        resp = self.client.get("/api/schema/")
        self.assertIn(resp.status_code, (302, 403))
