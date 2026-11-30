"""Зависший SNMP: поиск, планирование, сценарий перезагрузки, проверка результата, страницы."""

import json
import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import Permission, User
from django.test import TestCase, modify_settings, override_settings
from django.urls import reverse
from django.utils import timezone

from contracts.models import DeviceModel, Manufacturer
from inventory.models import (
    HungPrinter,
    InventoryTask,
    Printer,
    PrinterRebootLog,
    PrinterWebCredential,
    RebootScenario,
)
from inventory import services_reboot as svc

NO_OIDC = modify_settings(
    MIDDLEWARE={
        "remove": [
            "mozilla_django_oidc.middleware.SessionRefresh",
            "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
        ]
    }
)

GOOD_STEPS = [
    {"type": "send_keys", "selector": "//input[@name='user']", "value": "{username}"},
    {"type": "send_keys", "selector": "//input[@name='pass']", "value": "{password}"},
    {"type": "click", "selector": "//button[@id='login']"},
    {"type": "check_serial", "xpath": "//td[@id='sn']"},
    {"type": "click", "selector": "//button[@id='restart']", "reboot": True},
]

IDENTIFY_STEPS = GOOD_STEPS[:4] + [{"type": "check_mac", "xpath": "//td[@id='mac']"}]

_ip = [10]


def make_printer(serial="KYO12345", model=None, **kw):
    _ip[0] += 1
    return Printer.objects.create(
        ip_address=f"10.0.0.{_ip[0]}", serial_number=serial, snmp_community="public", device_model=model, **kw
    )


def add_task(printer, status, hours_ago, error=""):
    task = InventoryTask.objects.create(printer=printer, status=status, error_message=error)
    InventoryTask.objects.filter(pk=task.pk).update(task_timestamp=timezone.now() - timedelta(hours=hours_ago))
    return task


def hung_history(printer, web_ok=True, http_code="auto"):
    """Успех 3 дня назад, за сутки — только SNMP-ошибки."""
    add_task(printer, "SUCCESS", 72)
    add_task(printer, "FAILED", 5, "XML missing for x after GLPI")
    add_task(printer, "FAILED", 1, "GLPI failed: Command timed out after 300 seconds")
    if http_code == "auto":
        http_code = 200 if web_ok else None
    Printer.objects.filter(pk=printer.pk).update(
        http_ok=web_ok, http_code=http_code, http_checked_at=timezone.now() - timedelta(hours=1)
    )


class BaseCase(TestCase):
    def setUp(self):
        mfr = Manufacturer.objects.create(name="Kyocera")
        self.model = DeviceModel.objects.create(manufacturer=mfr, name="ECOSYS M2040dn")

    def scenario(self, **kw):
        kw.setdefault("actions", GOOD_STEPS)
        return RebootScenario.objects.create(device_model=self.model, **kw)


class DetectTests(BaseCase):
    def test_hung_offline_and_not_candidates(self):
        hung = make_printer(model=self.model)
        hung_history(hung, web_ok=True)
        offline = make_printer(serial="OFF1")
        hung_history(offline, web_ok=False)
        snmp_answered = make_printer(serial="MAC1")  # FAILED не из-за SNMP
        add_task(snmp_answered, "SUCCESS", 72)
        add_task(snmp_answered, "FAILED", 2, "MAC-адрес AA уже используется другим принтером")
        fine = make_printer(serial="OK1")
        add_task(fine, "FAILED", 5, "XML missing")
        add_task(fine, "SUCCESS", 2)
        never = make_printer(serial="NEW1")  # ни разу не опрашивался успешно
        add_task(never, "FAILED", 2, "XML missing")

        stats = svc.detect_hung()

        states = dict(HungPrinter.objects.values_list("printer_id", "state"))
        self.assertEqual(states, {hung.id: HungPrinter.HUNG, offline.id: HungPrinter.OFFLINE})
        self.assertEqual((stats["hung"], stats["offline"]), (1, 1))
        hp = HungPrinter.objects.get(printer=hung)
        self.assertTrue(hp.last_error.startswith("GLPI failed"))
        self.assertIsNotNone(hp.last_success_at)

    def test_web_error_page_is_manual_only(self):
        p = make_printer(model=self.model)
        hung_history(p, web_ok=False, http_code=200)
        Printer.objects.filter(pk=p.pk).update(http_note="404 Page Not Found")
        stats = svc.detect_hung()
        hp = HungPrinter.objects.get(printer=p)
        self.assertEqual((hp.state, hp.http_note), (HungPrinter.WEB_ERROR, "404 Page Not Found"))
        self.assertEqual(stats["web_error"], 1)
        ok, _ = svc.schedule(hp, None)
        self.assertFalse(ok)

    def test_stale_web_check_counts_as_offline(self):
        p = make_printer()
        hung_history(p, web_ok=True)
        Printer.objects.filter(pk=p.pk).update(http_checked_at=timezone.now() - timedelta(days=3))
        svc.detect_hung()
        self.assertEqual(HungPrinter.objects.get(printer=p).state, HungPrinter.OFFLINE)

    def test_recovered_after_success(self):
        p = make_printer()
        hung_history(p)
        svc.detect_hung()
        add_task(p, "SUCCESS", 0)
        stats = svc.detect_hung()
        hp = HungPrinter.objects.get(printer=p)
        self.assertEqual(hp.state, HungPrinter.RECOVERED)
        self.assertEqual(stats["recovered"], 1)

    def test_scheduled_is_kept_and_cancelled_when_recovered(self):
        p = make_printer()
        hung_history(p)
        svc.detect_hung()
        HungPrinter.objects.filter(printer=p).update(state=HungPrinter.SCHEDULED)
        svc.detect_hung()
        self.assertEqual(HungPrinter.objects.get(printer=p).state, HungPrinter.SCHEDULED)
        add_task(p, "SUCCESS", 0)
        svc.detect_hung()
        hp = HungPrinter.objects.get(printer=p)
        self.assertEqual(hp.state, HungPrinter.RECOVERED)
        self.assertIn("отменена", hp.message)

    def test_mass_failure_changes_nothing(self):
        for i in range(25):
            hung_history(make_printer(serial=f"M{i:04d}"))
        for i in range(5):
            add_task(make_printer(serial=f"G{i:04d}"), "SUCCESS", 1)
        stats = svc.detect_hung()
        self.assertTrue(stats["mass_failure"])
        self.assertFalse(HungPrinter.objects.exists())


def fake_response(code, body):
    resp = MagicMock(status_code=code, encoding="utf-8")
    resp.raw.read.return_value = body.encode()
    return resp


class HttpCheckTests(TestCase):
    def probe(self, **kw):
        from inventory.utils import probe_web

        with patch("inventory.utils.requests.Session.get", **kw):
            return probe_web("10.1.1.1")

    def test_probe_web_classifies_pages(self):
        page = "<html><title>Command Center RX</title><body>" + "menu " * 600 + "Not Found items: 0</body></html>"
        self.assertEqual(self.probe(return_value=fake_response(200, page))["ok"], True)

        kyo = self.probe(return_value=fake_response(200, "<html><title>404 Page Not Found</title></html>"))
        self.assertEqual((kyo["ok"], kyo["code"], kyo["note"]), (False, 200, "404 Page Not Found"))

        self.assertEqual(self.probe(return_value=fake_response(404, "<h1>Nope</h1>"))["code"], 404)
        self.assertFalse(self.probe(return_value=fake_response(500, ""))["ok"])

        down = self.probe(side_effect=OSError("timed out"))
        self.assertEqual((down["ok"], down["code"]), (False, None))

    def test_poll_http_check_is_saved_without_touching_last_updated(self):
        from inventory.services import _http_check

        p = make_printer()
        before = Printer.objects.get(pk=p.pk).last_updated
        with patch(
            "inventory.services.probe_web", return_value={"ok": False, "code": 200, "note": "404 Page Not Found"}
        ):
            _http_check(p)
        p.refresh_from_db()
        self.assertEqual((p.http_ok, p.http_code, p.http_note), (False, 200, "404 Page Not Found"))
        self.assertIsNotNone(p.http_checked_at)
        self.assertEqual(p.last_updated, before)


class ScenarioRulesTests(BaseCase):
    def test_validate_single_chain(self):
        v = svc.validate_scenario
        self.assertEqual(v([], GOOD_STEPS), [])
        self.assertIn("нет шагов перезагрузки", v([], []))
        no_check = [s for s in GOOD_STEPS if s["type"] != "check_serial"]
        self.assertTrue(any("Опознание" in e for e in v([], no_check)))
        check_after = [GOOD_STEPS[4], GOOD_STEPS[3]]
        self.assertTrue(any("Опознание" in e for e in v([], check_after)))
        self.assertTrue(any("перезагрузка" in e for e in v([], GOOD_STEPS[:4])))

    def test_validate_two_passes(self):
        v = svc.validate_scenario
        login = GOOD_STEPS[:3]
        self.assertEqual(v(IDENTIFY_STEPS, login + [GOOD_STEPS[4]]), [])
        self.assertTrue(any("«Сверить серийник»" in e for e in v(login, login + [GOOD_STEPS[4]])))
        self.assertTrue(any("опознании не должно" in e for e in v(IDENTIFY_STEPS + [GOOD_STEPS[4]], GOOD_STEPS)))
        self.assertTrue(any("клавиша" in e for e in v(IDENTIFY_STEPS, [{"type": "key", "key": "F5"}, GOOD_STEPS[4]])))

    def test_macs_in(self):
        self.assertEqual(
            svc.macs_in("MAC: 00-17-C8-AB-CD-EF / 0017c8abcdf0"), ["00:17:C8:AB:CD:EF", "00:17:C8:AB:CD:F0"]
        )

    def test_credentials_are_encrypted_and_printer_wins(self):
        p = make_printer(model=self.model)
        scenario = self.scenario(default_username="Admin")
        scenario.set_default_password("Admin")
        scenario.save()
        self.assertEqual(svc.resolve_credentials(p, scenario), ("Admin", "Admin", "scenario"))
        cred = PrinterWebCredential(printer=p, username="root")
        cred.set_password("s3cret")
        cred.save()
        self.assertNotIn("s3cret", cred.password_enc)
        p = Printer.objects.get(pk=p.pk)
        self.assertEqual(svc.resolve_credentials(p, scenario), ("root", "s3cret", "printer"))

    def test_schedule_blockers(self):
        user = User.objects.create(username="u")
        p = make_printer(model=self.model)
        hp = HungPrinter.objects.create(printer=p, state=HungPrinter.HUNG)
        ok, msg = svc.schedule(hp, user)
        self.assertFalse(ok)
        self.assertIn("нет сценария", msg)

        self.scenario()
        p = Printer.objects.select_related("device_model").get(pk=p.pk)
        hp.printer = p
        ok, msg = svc.schedule(hp, user)
        self.assertFalse(ok)
        self.assertIn("логин/пароль", msg)

        PrinterWebCredential.objects.create(printer=p, username="Admin")
        hp = HungPrinter.objects.select_related("printer__device_model").get(pk=hp.pk)
        ok, _ = svc.schedule(hp, user)
        self.assertTrue(ok)
        self.assertEqual(hp.state, HungPrinter.SCHEDULED)

        hp.state = HungPrinter.HUNG
        hp.last_reboot_at = timezone.now() - timedelta(hours=10)
        ok, msg = svc.schedule(hp, user)
        self.assertFalse(ok)
        self.assertIn("следующая не раньше", msg)
        # вручную интервал не мешает
        self.assertEqual(svc.reboot_blockers(hp.printer, hp, manual=True), [])

    @override_settings(REBOOT_WINDOW_START=1, REBOOT_WINDOW_END=5, REBOOT_MAX_PER_NIGHT=2)
    def test_take_due_reboots_window_and_limit(self):
        for i in range(3):
            HungPrinter.objects.create(printer=make_printer(serial=f"S{i:04d}"), state=HungPrinter.SCHEDULED)
        day = timezone.localtime().replace(hour=14, minute=0)
        night = timezone.localtime().replace(hour=2, minute=0)
        self.assertEqual(svc.take_due_reboots(day), [])
        self.assertEqual(len(svc.take_due_reboots(night)), 2)
        self.assertEqual(HungPrinter.objects.filter(state=HungPrinter.QUEUED).count(), 2)


class FakeDriver:
    def __init__(self, page):
        self.page_source = page
        self.current_url = "http://x/"
        self.quit_called = False
        self.switch_to = MagicMock()
        from selenium.common.exceptions import NoAlertPresentException

        type(self.switch_to).alert = property(lambda s: (_ for _ in ()).throw(NoAlertPresentException()))

    def get(self, url):
        self.current_url = url

    def execute_script(self, script):
        if "readyState" in script:
            return "complete"
        return {"elements": [{"tag": "button", "text": "Restart", "xpath": "//button[@id='restart']"}], "frames": []}

    def get_screenshot_as_base64(self):
        return "PNG"

    def quit(self):
        self.quit_called = True


@patch("inventory.services_reboot.unreachable", return_value="")
@patch("inventory.services_reboot.time.sleep")
@patch("inventory.services_reboot._wait_ready")
class RunScenarioTests(BaseCase):
    def run_with(self, page, mode="reboot", identify=None, mac=None, chain="reboot"):
        p = make_printer(serial="KYO12345", mac_address=mac)
        clicks = []
        self.drivers = []

        def factory():
            self.drivers.append(FakeDriver(page))
            return self.drivers[-1]

        def fake_element(driver, selector, clickable=False, alt=()):
            el = MagicMock()
            el.click.side_effect = lambda: clicks.append({"type": "click", "selector": selector})
            el.send_keys.side_effect = lambda v: clicks.append({"type": "send_keys", "selector": selector, "value": v})
            return el

        with patch("inventory.services_reboot._element", side_effect=fake_element):
            res = svc.run_scenario(
                p,
                {
                    "protocol": "http",
                    "start_path": "/",
                    "identify_actions": identify or [],
                    "actions": GOOD_STEPS[:3] + [GOOD_STEPS[4]] if identify else GOOD_STEPS,
                },
                "Admin",
                "pw",
                mode=mode,
                driver_factory=factory,
                chain=chain,
            )
        return res, clicks

    def test_serial_match_sends_reboot_and_masks_password(self, *_):
        res, clicks = self.run_with("<html><td id='sn'>Serial: kyo-12345</td></html>")
        self.assertTrue(res["serial_ok"])
        self.assertTrue(res["reboot_sent"])
        self.assertEqual(clicks[-1]["selector"], "//button[@id='restart']")
        self.assertEqual(clicks[1]["value"], "pw")
        self.assertFalse(any("pw" in s["text"] for s in res["steps"]))

    def test_serial_mismatch_never_clicks_reboot(self, *_):
        res, clicks = self.run_with("<html><td id='sn'>OTHER999</td></html>")
        self.assertIs(res["serial_ok"], False)
        self.assertFalse(res["reboot_sent"])
        self.assertNotIn("//button[@id='restart']", [c.get("selector") for c in clicks])

    def test_no_serial_on_page_is_error_not_mismatch(self, *_):
        res, clicks = self.run_with("<html><title>404 Page Not Found</title><body></body></html>")
        self.assertIsNone(res["serial_ok"])
        self.assertFalse(res["reboot_sent"])
        self.assertIn("404 Page Not Found", res["error"])

    def test_preview_skips_reboot_step_and_returns_page(self, *_):
        res, clicks = self.run_with("<html><td id='sn'>KYO12345</td></html>", mode="preview")
        self.assertFalse(res["reboot_sent"])
        self.assertNotIn("//button[@id='restart']", [c.get("selector") for c in clicks])
        self.assertEqual(res["screenshot"], "PNG")
        self.assertEqual(res["elements"][0]["text"], "Restart")

    def test_two_passes_use_separate_sessions(self, *_):
        page = "<html><td id='sn'>KYO12345</td><td id='mac'>00:17:c8:ab:cd:ef</td></html>"
        res, clicks = self.run_with(page, identify=IDENTIFY_STEPS, mac="00:17:C8:AB:CD:EF")
        self.assertTrue(res["serial_ok"])
        self.assertTrue(res["mac_ok"])
        self.assertTrue(res["reboot_sent"])
        self.assertEqual(len(self.drivers), 2)
        self.assertTrue(all(d.quit_called for d in self.drivers))
        self.assertEqual([s["pass"] for s in res["steps"]][:1], ["опознание"])
        self.assertEqual(res["steps"][-1]["pass"], "перезагрузка")

    def test_mac_mismatch_stops_before_reboot_pass(self, *_):
        page = "<html><td id='sn'>KYO12345</td><td id='mac'>00:17:C8:00:00:01</td></html>"
        res, clicks = self.run_with(page, identify=IDENTIFY_STEPS, mac="00:17:C8:AB:CD:EF")
        self.assertIs(res["mac_ok"], False)
        self.assertFalse(res["reboot_sent"])
        self.assertEqual(len(self.drivers), 1)
        self.assertIn("MAC", res["error"])
        self.assertNotIn("//button[@id='restart']", [c.get("selector") for c in clicks])

    def test_mac_step_skipped_when_card_has_no_mac(self, *_):
        res, _ = self.run_with("<html><td id='sn'>KYO12345</td></html>", identify=IDENTIFY_STEPS)
        self.assertIsNone(res["mac_ok"])
        self.assertTrue(res["reboot_sent"])

    def test_identify_without_serial_never_starts_reboot_pass(self, *_):
        res, clicks = self.run_with("<html><title>404 Page Not Found</title></html>", identify=IDENTIFY_STEPS)
        self.assertFalse(res["reboot_sent"])
        self.assertEqual(len(self.drivers), 1)
        self.assertIn("404", res["error"])

    def test_preview_identify_chain(self, *_):
        page = "<html><td id='sn'>KYO12345</td><td id='mac'>00:17:C8:AB:CD:EF</td></html>"
        res, clicks = self.run_with(page, mode="preview", identify=IDENTIFY_STEPS, chain="identify")
        self.assertTrue(res["serial_ok"])
        self.assertFalse(res["reboot_sent"])
        self.assertEqual(len(self.drivers), 1)


class RebootFlowTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.scenario(boot_wait_minutes=7)
        self.printer = make_printer(model=self.model)
        PrinterWebCredential.objects.create(printer=self.printer, username="Admin")
        hung_history(self.printer)
        svc.detect_hung()

    def reboot(self, res, web=None):
        web = web or {"ok": True, "code": 200, "note": "Command Center RX"}
        with (
            patch("inventory.services_reboot.probe_web", return_value=web),
            patch("inventory.services_reboot.run_scenario", return_value=res) as run,
            patch("inventory.services_reboot.in_window", return_value=True),
        ):
            out = svc.reboot_printer(self.printer.id, trigger=PrinterRebootLog.NIGHT)
        self.scenario_called = run.called
        return out

    def test_web_error_at_reboot_time_skips_scenario(self):
        out = self.reboot({}, web={"ok": False, "code": 200, "note": "404 Page Not Found"})
        self.assertEqual(out["result"], PrinterRebootLog.SKIPPED)
        self.assertFalse(self.scenario_called)
        hp = HungPrinter.objects.get(printer=self.printer)
        self.assertEqual(hp.state, HungPrinter.WEB_ERROR)
        self.assertIn("только вручную", hp.message)

    def test_sent_then_recovered(self):
        out = self.reboot({"serial_ok": True, "reboot_sent": True, "error": "", "steps": [{"n": 1, "ok": True}]})
        self.assertEqual(out["result"], PrinterRebootLog.SENT)
        self.assertEqual(out["wait_minutes"], 7)
        hp = HungPrinter.objects.get(printer=self.printer)
        self.assertEqual(hp.state, HungPrinter.WAIT_POLL)
        self.assertIsNotNone(hp.last_reboot_at)

        add_task(self.printer, "SUCCESS", 0)
        svc.verify_after_reboot(self.printer.id, out["log_id"])
        hp.refresh_from_db()
        self.assertEqual(hp.state, HungPrinter.RECOVERED)
        self.assertTrue(PrinterRebootLog.objects.get(pk=out["log_id"]).recovered)

    @override_settings(REBOOT_MAX_FAILED=2)
    def test_not_helped_twice_stops(self):
        for expected in (HungPrinter.HUNG, HungPrinter.NOT_HELPED):
            HungPrinter.objects.filter(printer=self.printer).update(last_reboot_at=timezone.now() - timedelta(days=4))
            out = self.reboot({"serial_ok": True, "reboot_sent": True, "error": "", "steps": []})
            svc.verify_after_reboot(self.printer.id, out["log_id"])
            hp = HungPrinter.objects.get(printer=self.printer)
            self.assertEqual(hp.state, expected)
        self.assertFalse(PrinterRebootLog.objects.get(pk=out["log_id"]).recovered)

    def test_serial_mismatch_marks_failed(self):
        out = self.reboot({"serial_ok": False, "reboot_sent": False, "error": "Серийник другой", "steps": []})
        self.assertEqual(out["result"], PrinterRebootLog.SERIAL_MISMATCH)
        self.assertEqual(HungPrinter.objects.get(printer=self.printer).state, HungPrinter.FAILED)

    def test_night_outside_window_goes_back_to_schedule(self):
        HungPrinter.objects.filter(printer=self.printer).update(state=HungPrinter.QUEUED)
        with patch("inventory.services_reboot.in_window", return_value=False):
            out = svc.reboot_printer(self.printer.id, trigger=PrinterRebootLog.NIGHT)
        self.assertEqual(out["result"], PrinterRebootLog.SKIPPED)
        self.assertEqual(HungPrinter.objects.get(printer=self.printer).state, HungPrinter.SCHEDULED)
        self.assertFalse(PrinterRebootLog.objects.exists())


@NO_OIDC
class ViewTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("op", password="x")
        self.client.force_login(self.user)
        self.printer = make_printer(model=self.model)
        hung_history(self.printer)
        svc.detect_hung()

    def grant(self):
        perms = Permission.objects.filter(
            content_type__app_label="inventory", codename__in=["access_inventory_app", "manage_printer_reboot"]
        )
        self.user.user_permissions.add(*perms)

    def test_forbidden_without_perm(self):
        self.assertEqual(self.client.get(reverse("inventory:reboot_hung_list")).status_code, 403)

    def test_pages_and_actions(self):
        self.grant()
        self.scenario()
        for tab in ("active", "offline", "recovered", "history"):
            resp = self.client.get(reverse("inventory:reboot_hung_list") + f"?tab={tab}")
            self.assertEqual(resp.status_code, 200)
        resp = self.client.get(reverse("inventory:reboot_hung_list"))
        self.assertContains(resp, self.printer.ip_address)
        self.assertContains(resp, "задать")  # учётки нет

        url = reverse("inventory:reboot_printer_credential", args=[self.printer.id])
        # пароль длинный: двухбуквенный «pw» случайно встречался в base64 шифротекста и тест иногда падал
        resp = self.client.post(url, {"username": "Admin", "password": "Pa55word-Plain"})
        self.assertEqual(resp.json(), {"ok": True, "username": "Admin", "has_password": True})
        self.assertNotIn("Pa55word-Plain", PrinterWebCredential.objects.get(printer=self.printer).password_enc)

        hp = HungPrinter.objects.get(printer=self.printer)
        self.client.post(reverse("inventory:reboot_schedule", args=[hp.pk]))
        self.assertEqual(HungPrinter.objects.get(pk=hp.pk).state, HungPrinter.SCHEDULED)
        self.assertEqual(self.client.get(reverse("inventory:reboot_hung_status")).status_code, 200)

        resp = self.client.get(reverse("inventory:reboot_export") + "?tab=active")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp["Content-Disposition"].startswith("attachment"))
        self.assertEqual(self.client.get(reverse("inventory:reboot_export") + "?tab=history").status_code, 200)

    def test_scenario_pages(self):
        self.grant()
        self.assertEqual(self.client.get(reverse("inventory:reboot_scenario_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("inventory:reboot_scenario_add")).status_code, 200)
        import json

        resp = self.client.post(
            reverse("inventory:reboot_scenario_add"),
            {
                "device_model": self.model.pk,
                "protocol": "https",
                "start_path": "/",
                "default_username": "Admin",
                "default_password": "Admin",
                "boot_wait_minutes": 10,
                "is_active": "on",
                "actions_json": json.dumps(GOOD_STEPS),
            },
        )
        scenario = RebootScenario.objects.get(device_model=self.model)
        self.assertRedirects(resp, reverse("inventory:reboot_scenario_edit", args=[scenario.pk]))
        self.assertEqual(scenario.actions, GOOD_STEPS)
        self.assertEqual(scenario.get_default_password(), "Admin")
        self.assertEqual(
            self.client.get(reverse("inventory:reboot_scenario_edit", args=[scenario.pk])).status_code, 200
        )
        resp = self.client.get(reverse("inventory:reboot_scenario_printers") + f"?model={self.model.pk}")
        self.assertEqual(resp.json()["printers"][0]["id"], self.printer.id)


class RecorderImportTests(TestCase):
    RECORDING = {
        "title": "kyocera",
        "steps": [
            {"type": "setViewport", "width": 1280, "height": 900},
            {"type": "navigate", "url": "http://10.0.0.5/startwlm/Start_Wlm.htm"},
            {"type": "click", "target": "main", "selectors": [["aria/User Name"], ["#user"]], "frame": [1]},
            {"type": "change", "value": "Admin", "selectors": [["aria/User Name"], ["#user"]], "frame": [1]},
            {
                "type": "change",
                "value": "s3cret",
                "selectors": [['pierce/input[name="pass"]'], ['xpath///*[@name="pass"]']],
                "frame": [1],
            },
            {"type": "keyDown", "key": "Enter", "frame": [1]},
            {"type": "keyUp", "key": "Enter", "frame": [1]},
            {"type": "click", "selectors": [["text/Restart Device"], ["xpath//html/body/div[2]/button"]]},
        ],
    }

    def test_convert_reboot_chain(self):
        from inventory.services_reboot_recorder import convert

        out = convert(self.RECORDING)
        steps = out["steps"]
        self.assertEqual(out["start_path"], "/startwlm/Start_Wlm.htm")
        self.assertEqual([s["type"] for s in steps][:2], ["switch_frame", "switch_frame"])
        self.assertEqual(steps[1]["selector"], "index:1")
        inputs = [s for s in steps if s["type"] == "send_keys"]
        self.assertEqual([s["value"] for s in inputs], ["{username}", "{password}"])
        self.assertEqual(inputs[0]["selector"], '//*[@id="user"]')
        self.assertEqual(inputs[1]["selector"], '//*[@name="pass"]')
        self.assertNotIn("s3cret", json.dumps(steps))
        self.assertIn({"type": "key", "key": "Enter", "wait": 1}, steps)
        # клик по полю перед вводом выброшен, выход из фрейма перед кнопкой — есть
        self.assertEqual(sum(1 for s in steps if s["type"] == "click"), 1)
        self.assertEqual(steps[-2], {"type": "switch_frame", "selector": "default", "wait": 0.5})
        self.assertTrue(steps[-1]["reboot"])
        self.assertTrue(steps[-1]["selector"].startswith("//*[normalize-space(.)="))
        self.assertIn("/html/body/div[2]/button", steps[-1]["alt"])
        self.assertEqual(svc.validate_scenario([{"type": "check_serial", "xpath": "//x"}], steps), [])

    def test_not_a_recording(self):
        from inventory.services_reboot_recorder import convert

        with self.assertRaises(ValueError):
            convert({"foo": 1})


class LiveRecorderRulesTests(TestCase):
    def test_dangerous_buttons(self):
        from inventory.services_reboot_live import is_dangerous

        for text in ["Initialize (Factory Reset)", "Сброс настроек", "Reset", "Delete Job", "Восстановить заводские"]:
            self.assertTrue(is_dangerous(text), text)
        from inventory.services_reboot_live import danger_level

        self.assertEqual(danger_level("Инициализировать"), "hard")  # Kyocera: сброс настроек
        self.assertEqual(danger_level("Перезапустить устройство"), "")
        from inventory.services_reboot_live import SAFE_RESTART

        self.assertTrue(SAFE_RESTART.search("Перезапустить устройство"))  # в режиме «Клик» не нажмётся
        self.assertEqual(danger_level("Сброс"), "soft")  # вкладка Kyocera с перезапуском — с подтверждением
        self.assertEqual(danger_level("Initialize (Factory Reset)"), "hard")
        self.assertEqual(danger_level("Восстановить заводские настройки"), "hard")
        for text in ["Device Information", "Reset / Restart", "Restart Device", "Перезагрузка", "Login", ""]:
            self.assertFalse(is_dangerous(text), text)

    def test_unreachable_port_fails_fast(self):
        from inventory.services_reboot import run_scenario, unreachable

        p = Printer(ip_address="10.0.0.1", serial_number="X")
        with patch("socket.create_connection", side_effect=ConnectionRefusedError(61, "Connection refused")):
            self.assertIn("не отвечает по http (порт 80", unreachable(p, "http"))
            factory = MagicMock()
            res = run_scenario(p, {"actions": []}, mode="preview", driver_factory=factory)
        self.assertIn("не отвечает", res["error"])
        factory.assert_not_called()  # браузер даже не запускали


@skipUnless(os.name == "posix", "учёт процессов через ps — Linux/macOS")
class SeleniumGuardTests(TestCase):
    def setUp(self):
        from inventory import selenium_guard

        self.guard = selenium_guard
        self.tmp = tempfile.mkdtemp()
        patcher = patch.object(selenium_guard, "PIDS_FILE", os.path.join(self.tmp, "pids.json"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def spawn(self, *marker):
        # процесс, похожий на браузер Selenium: в командной строке --headless
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", *marker])
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    def driver_for(self, proc):
        drv = MagicMock()
        drv.service.process.pid = proc.pid
        return drv

    def test_orphan_of_dead_owner_is_killed(self):
        browser = self.spawn("--headless")
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        self.guard._save([{"owner": dead.pid, "driver": browser.pid, "pids": [browser.pid]}])
        self.assertEqual(self.guard.kill_orphans(), 1)
        browser.wait(timeout=5)
        self.assertEqual(self.guard._load(), [])

    def test_live_owner_and_foreign_process_are_kept(self):
        mine = self.spawn("--headless")
        self.guard.track(self.driver_for(mine))  # владелец — этот процесс, он жив
        foreign = self.spawn("--not-a-browser")  # pid из старой записи достался чужому процессу
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        records = self.guard._load() + [{"owner": dead.pid, "driver": foreign.pid, "pids": [foreign.pid]}]
        self.guard._save(records)
        self.assertEqual(self.guard.kill_orphans(), 0)
        self.assertIsNone(mine.poll())
        self.assertIsNone(foreign.poll())
        self.assertEqual(len(self.guard._load()), 1)

    def test_quit_driver_kills_leftovers_and_untracks(self):
        browser = self.spawn("--headless")
        drv = self.driver_for(browser)
        self.guard.track(drv)
        self.guard.quit_driver(drv)  # quit() у MagicMock ничего не закрывает — добивает guard
        browser.wait(timeout=5)
        self.assertEqual(self.guard._load(), [])
