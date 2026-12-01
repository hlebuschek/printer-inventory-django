"""
total_prints должен пересчитываться после возврата принтера на автоопрос.

Баг с прода: пользователь правил *_end вручную, потом нажимали «вернуть на автоопрос» —
*_end менялся на авто-значение, а total_prints оставался старым (в т.ч. 0).
"""

import json
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, modify_settings
from django.urls import reverse
from django.utils import timezone

from monthly_report.models import MonthControl, MonthlyReport

NO_OIDC_REFRESH = {
    "remove": [
        "mozilla_django_oidc.middleware.SessionRefresh",
        "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
    ]
}


@modify_settings(MIDDLEWARE=NO_OIDC_REFRESH)
class ResetManualFlagsRecomputeTests(TestCase):
    def setUp(self):
        self.month = date(2026, 11, 1)
        MonthControl.objects.create(month=self.month, edit_until=timezone.now() + timedelta(days=5))
        self.report = MonthlyReport.objects.create(
            month=self.month,
            organization="Org",
            branch="b",
            city="c",
            address="a",
            equipment_model="Kyocera ECOSYS M2040dn",
            serial_number="SN-RESET-1",
            inventory_number="INV1",
            a4_bw_start=1000,
            a4_bw_end=1000,  # ручное значение «конец = начало»
            a4_bw_end_manual=True,
            a4_bw_end_auto=1500,
            total_prints=0,
        )
        user = get_user_model().objects.create_user("resetter", password="x")
        for codename in ("access_monthly_report", "can_reset_auto_polling"):
            user.user_permissions.add(Permission.objects.get(codename=codename))
        self.client.force_login(user)

    def _post(self, url, payload):
        return self.client.post(url, data=json.dumps(payload), content_type="application/json")

    def test_reset_all_manual_flags_recomputes_total(self):
        resp = self._post(reverse("reset_manual_flags"), {"report_id": self.report.id})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.report.refresh_from_db()
        self.assertEqual(self.report.a4_bw_end, 1500)
        self.assertEqual(self.report.total_prints, 500)
        self.assertEqual(resp.json()["total_prints"], 500)

    def test_manual_end_on_row_without_serial_and_inventory(self):
        """Несетевой принтер без серийника и инв. номера: ручной ввод конца должен дать итог."""
        user = get_user_model().objects.get(username="resetter")
        user.user_permissions.add(Permission.objects.get(codename="edit_counters_end"))
        row = MonthlyReport.objects.create(
            month=self.month,
            order_number=2,
            organization="Org",
            branch="b",
            city="c",
            address="a",
            equipment_model="HP LaserJet 1020",
            serial_number="",
            inventory_number="",
            a4_bw_start=200,
        )
        resp = self._post(reverse("api_update_counters", args=[row.id]), {"fields": {"a4_bw_end": 260}})
        self.assertEqual(resp.status_code, 200, resp.content)
        row.refresh_from_db()
        self.assertEqual(row.total_prints, 60)

    def test_manual_end_plain_row_like_prod(self):
        """Прод, id=144067: одна строка, inv «отсутствует», ручной ввод A4 конца."""
        user = get_user_model().objects.get(username="resetter")
        user.user_permissions.add(Permission.objects.get(codename="edit_counters_end"))
        row = MonthlyReport.objects.create(
            month=self.month,
            order_number=18,
            organization="Org",
            branch="b",
            city="c",
            address="a",
            equipment_model="HP LaserJet M1132 MFP",
            serial_number="CNG9BDPB5V",
            inventory_number="отсутствует",
            a4_bw_start=29139,
        )
        resp = self._post(reverse("api_update_counters", args=[row.id]), {"fields": {"a4_bw_end": 29365}})
        self.assertEqual(resp.status_code, 200, resp.content)
        row.refresh_from_db()
        self.assertEqual(row.total_prints, 226)

    def test_row_without_serial_does_not_merge_rows_by_shared_inventory(self):
        """
        Прод, ноябрь 2026: правка строки без серийника с инв. «отсутствует» собирала в одну «группу дублей»
        ВСЕ строки с этим инв. номером (и с серийниками), и их итоги становились 0 (только A3).
        """
        user = get_user_model().objects.get(username="resetter")
        user.user_permissions.add(Permission.objects.get(codename="edit_counters_end"))
        common = dict(month=self.month, organization="Org", branch="b", city="c", address="a")
        others = [
            MonthlyReport.objects.create(
                **common,
                order_number=10 + i,
                equipment_model="HP LaserJet 1020",
                serial_number=f"SN-ABS-{i}",
                inventory_number="отсутствует",
                a4_bw_start=1000,
                a4_bw_end=1100 + i,
                total_prints=100 + i,
            )
            for i in range(3)
        ]
        no_serial = MonthlyReport.objects.create(
            **common,
            order_number=20,
            equipment_model="Xerox B210",
            serial_number="",
            inventory_number="отсутствует",
            a4_bw_start=17765,
        )
        resp = self._post(reverse("api_update_counters", args=[no_serial.id]), {"fields": {"a4_bw_end": 18402}})
        self.assertEqual(resp.status_code, 200, resp.content)
        no_serial.refresh_from_db()
        self.assertEqual(no_serial.total_prints, 637)
        for i, row in enumerate(others):
            row.refresh_from_db()
            self.assertEqual(row.total_prints, 100 + i)

    def test_recompute_month_keeps_rows_with_shared_inventory_separate(self):
        from monthly_report.services import recompute_month

        common = dict(month=self.month, organization="Org", branch="b", city="c", address="a")
        rows = [
            MonthlyReport.objects.create(
                **common,
                order_number=10 + i,
                equipment_model="HP LaserJet 1020",
                serial_number=sn,
                inventory_number="отсутствует",
                a4_bw_start=1000,
                a4_bw_end=1050,
            )
            for i, sn in enumerate(["SN-M-1", "SN-M-2", "", ""])
        ]
        recompute_month(self.month)
        totals = [MonthlyReport.objects.get(pk=r.pk).total_prints for r in rows]
        # две строки без серийника с одним инв. номером — это пара дублей (как в таблице): A4 + только A3
        self.assertEqual(totals, [50, 50, 50, 0])

    def test_reset_single_manual_flag_recomputes_total(self):
        url = reverse("api_reset_manual_flag", args=[self.report.id])
        resp = self._post(url, {"field": "a4_bw_end"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.report.refresh_from_db()
        self.assertEqual(self.report.a4_bw_end, 1500)
        self.assertEqual(self.report.total_prints, 500)
        self.assertEqual(resp.json()["total_prints"], 500)
