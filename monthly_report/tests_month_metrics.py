"""
Метрики месяцев на /monthly-report/:
- «Факт + без изменений»: автозаполненные позиции + позиции, у которых конечные счётчики за месяц равны
  начальным (склад, простой);
- сброс кэша метрик для любого набора прав;
- счётчики «IP получен/потерян» в карточке месяца.
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase, modify_settings, override_settings

from monthly_report.models import MonthlyReport
from monthly_report.views import COUNTER_FIELDS, _calculate_month_metrics, invalidate_month_metrics_cache

# Изолированный кэш: при доступном Redis тесты иначе пишут метрики тестовых месяцев в кэш разработки
LOCMEM_CACHES = {
    alias: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"test-month-metrics-{alias}"}
    for alias in ("default", "sessions", "inventory")
}

NO_OIDC_REFRESH = {
    "remove": [
        "mozilla_django_oidc.middleware.SessionRefresh",
        "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
    ]
}


def _report(month, serial, ip="", start=0, end=0, manual=False, inventory=None):
    return MonthlyReport.objects.create(
        month=month,
        organization="Org",
        branch="b",
        city="c",
        address="a",
        equipment_model="Unknown Model XYZ",
        serial_number=serial,
        inventory_number=inventory or f"INV-{serial}",
        device_ip=ip or None,
        a4_bw_start=start,
        a4_bw_end=end,
        a4_bw_end_manual=manual,
    )


@override_settings(CACHES=LOCMEM_CACHES)
class MonthMetricsUnchangedTests(TestCase):
    def setUp(self):
        self.month = date(2026, 3, 1)
        self.perms = set(COUNTER_FIELDS)
        invalidate_month_metrics_cache(self.month)

    def test_auto_plus_unchanged(self):
        _report(self.month, "AUTO", ip="10.0.0.1", start=100, end=200)  # автоопрос
        _report(self.month, "AUTO-SAME", ip="10.0.0.2", start=700, end=700)  # автоопрос, считается один раз
        _report(self.month, "STOCK", start=500, end=500, manual=True)  # склад: введено вручную, не изменилось
        _report(self.month, "MANUAL", start=100, end=150, manual=True)  # реально заполняли руками
        _report(self.month, "EMPTY", start=300, end=0)  # ещё не заполнено - не «без изменений»

        metrics = _calculate_month_metrics(self.month, self.perms)

        self.assertEqual(metrics["auto_fill_actual_percentage"], 40.0)
        self.assertEqual(metrics["auto_fill_plus_unchanged_percentage"], 60.0)

    def test_empty_month(self):
        metrics = _calculate_month_metrics(self.month, self.perms)
        self.assertIsNone(metrics["auto_fill_plus_unchanged_percentage"])

    def test_save_invalidates_cache_for_any_perm_set(self):
        """Раньше сбрасывались только 4 «типовых» набора прав - остальные видели старые метрики до часа."""
        perms = {"a4_bw_end"}  # нетиповой набор
        report = _report(self.month, "S1", start=500, end=0)
        self.assertEqual(_calculate_month_metrics(self.month, perms)["completion_percentage"], 0.0)

        report.a4_bw_end = 600
        report.save()  # post_save -> invalidate_month_metrics_cache

        self.assertEqual(_calculate_month_metrics(self.month, perms)["completion_percentage"], 100.0)


@override_settings(CACHES=LOCMEM_CACHES)
@modify_settings(MIDDLEWARE=NO_OIDC_REFRESH)
class MonthsListDiffTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("metrics_admin", "a@example.com", "x")
        self.client.force_login(self.user)

    def test_ip_gained_and_lost_counted(self):
        """exclude(device_ip="") обнулял выборку (GenericIPAddressField) - «IP +/-» в карточке всегда был 0."""
        prev, curr = date(2026, 1, 1), date(2026, 2, 1)
        _report(prev, "GAIN", start=1, end=1)
        _report(curr, "GAIN", ip="10.0.0.5", start=1, end=1)
        _report(prev, "LOSE", ip="10.0.0.6", start=1, end=1)
        _report(curr, "LOSE", start=1, end=1)
        _report(curr, "NEW", start=1, end=1)

        resp = self.client.get("/monthly-report/api/months/")
        self.assertEqual(resp.status_code, 200)
        feb = next(m for m in resp.json()["months"] if m["month_str"] == "2026-02")

        self.assertEqual(feb["diff_ip_gained"], 1)
        self.assertEqual(feb["diff_ip_lost"], 1)
        self.assertEqual(feb["diff_added"], 1)
        self.assertEqual(feb["diff_removed"], 0)
