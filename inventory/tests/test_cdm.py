"""Импорт XML модифицированного GLPI Agent 1.22; идентификаторы заменены."""

import tempfile
from unittest.mock import AsyncMock, patch

from django.test import TestCase

from inventory import services
from inventory.models import InventoryTask, PageCounter, Printer, WebParsingRule
from inventory.utils import extract_page_counters

XML = """<REQUEST><CONTENT><DEVICE>
<INFO><MODEL>HP Color LaserJet Pro MFP 4303</MODEL><SERIAL>TEST42</SERIAL><MAC>00:11:22:33:44:55</MAC></INFO>
<CARTRIDGES><TONERBLACK>80</TONERBLACK><TONERCYAN>100</TONERCYAN><TONERMAGENTA>80</TONERMAGENTA>
<TONERYELLOW>80</TONERYELLOW><TRANSFERKIT>OK</TRANSFERKIT></CARTRIDGES>
<PAGECOUNTERS><BLACK>3877</BLACK><COLOR>4760</COLOR><COPYTOTAL>288</COPYTOTAL><SCANNED>2806</SCANNED>
<SCAN_COPY>182</SCAN_COPY><SCAN_FAX>0</SCAN_FAX><SCAN_SEND>2624</SCAN_SEND><SHEETS_DUPLEX>1926</SHEETS_DUPLEX>
<SHEETS_SIMPLEX>4785</SHEETS_SIMPLEX><SHEETS_TOTAL>6711</SHEETS_TOTAL><TOTAL>8637</TOTAL></PAGECOUNTERS>
</DEVICE></CONTENT></REQUEST>"""


class AgentXmlTests(TestCase):
    def setUp(self):
        self.printer = Printer.objects.create(
            ip_address="10.0.0.42", serial_number="TEST42", model="HP Color LaserJet", mac_address="00:11:22:33:44:55"
        )

        for name in (
            "sync_to_monthly_reports",
            "reconcile_contract_device_link",
            "_save_xml_export",
            "get_channel_layer",
        ):
            mock = self.enterContext(patch("inventory.services." + name))
            if name == "_save_xml_export":
                self.export = mock
            if name == "get_channel_layer":
                mock.return_value.group_send = AsyncMock()

    def poll(self, xml=XML, hybrid=False, expect_web=False, success=True):
        if hybrid:
            self.printer.polling_method = "HYBRID"
            self.printer.save()
            for color in ("cyan", "magenta", "yellow"):
                WebParsingRule.objects.create(printer=self.printer, field_name="toner_" + color, url_path="/")
        with (
            tempfile.NamedTemporaryFile() as source,
            patch("inventory.services._run_snmp_inventory", return_value=(True, source.name, "")),
            patch("inventory.services.execute_web_parsing", return_value=(True, {"toner_cyan": "33"}, "")) as web,
            patch("http.client.HTTPSConnection") as https,
        ):
            source.write(xml.encode())
            source.flush()
            ok, msg = services.run_inventory_for_printer(self.printer.pk, xml_path=source.name)
        https.assert_not_called()
        self.assertEqual(ok, success, msg)
        self.assertEqual(web.call_count, int(expect_web))
        if success:
            return PageCounter.objects.filter(task__printer=self.printer).latest("pk")

    def test_agent_counters(self):
        row = self.poll()
        self.assertEqual(row.task.match_rule, "SN_MAC")
        self.assertEqual((row.total_pages, row.bw_a4, row.color_a4), (8637, 0, 8637))
        self.assertEqual(
            (row.toner_black, row.toner_cyan, row.toner_magenta, row.toner_yellow), ("80", "100", "80", "80")
        )
        self.assertEqual(row.transfer_kit, "OK")
        self.assertEqual((row.scan_total, row.scan_copy, row.scan_send, row.scan_fax), (2806, 182, 2624, 0))
        self.assertEqual(
            (row.copy_total, row.sheets_total, row.sheets_simplex, row.sheets_duplex), (288, 6711, 4785, 1926)
        )

    def test_hybrid_no_browser_when_agent_supplied_toner(self):
        row = self.poll(hybrid=True)
        self.assertIn("<BLACK>3877</BLACK>", self.export.call_args.args[1])
        self.assertEqual((row.scan_total, row.scan_fax, row.transfer_kit, row.toner_cyan), (2806, 0, "OK", "100"))

    def test_hybrid_partial_retains_agent_fields(self):
        row = self.poll(XML.replace("<TONERCYAN>100</TONERCYAN>", ""), hybrid=True, expect_web=True)
        self.assertEqual((row.scan_total, row.scan_fax, row.transfer_kit, row.toner_cyan), (2806, 0, "OK", "33"))

    def test_missing_or_invalid_is_null_and_zero_is_valid(self):
        for value in (None, "-1", "1.5", "n/a", "", "9" * 100, ["1", "2"], "0"):
            pc = {"TOTAL": "15", "SCANNED": value}
            counters = extract_page_counters({"CONTENT": {"DEVICE": {"PAGECOUNTERS": pc}}})
            self.assertEqual(counters.get("scan_total"), 0 if value == "0" else None)
            self.assertIsNone(counters.get("sheets_total"))
            self.assertEqual(counters["bw_a4"], 15)

    def test_existing_mac_only_printer_becomes_color_without_recreation(self):
        self.printer.mac_address = "00:11:22:33:44:55"
        self.printer.last_match_rule = "MAC_ONLY"
        self.printer.save()
        previous = InventoryTask.objects.create(printer=self.printer, status="SUCCESS", match_rule="MAC_ONLY")
        old = PageCounter.objects.create(task=previous, bw_a4=8600, color_a4=0, total_pages=8600)
        row = self.poll()
        self.printer.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual((self.printer.last_match_rule, row.task.match_rule), ("SN_MAC", "SN_MAC"))
        self.assertEqual((row.bw_a4, row.color_a4), (0, 8637))
        self.assertEqual(old.bw_a4, 8600)
        self.assertEqual(Printer.objects.count(), 1)

    def test_real_reset_still_rejected(self):
        previous = InventoryTask.objects.create(printer=self.printer, status="SUCCESS")
        PageCounter.objects.create(task=previous, bw_a4=12000, total_pages=12000)
        self.poll(success=False)
        self.assertEqual(InventoryTask.objects.latest("pk").status, "HISTORICAL_INCONSISTENCY")
