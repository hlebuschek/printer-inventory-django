"""Запасной опрос счётчика по PJL (порт 9100), когда SNMP не ответил."""

import socket
import threading
from datetime import timedelta
from unittest.mock import MagicMock, patch

import os
import tempfile

from django.contrib.auth.models import Permission, User
from django.test import TestCase, modify_settings, override_settings
from django.urls import reverse
from django.utils import timezone

from contracts.models import DeviceModel, Manufacturer
from inventory import services_pjl
from inventory import services_reboot as reboot
from inventory.models import DataSource, HungPrinter, InventoryTask, PageCounter, Printer
from inventory.services import run_inventory_for_printer

# Фрагменты реальных ответов (дампы с ECOSYS M2040dn и HP LaserJet 3052)
KYO_CONFIG = (
    "IN TRAYS [3 TABLE]\n\tINTRAY1\tBYPASS\tA4\tPLAIN\t100\nLANGUAGES [6 ENUMERATED]\n\tPCL\n\tKPDL\n"
    'MEMORY=512\nSERIAL NUMBER="VCF8206637"\nFIRMWARE DATECODE=2017.10.03 2S0_2000.001.701\n'
    "DISK LOCK STATUS=ENABLED"
)
HP_CONFIG = "IN TRAYS [1 ENUMERATED]\n\tINTRAY1\nLANGUAGES [3 ENUMERATED]\n\tPCL\nMEMORY=67108864"
TASKALFA_STATUS = (
    'CODE=35078\nDISPLAY="РЕЖИМ ОЖИДАНИЯ..."\nCODE2=31302\nDISPLAY2="Требуется обслуживание. (Кассета 1)"\n'
    "ONLINE=TRUE"
)


class ParseTests(TestCase):
    def test_serial_from_config(self):
        self.assertEqual(services_pjl.parse_config_serial(KYO_CONFIG), "VCF8206637")
        self.assertEqual(services_pjl.parse_config_serial(HP_CONFIG), "")

    def test_pagecount(self):
        self.assertEqual(services_pjl.parse_pagecount("51813"), 51813)
        self.assertEqual(services_pjl.parse_pagecount("PAGECOUNT=190176"), 190176)
        self.assertIsNone(services_pjl.parse_pagecount('"?"'))

    def test_panel_messages(self):
        self.assertEqual(
            services_pjl.parse_status_messages(TASKALFA_STATUS),
            ["РЕЖИМ ОЖИДАНИЯ", "Требуется обслуживание. (Кассета 1)"],
        )


class PjlQueryTests(TestCase):
    """pjl_query против локального TCP-сервера: эхо команды, \\f в конце, UTF-8."""

    def test_reads_until_form_feed_and_strips_echo(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        got = []

        def serve():
            conn, _ = srv.accept()
            got.append(conn.recv(4096))
            conn.sendall('@PJL INFO STATUS\r\r\nCODE=10023\r\r\nDISPLAY="Обработка"\r\n\x0c'.encode())
            conn.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            text = services_pjl.pjl_query("127.0.0.1", "@PJL INFO STATUS", timeout=3, port=port)
        finally:
            t.join(3)
            srv.close()
        self.assertEqual(text, 'CODE=10023\nDISPLAY="Обработка"')
        self.assertTrue(got[0].startswith(b"\x1b%-12345X@PJL\r\n@PJL INFO STATUS"))


_ip = [100]


class FallbackBase(TestCase):
    def setUp(self):
        kyo = Manufacturer.objects.create(name="KYOCERA Corporation", pjl_mode="check")
        hp = Manufacturer.objects.create(name="Hewlett-Packard", pjl_mode="collect")
        self.kyo_model = DeviceModel.objects.create(manufacturer=kyo, name="Kyocera ECOSYS M5526cdn")
        self.hp_model = DeviceModel.objects.create(manufacturer=hp, name="HP LaserJet 3052")
        layer = MagicMock()

        async def _send(*a, **kw):
            return None

        layer.group_send = _send
        for target, value in [
            ("inventory.services.get_channel_layer", layer),
            ("inventory.services._validate_glpi_installation", (True, "")),
            ("inventory.services._http_check", True),
            ("inventory.services.run_glpi_command", (False, "Command timed out after 300 seconds")),
            ("inventory.services.sync_to_monthly_reports", None),
            ("inventory.services.reconcile_contract_device_link", None),
        ]:
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        # В большинстве тестов одной совпавшей сверки достаточно, чтобы PJL считался подтверждённым
        trust = override_settings(PJL_TRUST_SAMPLES=1)
        trust.enable()
        self.addCleanup(trust.disable)

    def printer(self, serial="VE58Z29469", model=None, **kw):
        _ip[0] += 1
        return Printer.objects.create(
            ip_address=f"10.1.0.{_ip[0]}", serial_number=serial, device_model=model or self.kyo_model, **kw
        )

    def history(self, printer, hours_ago=48, pjl_total="same", data_source=DataSource.SNMP_LOCAL, **counters):
        """Успешный опрос в прошлом; pjl_total по умолчанию = общему счётчику (сверка совпала), None — не снимали."""
        base = {"bw_a3": 0, "bw_a4": 0, "color_a3": 0, "color_a4": 0}
        base.update(counters)
        base.setdefault("total_pages", sum(base.values()))
        task = InventoryTask.objects.create(
            printer=printer,
            status="SUCCESS",
            data_source=data_source,
            pjl_total=base["total_pages"] if pjl_total == "same" else pjl_total,
        )
        InventoryTask.objects.filter(pk=task.pk).update(task_timestamp=timezone.now() - timedelta(hours=hours_ago))
        PageCounter.objects.create(task=task, toner_black="44", **base)
        return task

    def device(self, serial="VE58Z29469", pagecount=18744, panel=None):
        return patch(
            "inventory.services_pjl.read_device",
            return_value={"serial": serial, "pagecount": pagecount, "panel": panel or ["Режим ожидания"]},
        )


class FallbackTests(FallbackBase):
    def test_colour_a4_goes_to_color_a4_with_note(self):
        p = self.printer()
        self.history(p, color_a4=17173)
        with self.device() as rd:
            ok, msg = run_inventory_for_printer(p.id)
        self.assertTrue(ok, msg)
        rd.assert_called_once_with(p.ip_address)
        failed, pjl = list(InventoryTask.objects.filter(printer=p).order_by("pk"))[1:]
        self.assertEqual(failed.status, "FAILED")  # SNMP-ошибка остаётся в истории (для поиска зависших)
        self.assertTrue(failed.error_message.startswith("GLPI failed"))
        self.assertEqual((pjl.status, pjl.data_source, pjl.match_rule), ("SUCCESS", DataSource.PJL, "SN_ONLY"))
        self.assertIn("PJL (порт 9100)", pjl.note)
        self.assertIn("Панель: Режим ожидания", pjl.note)
        c = PageCounter.objects.get(task=pjl)
        self.assertEqual((c.bw_a4, c.color_a4, c.bw_a3, c.color_a3, c.total_pages), (0, 18744, 0, 0, 18744))
        self.assertEqual(c.toner_black, "")  # расходники по PJL не узнать
        p.refresh_from_db()
        self.assertIsNone(p.last_match_rule)

    def test_mono_a4_goes_to_bw_a4(self):
        p = self.printer(serial="VCF8206637")
        self.history(p, bw_a4=51378)
        with self.device(serial="VCF8206637", pagecount=51813):
            ok, _ = run_inventory_for_printer(p.id)
        self.assertTrue(ok)
        c = PageCounter.objects.filter(task__data_source=DataSource.PJL).get()
        self.assertEqual((c.bw_a4, c.color_a4, c.total_pages), (51813, 0, 51813))

    def test_a3_device_is_skipped(self):
        p = self.printer(serial="W2W7215055")
        self.history(p, color_a4=163088, color_a3=27086)
        with self.device(serial="W2W7215055", pagecount=190176) as rd:
            ok, msg = run_inventory_for_printer(p.id)
        self.assertFalse(ok)
        self.assertTrue(msg.startswith("GLPI failed"))
        rd.assert_not_called()
        self.assertFalse(InventoryTask.objects.filter(data_source=DataSource.PJL).exists())

    def test_without_history_is_skipped(self):
        p = self.printer()
        with self.device() as rd:
            ok, _ = run_inventory_for_printer(p.id)
        self.assertFalse(ok)
        rd.assert_not_called()

    def test_serial_mismatch_rejected(self):
        p = self.printer()
        self.history(p, color_a4=17173)
        with self.device(serial="OTHER123"):
            ok, _ = run_inventory_for_printer(p.id)
        self.assertFalse(ok)
        self.assertFalse(InventoryTask.objects.filter(data_source=DataSource.PJL).exists())

    def test_no_serial_rejected(self):
        p = self.printer(serial="CNB123", model=self.hp_model)
        self.history(p, bw_a4=212000)
        self.hp_model.pjl_mode = "check"
        self.hp_model.save()
        with self.device(serial=""):
            ok, _ = run_inventory_for_printer(p.id)
        self.assertFalse(ok)

    def test_model_override_off(self):
        self.kyo_model.pjl_mode = "off"
        self.kyo_model.save()
        p = self.printer()
        self.history(p, color_a4=17173)
        with self.device() as rd:
            ok, _ = run_inventory_for_printer(p.id)
        self.assertFalse(ok)
        rd.assert_not_called()

    def test_skip_reason_saved_on_failed_task(self):
        p = self.printer(serial="W2W7215055")
        self.history(p, color_a4=163088, color_a3=27086)
        run_inventory_for_printer(p.id)
        failed = InventoryTask.objects.filter(printer=p, status="FAILED").get()
        self.assertTrue(failed.note.startswith("PJL: A3-аппарат"))

    def test_collect_mode_does_not_fallback(self):
        p = self.printer(serial="CNB123", model=self.hp_model)
        self.history(p, bw_a4=212000)
        with self.device(serial="CNB123", pagecount=212477) as rd:
            ok, _ = run_inventory_for_printer(p.id)
        self.assertFalse(ok)
        rd.assert_not_called()

    @override_settings(PJL_ENABLED=False)
    def test_disabled(self):
        p = self.printer()
        self.history(p, color_a4=17173)
        with self.device() as rd:
            ok, _ = run_inventory_for_printer(p.id)
        self.assertFalse(ok)
        rd.assert_not_called()

    def test_counter_drop_is_historical_inconsistency(self):
        p = self.printer()
        self.history(p, color_a4=30000)
        with self.device(pagecount=18744):
            ok, _ = run_inventory_for_printer(p.id)
        self.assertFalse(ok)
        t = InventoryTask.objects.filter(printer=p).order_by("-pk").first()
        self.assertEqual((t.status, t.data_source), ("HISTORICAL_INCONSISTENCY", DataSource.PJL))

    def test_port_closed(self):
        p = self.printer()
        self.history(p, color_a4=17173)
        with patch("inventory.services_pjl.read_device", side_effect=ConnectionRefusedError("refused")):
            ok, _ = run_inventory_for_printer(p.id)
        self.assertFalse(ok)


class HungDetectionTests(FallbackBase):
    """Счётчик по PJL — не ответ SNMP: принтер остаётся зависшим и в очереди на перезагрузку."""

    def test_pjl_success_does_not_hide_hung_or_recover(self):
        p = self.printer()
        self.history(p, hours_ago=72, color_a4=17173)
        Printer.objects.filter(pk=p.pk).update(http_ok=True, http_code=200, http_checked_at=timezone.now())
        with self.device():
            self.assertTrue(run_inventory_for_printer(p.id)[0])
        reboot.detect_hung()
        hp = HungPrinter.objects.get(printer=p)
        self.assertEqual(hp.state, HungPrinter.HUNG)
        self.assertTrue(hp.last_error.startswith("GLPI failed"))

        with self.device(pagecount=18750):
            self.assertTrue(run_inventory_for_printer(p.id)[0])
        reboot.detect_hung()
        hp.refresh_from_db()
        self.assertEqual(hp.state, HungPrinter.HUNG)


def snmp_xml(serial, **counters):
    tags = "".join(f"<{k.upper()}>{v}</{k.upper()}>" for k, v in counters.items())
    return (
        "<?xml version='1.0' encoding='UTF-8'?><REQUEST><CONTENT><DEVICE>"
        f"<INFO><SERIAL>{serial}</SERIAL><TYPE>PRINTER</TYPE></INFO><PAGECOUNTERS>{tags}</PAGECOUNTERS>"
        "</DEVICE></CONTENT></REQUEST>"
    )


class CrosscheckTests(FallbackBase):
    """Успешный SNMP-опрос + сверка с PJL."""

    def poll(self, printer, xml):
        fd, path = tempfile.mkstemp(suffix=".xml")
        with os.fdopen(fd, "w") as f:
            f.write(xml)
        self.addCleanup(os.unlink, path)
        return run_inventory_for_printer(printer.id, xml_path=path)

    def test_match_saves_pjl_total(self):
        p = self.printer(serial="VCF8206637")
        with self.device(serial="VCF8206637", pagecount=51815):
            ok, msg = self.poll(p, snmp_xml("VCF8206637", total=51813))
        self.assertTrue(ok, msg)
        t = InventoryTask.objects.get(printer=p)
        self.assertEqual((t.status, t.data_source, t.pjl_total), ("SUCCESS", DataSource.SNMP_LOCAL, 51815))

    def test_mismatch_rejected_in_check_mode(self):
        p = self.printer(serial="VCF8206637")
        self.history(p, bw_a4=51700)  # PJL раньше совпадал — подтверждён
        with self.device(serial="VCF8206637", pagecount=51813):
            ok, _ = self.poll(p, snmp_xml("VCF8206637", total=58200))
        self.assertFalse(ok)
        t = InventoryTask.objects.filter(printer=p).latest("pk")
        self.assertEqual((t.status, t.pjl_total), ("HISTORICAL_INCONSISTENCY", 51813))
        self.assertIn("58200", t.error_message)
        self.assertIn("51813", t.error_message)
        self.assertFalse(PageCounter.objects.filter(task=t).exists())

    def test_a3_device_compares_sum(self):
        p = self.printer(serial="W2W7215055")
        with self.device(serial="W2W7215055", pagecount=190176):
            ok, msg = self.poll(p, snmp_xml("W2W7215055", total=190174, color_a4=163088, color_a3=27086))
        self.assertTrue(ok, msg)

    def test_other_formats_from_modified_agent_are_valid(self):
        """TASKalfa 3011i: A4+A3 = 406914, остальное — A5/Letter/«другие», TOTAL 407855 = PJL."""
        p = self.printer(serial="TA3011")
        xml = snmp_xml(
            "TA3011",
            copytotal=46085,
            printtotal=361770,
            print_a3=54926,
            print_a4=351988,
            print_a5=7,
            print_other2=737,
            scanned=182066,
            total=407855,
        )
        with self.device(serial="TA3011", pagecount=407857):
            ok, msg = self.poll(p, xml)
        self.assertTrue(ok, msg)
        c = PageCounter.objects.get(task__printer=p)
        self.assertEqual((c.bw_a4, c.bw_a3, c.total_pages), (351988, 54926, 407855))

    def test_formats_above_pjl_rejected(self):
        p = self.printer(serial="TA3011")
        self.history(p, bw_a4=351900, bw_a3=54900, total_pages=407800)
        xml = snmp_xml("TA3011", print_a3=54926, print_a4=351988 + 182066, total=407855)
        with self.device(serial="TA3011", pagecount=407855):
            ok, _ = self.poll(p, xml)
        self.assertFalse(ok)
        self.assertIn("A4+A3 по SNMP", InventoryTask.objects.filter(printer=p).latest("pk").error_message)

    def test_collect_mode_only_stores(self):
        p = self.printer(serial="CNB123", model=self.hp_model)
        with self.device(serial="", pagecount=200000):
            ok, msg = self.poll(p, snmp_xml("CNB123", total=212477))
        self.assertTrue(ok, msg)
        self.assertEqual(InventoryTask.objects.get(printer=p).pjl_total, 200000)

    def test_off_mode_not_queried(self):
        xerox = Manufacturer.objects.create(name="Pantum")
        p = self.printer(serial="PN1", model=DeviceModel.objects.create(manufacturer=xerox, name="P3010"))
        with self.device(serial="PN1") as rd:
            ok, _ = self.poll(p, snmp_xml("PN1", total=1000))
        self.assertTrue(ok)
        rd.assert_not_called()
        self.assertIsNone(InventoryTask.objects.get(printer=p).pjl_total)

    def test_port_closed_does_not_break_poll(self):
        p = self.printer(serial="VCF8206637")
        with patch("inventory.services_pjl.read_device", side_effect=TimeoutError("timed out")):
            ok, _ = self.poll(p, snmp_xml("VCF8206637", total=51813))
        self.assertTrue(ok)
        self.assertIsNone(InventoryTask.objects.get(printer=p).pjl_total)

    def test_no_pjl_serial_not_rejected(self):
        p = self.printer(serial="VCF8206637")
        with self.device(serial="", pagecount=40000):
            ok, _ = self.poll(p, snmp_xml("VCF8206637", total=51813))
        self.assertTrue(ok)


class TrustTests(FallbackBase):
    """PJL доверяется принтеру, только если совпадал с SNMP; иначе верим SNMP и не снимаем по PJL."""

    poll = CrosscheckTests.poll

    def test_untrusted_pjl_above_snmp_does_not_reject(self):
        """Реальный случай: PJL сильно больше веба, SNMP правильный."""
        p = self.printer(serial="VCF8206637")
        self.history(p, bw_a4=51000, pjl_total=71000)
        with self.device(serial="VCF8206637", pagecount=71813):
            ok, msg = self.poll(p, snmp_xml("VCF8206637", total=51813))
        self.assertTrue(ok, msg)
        t = InventoryTask.objects.filter(printer=p).latest("pk")
        self.assertEqual((t.status, t.pjl_total), ("SUCCESS", 71813))

    def test_no_samples_does_not_reject(self):
        p = self.printer(serial="VCF8206637")
        with self.device(serial="VCF8206637", pagecount=71813):
            ok, msg = self.poll(p, snmp_xml("VCF8206637", total=51813))
        self.assertTrue(ok, msg)

    def test_rejections_keep_trust(self):
        """Отклонённые сверкой опросы не успешны и доверие не снимают: защита держится."""
        p = self.printer(serial="VCF8206637")
        self.history(p, bw_a4=51700)
        for _ in range(2):
            with self.device(serial="VCF8206637", pagecount=51813):
                ok, _ = self.poll(p, snmp_xml("VCF8206637", total=58200))
            self.assertFalse(ok)
        self.assertEqual(InventoryTask.objects.filter(printer=p, status="HISTORICAL_INCONSISTENCY").count(), 2)

    def test_fallback_skipped_when_pjl_disagreed(self):
        p = self.printer()
        self.history(p, color_a4=17173, pjl_total=37173)
        with self.device(pagecount=38000) as rd:
            ok, _ = run_inventory_for_printer(p.id)
        self.assertFalse(ok)
        rd.assert_not_called()
        failed = InventoryTask.objects.filter(printer=p, status="FAILED").get()
        self.assertTrue(failed.note.startswith("PJL: счётчик по PJL не подтверждён сверкой с SNMP"), failed.note)
        self.assertIn("(+20000)", failed.note)
        self.assertFalse(InventoryTask.objects.filter(data_source=DataSource.PJL).exists())

    def test_fallback_needs_n_confirmations(self):
        p = self.printer()
        with self.settings(PJL_TRUST_SAMPLES=3):
            self.history(p, hours_ago=96, color_a4=17000)
            self.history(p, hours_ago=72, color_a4=17100)
            with self.device() as rd:
                self.assertFalse(run_inventory_for_printer(p.id)[0])
            rd.assert_not_called()
            note = InventoryTask.objects.filter(printer=p, status="FAILED").latest("pk").note
            self.assertIn("совпадений 2 из нужных 3", note)

            self.history(p, hours_ago=48, color_a4=17173)
            with self.device():
                ok, msg = run_inventory_for_printer(p.id)
            self.assertTrue(ok, msg)

    def test_trust_map_uses_latest_snmp_samples(self):
        p = self.printer()
        with self.settings(PJL_TRUST_SAMPLES=2):
            self.history(p, hours_ago=100, color_a4=1000, pjl_total=9000)  # старое расхождение
            self.history(p, hours_ago=90, color_a4=1100)
            self.history(p, hours_ago=80, color_a4=1150, pjl_total=None)  # PJL не снимали — не считается
            self.history(p, hours_ago=70, color_a4=1200)
            self.history(p, hours_ago=60, color_a4=5000, data_source=DataSource.PJL)  # сам PJL — не сверка
            trust = services_pjl.trust_of(p)
            self.assertTrue(trust["trusted"], trust)
            self.assertEqual(trust["confirmed"], 2)

            self.history(p, hours_ago=50, color_a4=1300, pjl_total=1500)
            trust = services_pjl.trust_of(p)
            self.assertFalse(trust["trusted"])
            self.assertEqual((trust["mismatch"]["pjl"], trust["mismatch"]["snmp"]), (1500, 1300))
            self.assertIn("(+200)", trust["text"])

    def test_pjl_row_in_history_does_not_block_snmp(self):
        """Завышенный счётчик, уже записанный по PJL, не отклоняет правильный SNMP как «падение»."""
        pantum = Manufacturer.objects.create(name="Pantum")
        p = self.printer(serial="PN1", model=DeviceModel.objects.create(manufacturer=pantum, name="P3010"))
        self.history(p, hours_ago=72, bw_a4=10000)
        self.history(p, hours_ago=48, bw_a4=20000, data_source=DataSource.PJL)
        ok, msg = self.poll(p, snmp_xml("PN1", total=10100))
        self.assertTrue(ok, msg)


@modify_settings(
    MIDDLEWARE={
        "remove": [
            "mozilla_django_oidc.middleware.SessionRefresh",
            "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
        ]
    }
)
class HungPageTests(FallbackBase):
    def test_hung_page_shows_pjl_counter_and_panel(self):
        p = self.printer()
        self.history(p, hours_ago=72, color_a4=17173)
        Printer.objects.filter(pk=p.pk).update(http_ok=True, http_code=200, http_checked_at=timezone.now())
        with self.device(panel=["Требуется обслуживание. (Кассета 1)"]):
            run_inventory_for_printer(p.id)
        reboot.detect_hung()
        user = User.objects.create_user("u", password="p")
        user.user_permissions.add(
            Permission.objects.get(codename="manage_printer_reboot"),
            Permission.objects.get(codename="access_inventory_app"),
        )
        self.client.force_login(user)
        resp = self.client.get(reverse("inventory:reboot_hung_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "По PJL (9100)")
        self.assertContains(resp, "<b>18744</b>")
        self.assertContains(resp, "Панель: Требуется обслуживание. (Кассета 1)")
        resp = self.client.get(reverse("inventory:reboot_export") + "?tab=active")
        self.assertEqual(resp.status_code, 200)

    def test_hung_page_shows_pjl_not_confirmed(self):
        p = self.printer()
        self.history(p, hours_ago=72, color_a4=17173, pjl_total=37173)
        Printer.objects.filter(pk=p.pk).update(http_ok=True, http_code=200, http_checked_at=timezone.now())
        with self.device():
            run_inventory_for_printer(p.id)
        reboot.detect_hung()
        user = User.objects.create_user("u2", password="p")
        user.user_permissions.add(
            Permission.objects.get(codename="manage_printer_reboot"),
            Permission.objects.get(codename="access_inventory_app"),
        )
        self.client.force_login(user)
        resp = self.client.get(reverse("inventory:reboot_hung_list"))
        self.assertContains(resp, "не подтверждён сверкой с SNMP")
        resp = self.client.get(reverse("inventory:reboot_export") + "?tab=active")
        self.assertEqual(resp.status_code, 200)
