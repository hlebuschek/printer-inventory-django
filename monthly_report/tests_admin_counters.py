"""
Правка строки месячного отчёта в админке должна вести себя как ручная правка на фронте:
пересчёт total_prints (с правилом дублей), флаг *_manual, запись в журнал, WebSocket.
Раньше админка просто сохраняла счётчики, и «итого за месяц» оставалось старым.
"""

from datetime import date
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, modify_settings, override_settings

from monthly_report.models import CounterChangeLog, MonthlyReport

LOCMEM_CACHES = {
    alias: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"test-admin-counters-{alias}"}
    for alias in ("default", "sessions", "inventory")
}
NO_OIDC_REFRESH = {
    "remove": [
        "mozilla_django_oidc.middleware.SessionRefresh",
        "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
    ]
}
MONTH = date(2026, 10, 1)
COUNTERS = (
    "a4_bw_start",
    "a4_bw_end",
    "a4_color_start",
    "a4_color_end",
    "a3_bw_start",
    "a3_bw_end",
    "a3_color_start",
    "a3_color_end",
)


@modify_settings(MIDDLEWARE=NO_OIDC_REFRESH)
@override_settings(
    CACHES=LOCMEM_CACHES,
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class AdminCounterEditTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("adm", "adm@example.com", "x")
        self.client.force_login(self.admin)

    def _row(self, order, serial="SN-ADM-1", inventory="INV-1", **counters):
        return MonthlyReport.objects.create(
            month=MONTH,
            order_number=order,
            organization="Org",
            branch="b",
            city="c",
            address="a",
            equipment_model="Kyocera TASKalfa 3011i",
            serial_number=serial,
            inventory_number=inventory,
            **counters,
        )

    def _post_change(self, row, **overrides):
        row.refresh_from_db()
        data = {
            f: getattr(row, f)
            for f in (
                "organization",
                "branch",
                "city",
                "address",
                "equipment_model",
                "serial_number",
                "inventory_number",
                "normative_availability",
                "actual_downtime",
                "total_requests",
                "non_overdue_requests",
                *COUNTERS,
            )
        }
        data["month"] = row.month.isoformat()
        data.update(overrides)
        return self.client.post(f"/admin/monthly_report/monthlyreport/{row.pk}/change/", data)

    def test_counter_edit_recomputes_total_and_logs(self):
        row = self._row(1, a4_bw_start=1000, a4_bw_end=1000, total_prints=0)

        with mock.patch("monthly_report.services.counter_edit._broadcast") as broadcast:
            resp = self._post_change(row, a4_bw_end=1500)

        self.assertEqual(resp.status_code, 302, resp.content[:500])
        row.refresh_from_db()
        self.assertEqual(row.a4_bw_end, 1500)
        self.assertEqual(row.total_prints, 500)
        self.assertTrue(row.a4_bw_end_manual, "иначе следующий опрос перезапишет значение")
        log = CounterChangeLog.objects.get(monthly_report=row)
        self.assertEqual((log.field_name, log.old_value, log.new_value), ("a4_bw_end", 1000, 1500))
        self.assertEqual(log.user, self.admin)
        self.assertIn("админк", log.comment)
        broadcast.assert_called_once()

    def test_websocket_messages_sent(self):
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        row = self._row(1, a4_bw_start=1000, a4_bw_end=1000)
        layer = get_channel_layer()
        channel = async_to_sync(layer.new_channel)()
        async_to_sync(layer.group_add)("monthly_report_2026_10", channel)

        self._post_change(row, a4_bw_end=1500)

        first = async_to_sync(layer.receive)(channel)
        second = async_to_sync(layer.receive)(channel)
        self.assertEqual((first["type"], first["field"], first["new_value"]), ("counter_update", "a4_bw_end", 1500))
        self.assertTrue(first["is_manual"])
        self.assertEqual(
            (second["type"], second["report_id"], second["total_prints"]), ("total_prints_update", row.pk, 500)
        )

    def test_duplicate_group_rule_applies(self):
        # Один аппарат двумя строками: первая считает только A4, вторая только A3
        first = self._row(1, a4_bw_start=100, a4_bw_end=100, a3_bw_start=10, a3_bw_end=10)
        second = self._row(2, a4_bw_start=100, a4_bw_end=900, a3_bw_start=10, a3_bw_end=50)

        self._post_change(first, a4_bw_end=400, a3_bw_end=70)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.total_prints, 300)  # только A4: A3 первой строки (+60) не считается
        self.assertEqual(second.total_prints, 40)  # только A3: A4 второй строки (+800) не считается

    def test_moving_row_out_of_group_recomputes_old_group(self):
        first = self._row(1, a4_bw_start=0, a4_bw_end=100, a3_bw_start=0, a3_bw_end=20)
        second = self._row(2, a4_bw_start=0, a4_bw_end=100, a3_bw_start=0, a3_bw_end=20)

        # Вторая строка по ошибке была дублем — меняем ей серийник
        self._post_change(second, serial_number="SN-OTHER")

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.total_prints, 120, "осталась одна в группе: A4 + A3")
        self.assertEqual(second.total_prints, 120)
        self.assertFalse(CounterChangeLog.objects.exists(), "счётчики не менялись — журнал пуст")

    def test_delete_from_group_recomputes_rest(self):
        first = self._row(1, a4_bw_start=0, a4_bw_end=100, a3_bw_start=0, a3_bw_end=20)
        second = self._row(2, a4_bw_start=0, a4_bw_end=100, a3_bw_start=0, a3_bw_end=20)
        self._post_change(first)  # пересчёт группы: 100 / 20
        first.refresh_from_db()
        self.assertEqual(first.total_prints, 100)

        resp = self.client.post(f"/admin/monthly_report/monthlyreport/{second.pk}/delete/", {"post": "yes"})

        self.assertEqual(resp.status_code, 302)
        first.refresh_from_db()
        self.assertEqual(first.total_prints, 120)


@modify_settings(MIDDLEWARE=NO_OIDC_REFRESH)
@override_settings(
    CACHES=LOCMEM_CACHES,
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class WebEditStillBroadcastsTests(TestCase):
    """api_update_counters после выноса общего кода в services.counter_edit: журнал, итог и WebSocket на месте."""

    def test_web_edit_logs_recomputes_and_broadcasts(self):
        import json
        from datetime import timedelta

        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        from django.contrib.auth.models import Permission
        from django.urls import reverse
        from django.utils import timezone

        from monthly_report.models import MonthControl

        MonthControl.objects.create(month=MONTH, edit_until=timezone.now() + timedelta(days=5))
        row = MonthlyReport.objects.create(
            month=MONTH,
            organization="Org",
            branch="b",
            city="c",
            address="a",
            equipment_model="Kyocera ECOSYS M2040dn",
            serial_number="SN-WEB-1",
            inventory_number="INV-W",
            a4_bw_start=1000,
            a4_bw_end=1000,
        )
        user = get_user_model().objects.create_user("editor", password="x")
        for codename in ("access_monthly_report", "edit_counters_end"):
            user.user_permissions.add(Permission.objects.get(codename=codename))
        self.client.force_login(user)
        layer = get_channel_layer()
        channel = async_to_sync(layer.new_channel)()
        async_to_sync(layer.group_add)("monthly_report_2026_10", channel)

        resp = self.client.post(
            reverse("api_update_counters", args=[row.id]),
            data=json.dumps({"fields": {"a4_bw_end": 1300}}),
            content_type="application/json",
        )

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["report"]["total_prints"], 300)
        self.assertEqual(
            CounterChangeLog.objects.get(monthly_report=row).comment, "Ручное редактирование через веб-интерфейс"
        )
        first = async_to_sync(layer.receive)(channel)
        second = async_to_sync(layer.receive)(channel)
        self.assertEqual(
            (first["type"], first["new_value"], first["user_username"]), ("counter_update", 1300, "editor")
        )
        self.assertEqual((second["type"], second["total_prints"]), ("total_prints_update", 300))
