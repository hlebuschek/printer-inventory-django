"""
Метрика «Факт + без изменений» на /monthly-report/:
автозаполненные позиции + позиции, у которых конечные счётчики за месяц равны начальным (склад, простой).
"""

from datetime import date

from django.core.cache import cache
from django.test import TestCase

from monthly_report.models import MonthlyReport
from monthly_report.views import COUNTER_FIELDS, MONTH_METRICS_CACHE_PREFIX, _calculate_month_metrics


class MonthMetricsUnchangedTests(TestCase):
    def setUp(self):
        self.month = date(2026, 3, 1)
        self.perms = set(COUNTER_FIELDS)
        perm_key = "_".join(sorted(self.perms))
        cache.delete(f"{MONTH_METRICS_CACHE_PREFIX}:{self.month.year}-{self.month.month:02d}:{perm_key}")

    def _report(self, serial, ip="", start=0, end=0, manual=False):
        return MonthlyReport.objects.create(
            month=self.month,
            organization="Org",
            branch="b",
            city="c",
            address="a",
            equipment_model="Unknown Model XYZ",
            serial_number=serial,
            inventory_number=f"INV-{serial}",
            device_ip=ip or None,
            a4_bw_start=start,
            a4_bw_end=end,
            a4_bw_end_manual=manual,
        )

    def test_auto_plus_unchanged(self):
        self._report("AUTO", ip="10.0.0.1", start=100, end=200)  # автоопрос
        self._report("AUTO-SAME", ip="10.0.0.2", start=700, end=700)  # автоопрос, считается один раз
        self._report("STOCK", start=500, end=500, manual=True)  # склад: введено вручную, не изменилось
        self._report("MANUAL", start=100, end=150, manual=True)  # реально заполняли руками
        self._report("EMPTY", start=300, end=0)  # ещё не заполнено - не «без изменений»

        metrics = _calculate_month_metrics(self.month, self.perms)

        self.assertEqual(metrics["auto_fill_actual_percentage"], 40.0)
        self.assertEqual(metrics["auto_fill_plus_unchanged_percentage"], 60.0)

    def test_empty_month(self):
        metrics = _calculate_month_metrics(self.month, self.perms)
        self.assertIsNone(metrics["auto_fill_plus_unchanged_percentage"])
