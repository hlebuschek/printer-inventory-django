"""
Колонные фильтры страницы месяца большим набором: фронт шлёт их POST-телом (строку запроса длиннее
~8 КБ режет nginx, ~16 КБ daphne), API должен отвечать так же, как на те же параметры в GET.
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, modify_settings, override_settings

from monthly_report.models import MonthControl, MonthlyReport

LOCMEM_CACHES = {
    alias: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"test-filter-post-{alias}"}
    for alias in ("default", "sessions", "inventory")
}

NO_OIDC_REFRESH = {
    "remove": [
        "mozilla_django_oidc.middleware.SessionRefresh",
        "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
    ]
}

MONTH = date(2026, 9, 1)
URL = "/monthly-report/api/month/2026/9/"


def _address(i):
    return f"Иркутская область > Иркутск > ул. Длинная улица номер {i:03d}, д. {i}"


@override_settings(CACHES=LOCMEM_CACHES)
@modify_settings(MIDDLEWARE=NO_OIDC_REFRESH)
class MonthDetailPostFiltersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        MonthControl.objects.create(month=MONTH, is_published=True)
        MonthlyReport.objects.bulk_create(
            MonthlyReport(
                month=MONTH,
                order_number=i,
                organization="Org",
                branch="b",
                city="c",
                address="a",
                glpi_location=_address(i),
                equipment_model="Model",
                serial_number=f"SN{i:03d}",
                inventory_number=f"INV{i:03d}",
            )
            for i in range(1, 201)
        )
        cls.admin = get_user_model().objects.create_superuser("admin_filter_post", "a@example.com", "x")

    def setUp(self):
        self.client.force_login(self.admin)
        # 120 адресов из 200: столько выбирают руками, инверсия «кроме» тут не спасает
        self.params = {
            "glpi_addr__in": "||".join(_address(i) for i in range(1, 121)),
            "per_page": "50",
            "page": "2",
            "sort": "num",
        }

    def test_long_filter_does_not_fit_get(self):
        """Предпосылка: такой набор в URL не пролезает даже через daphne (лимит ~16 КБ)."""
        from urllib.parse import urlencode

        self.assertGreater(len(urlencode(self.params)), 16000)

    def test_post_matches_get(self):
        by_get = self.client.get(URL, self.params).json()
        by_post = self.client.post(URL, self.params).json()

        self.assertTrue(by_post["ok"])
        self.assertEqual(by_post["pagination"]["total"], 120)
        self.assertEqual([r["id"] for r in by_post["reports"]], [r["id"] for r in by_get["reports"]])
        self.assertEqual(by_post["pagination"], by_get["pagination"])
        self.assertEqual(by_post["choices"], by_get["choices"])

    def test_post_exclude_mode(self):
        params = {**self.params, "glpi_addr__op": "nin", "page": "1"}
        data = self.client.post(URL, params).json()
        self.assertEqual(data["pagination"]["total"], 80)

    def test_post_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(URL, self.params).status_code, 403)
