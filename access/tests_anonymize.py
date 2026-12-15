"""Обезличивание БД: покрытие всех полей и SQL-функции согласованной замены."""

from django.db import connection
from django.test import TestCase

from access import anonymize


class CoverageTests(TestCase):
    def test_every_text_column_is_described(self):
        """Новое текстовое/JSON/IP поле без правила в SPEC — команда не запустится. Здесь — заранее."""
        missing, stale = anonymize.check_coverage()
        self.assertEqual(missing, [], "добавьте правило (замена или keep) в access/anonymize.SPEC")
        self.assertEqual(stale, [], "в SPEC есть поля, которых нет в моделях")

    def test_all_rules_compile(self):
        with connection.cursor() as cur:
            types = anonymize.column_types(cur)
        updates = anonymize.build_updates(types)
        self.assertTrue(updates)
        # текст чистится вторым проходом, после того как серийники уже в справочнике
        phases = [p for p, _, _ in updates]
        self.assertEqual(phases, sorted(phases))


class SqlFunctionTests(TestCase):
    """SQL-функции во временной схеме anon тестовой базы."""

    def setUp(self):
        with connection.cursor() as cur:
            cur.execute(anonymize.SETUP_SQL)

    def q(self, sql, *params):
        with connection.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()[0]

    def test_consistent_mapping(self):
        a = self.q("SELECT anon.m('org', 'ООО Ромашка')")
        self.assertEqual(a, "Организация 0001")
        self.assertEqual(self.q("SELECT anon.m('org', 'ООО Ромашка')"), a)
        self.assertEqual(self.q("SELECT anon.m('org', 'ООО Лютик')"), "Организация 0002")
        self.assertEqual(self.q("SELECT anon.m('org', '')"), "")
        self.assertIsNone(self.q("SELECT anon.m('org', NULL)"))

    def test_ip_keeps_subnet_structure(self):
        a = self.q("SELECT anon.ip('172.18.226.42')")
        b = self.q("SELECT anon.ip('172.18.5.7')")
        c = self.q("SELECT anon.ip('172.19.226.42')")
        self.assertEqual(a.split(".")[2:], ["226", "42"])
        self.assertEqual(a.split(".")[:2], b.split(".")[:2])  # одна /16 — одна замена
        self.assertNotEqual(a, c)
        self.assertTrue(a.startswith("10."))
        self.assertEqual(self.q("SELECT anon.cidr('172.18.226.0/24')"), a.rsplit(".", 1)[0] + ".0/24")

    def test_mac_serial_identity(self):
        mac = self.q("SELECT anon.mac('aa-bb-cc-dd-ee-ff')")
        self.assertEqual(mac, self.q("SELECT anon.mac('AA:BB:CC:DD:EE:FF')"))
        self.assertRegex(mac, r"^02:00:[0-9a-f]{2}(:[0-9a-f]{2}){3}$")
        sn = self.q("SELECT anon.m('serial', anon.up(btrim(' r5m8606066 ')))")
        self.assertEqual(self.q("SELECT anon.sn_lower('R5M8606066')"), sn.lower())
        self.assertEqual(
            self.q("SELECT anon.identity('sn:r5m8606066|mac:AA:BB:CC:DD:EE:FF')"), f"sn:{sn.lower()}|mac:{mac}"
        )
        self.assertEqual(self.q("SELECT anon.identity('mac:')"), "mac:")

    def test_scrub_replaces_ip_mac_email_and_known_serials(self):
        self.q("SELECT anon.m('serial', 'R5M8606066')")
        out = self.q(
            "SELECT anon.scrub(%s)",
            "XML missing for 172.18.226.42 after GLPI; MAC AA:BB:CC:DD:EE:FF у r5m8606066, "
            "письмо ivanov@corp.ru; 172.18.226.4 и 10.0.1.5",
        )
        for leaked in ("172.18.226.42", "172.18.226.4 ", "AA:BB:CC", "r5m8606066", "ivanov@corp.ru"):
            self.assertNotIn(leaked, out)
        self.assertIn("SN000001", out)
        self.assertIn("user@example.invalid", out)
        self.assertIn(self.q("SELECT anon.ip('172.18.226.42')"), out)
        # замена не попала под следующую: 10.0.1.5 исходный → своя замена, не та, что у 172.18.x
        self.assertIn(self.q("SELECT anon.ip('10.0.1.5')"), out)

    def test_known_names_and_cyrillic_serials_in_text(self):
        city = self.q("SELECT anon.m('city', 'Усть-Илимск')")
        self.q("SELECT anon.m('city', 'Илимск')")
        sn = self.q("SELECT anon.m('serial', anon.up('ск1а007898'))")
        with connection.cursor() as cur:
            cur.execute(anonymize.KNOWN_SQL)
        self.assertEqual(self.q("SELECT anon.replace_known('ЦТЭ усть-илимск')"), f"ЦТЭ {city}")
        out = self.q("SELECT anon.scrub('СК1А007898, Усть-Илимск')")
        self.assertEqual(out, f"{sn}, {city}")

    def test_unknown_serial_like_tokens_in_text(self):
        known = self.q("SELECT anon.m('serial', 'R5M8606066')")
        out = self.q("SELECT anon.scrub('Несоответствие: серийный номер (CNCRS1C253 != R5M8606066), модель M2040dn')")
        self.assertNotIn("CNCRS1C253", out)
        self.assertIn(known, out)
        self.assertIn("M2040dn", out)  # короткое название модели не трогаем

    def test_hosts_and_stacktrace_addresses(self):
        out = self.q(
            "SELECT anon.scrub(%s)",
            "HTTPSConnectionPool(host='psa-glpi01-i01.ie.corp', port=443); #0 0x564cbe5de03e <unknown>; user@example.invalid",
        )
        self.assertNotIn("ie.corp", out)
        self.assertNotIn("psa-glpi01", out)
        self.assertIn("host-0001.example.invalid", out)
        self.assertIn("0x564cbe5de03e", out)
        self.assertIn("user@example.invalid", out)

    def test_serial_list_and_filename(self):
        out = self.q("SELECT anon.serial_list('JL12DZX, S/N VNC3K30513')")
        self.assertNotIn("JL12DZX", out)
        self.assertNotIn("VNC3K30513", out)
        self.assertIn("S/N SN", out)
        params = '{"month": "2026-10-01", "filename": "Отчёт ООО Ромашка.xlsx", "allow_edit": true}'
        out = self.q("SELECT anon.strip_key(%s::jsonb::text, 'filename')::jsonb::text", params)
        self.assertNotIn("Ромашка", out)
        self.assertIn('"month": "2026-10-01"', out)

    def test_usernames_in_text_as_whole_words(self):
        user = self.q("SELECT anon.m('user', 'sosninao')")
        self.q("SELECT anon.m('user', 'admin')")
        out = self.q("SELECT anon.scrub('Сканирование сети, вручную (sosninao): 10.0.238.17; administrator')")
        self.assertIn(f"вручную ({user})", out)
        self.assertNotIn("sosninao", out)
        self.assertIn("administrator", out)  # не слово «admin» — не трогаем

    def test_strip_values_json_and_nested(self):
        plain = '[{"type": "send_keys", "selector": "#pw", "value": "Secr3t\\"x"}]'
        self.assertNotIn("Secr3t", self.q("SELECT anon.strip_values(%s::jsonb::text)::jsonb::text", plain))
        nested = '[{"actions_chain": "[{\\"type\\": \\"send_keys\\", \\"value\\": \\"Secr3t\\"}]"}]'
        out = self.q("SELECT anon.strip_values(%s::jsonb::text)::jsonb::text", nested)
        self.assertNotIn("Secr3t", out)
        self.assertIn("send_keys", out)


class UniqueConflictTests(TestCase):
    """Нормализация не должна склеивать значения, которые уникальный индекс различает (unique_active_mac на проде)."""

    def setUp(self):
        with connection.cursor() as cur:
            cur.execute(anonymize.SETUP_SQL)
            self.types = anonymize.column_types(cur)

    def run_updates(self, table, phase=1):
        """Как команда: резерв исходных значений, разведение совпадений, UPDATE."""
        with connection.cursor() as cur:
            unique = anonymize.unique_columns(cur)
            anonymize.reserve_unique_values(cur, unique)
            split = []
            for p, t, sql in anonymize.build_updates(self.types, unique):
                if t == table and p == phase:
                    split += anonymize.split_unique_conflicts(cur, t, p, self.types, unique)
                    cur.execute(sql)
        return split

    def test_mac_in_different_case_on_active_printers(self):
        from inventory.models import Printer

        a = Printer.objects.create(
            ip_address="172.18.0.1", serial_number="A1", snmp_community="p", mac_address="aa:bb:cc:dd:ee:ff"
        )
        b = Printer.objects.create(
            ip_address="172.18.0.2", serial_number="B1", snmp_community="p", mac_address="AA:BB:CC:DD:EE:FF"
        )
        c = Printer.objects.create(
            ip_address="172.18.0.3", serial_number="C1", snmp_community="p", mac_address="11-22-33-44-55-66"
        )
        split = self.run_updates("inventory_printer")  # без разведения — UniqueViolation
        self.assertEqual(split, ["inventory_printer.mac_address"])
        macs = {p.pk: p.mac_address for p in Printer.objects.filter(pk__in=[a.pk, b.pk, c.pk])}
        self.assertEqual(len(set(macs.values())), 3)
        for mac in macs.values():
            self.assertRegex(mac, r"^02:00:")
        # то же написание в другой таблице и в тексте — та же замена
        with connection.cursor() as cur:
            cur.execute(
                "SELECT anon.mac('aa:bb:cc:dd:ee:ff'), anon.mac('AA-BB-CC-DD-EE-FF'), anon.mac('11:22:33:44:55:66')"
            )
            lower, upper_dash, other = cur.fetchone()
        self.assertEqual(lower, macs[a.pk])
        self.assertEqual(upper_dash, macs[b.pk])
        self.assertEqual(other, macs[c.pk])

    def test_usb_serial_with_spaces_and_case(self):
        from inventory.models import Printer

        common = dict(ip_address="172.18.0.9", snmp_community="p", connection_type="USB")
        Printer.objects.create(serial_number="abc123", **common)
        Printer.objects.create(serial_number="ABC123 ", **common)
        self.assertEqual(self.run_updates("inventory_printer"), ["inventory_printer.serial_number"])
        serials = list(Printer.objects.filter(connection_type="USB").values_list("serial_number", flat=True))
        self.assertEqual(len(set(serials)), 2)

    def test_inactive_duplicates_are_not_split(self):
        """Индекс только по активным: неактивный дубль сохраняет общую замену (связи не рвём зря)."""
        from inventory.models import Printer

        Printer.objects.create(
            ip_address="172.18.0.1", serial_number="A1", snmp_community="p", mac_address="aa:bb:cc:dd:ee:ff"
        )
        Printer.objects.create(
            ip_address="172.18.0.2",
            serial_number="B1",
            snmp_community="p",
            mac_address="AA:BB:CC:DD:EE:FF",
            is_active=False,
        )
        self.assertEqual(self.run_updates("inventory_printer"), [])
        self.assertEqual(len(set(Printer.objects.values_list("mac_address", flat=True))), 1)

    def test_replacement_never_equals_raw_value_of_another_row(self):
        """Замена 02:00:.. / 10.x не должна совпасть с ещё не заменённым MAC или IP другой строки."""
        from inventory.models import Printer

        Printer.objects.create(
            ip_address="172.18.5.5", serial_number="A1", snmp_community="p", mac_address="AA:BB:CC:DD:EE:01"
        )
        Printer.objects.create(
            ip_address="10.0.5.5", serial_number="B1", snmp_community="p", mac_address="02:00:00:00:00:01"
        )
        Printer.objects.create(
            ip_address="10.1.5.5", serial_number="C1", snmp_community="p", mac_address="02:00:00:00:00:02"
        )
        raw = set(Printer.objects.values_list("mac_address", "ip_address"))
        self.run_updates("inventory_printer")
        new = list(Printer.objects.values_list("mac_address", "ip_address"))
        self.assertEqual(len({m for m, _ in new}), 3)
        self.assertEqual(len({ip for _, ip in new}), 3)
        raw_macs, raw_ips = {m for m, _ in raw}, {ip for _, ip in raw}
        for mac, ip in new:
            self.assertNotIn(mac, raw_macs)
            self.assertNotIn(ip, raw_ips)
            self.assertFalse(ip.startswith(("10.0.", "10.1.")), ip)  # исходные /16 зарезервированы

    def test_rule_without_dictionary_gets_suffix(self):
        """identity (своё SQL-правило): sn:abc и sn:ABC в одной сети склеились бы — второму суффикс « #1»."""
        from inventory.models import DiscoveredDevice, ScanNetwork

        net = ScanNetwork.objects.create(name="n", cidr="172.18.0.0/24")
        DiscoveredDevice.objects.create(network=net, identity="sn:abc123", ip_address="172.18.0.1")
        DiscoveredDevice.objects.create(network=net, identity="sn:ABC123", ip_address="172.18.0.2")
        self.assertEqual(self.run_updates("inventory_discovereddevice"), ["inventory_discovereddevice.identity"])
        identities = sorted(DiscoveredDevice.objects.values_list("identity", flat=True))
        self.assertEqual(len(set(identities)), 2)
        self.assertTrue(identities[1].endswith(" #1"), identities)
