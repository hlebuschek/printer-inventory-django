"""
Колонные фильтры договоров большим набором приходят POST-телом (строку запроса длиннее ~8 КБ режет nginx,
~16 КБ daphne): /contracts/api/devices/ и /contracts/api/filters/ должны отвечать так же, как на GET.
"""

import time

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import Client, TestCase, override_settings

from contracts.models import City, ContractDevice, ContractStatus, DeviceModel, Manufacturer
from inventory.models import Organization

LOCMEM_CACHES = {
    alias: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"test-contract-post-{alias}"}
    for alias in ("default", "sessions", "inventory")
}


def _perm(codename, model):
    ct = ContentType.objects.get(app_label="contracts", model=model)
    return Permission.objects.get(content_type=ct, codename=codename)


def _address(i):
    return f"Иркутская область > Иркутск > ул. Длинная улица номер {i:03d}, д. {i}"


@override_settings(CACHES=LOCMEM_CACHES)
class ContractFiltersPostTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        org = Organization.objects.create(name="ООО Ромашка")
        city = City.objects.create(name="Иркутск")
        model = DeviceModel.objects.create(manufacturer=Manufacturer.objects.create(name="Kyocera"), name="M2040")
        status = ContractStatus.objects.create(name="Активен")
        ContractDevice.objects.bulk_create(
            ContractDevice(
                organization=org,
                city=city,
                address=f"адрес {i}",
                glpi_location=_address(i),
                model=model,
                status=status,
                serial_number=f"SN{i:03d}",
            )
            for i in range(1, 201)
        )
        cls.user = get_user_model().objects.create_user(username="contract_post_viewer", password="x")
        cls.user.user_permissions.add(
            _perm("access_contracts_app", "contractsaccess"), _perm("view_contractdevice", "contractdevice")
        )

    def _login(self, client):
        """force_login + свежий oidc_id_token_expiration, иначе SessionRefresh редиректит на Keycloak."""
        client.force_login(self.user)
        session = client.session
        session["oidc_id_token_expiration"] = time.time() + 3600
        session.save()

    def setUp(self):
        self._login(self.client)
        self.params = {"glpi_location__in": "||".join(_address(i) for i in range(1, 121)), "per_page": "500"}

    def test_devices_post_matches_get(self):
        by_get = self.client.get("/contracts/api/devices/", self.params).json()
        by_post = self.client.post("/contracts/api/devices/", self.params).json()
        self.assertEqual(len(by_post["devices"]), 120)
        self.assertEqual([d["id"] for d in by_post["devices"]], [d["id"] for d in by_get["devices"]])

    def test_devices_post_exclude_mode(self):
        params = {**self.params, "glpi_location__op": "nin"}
        by_post = self.client.post("/contracts/api/devices/", params).json()
        self.assertEqual(len(by_post["devices"]), 80)

    def test_filters_post_matches_get(self):
        params = {"glpi_location__in": self.params["glpi_location__in"], "serial__in": "SN001||SN150"}
        by_get = self.client.get("/contracts/api/filters/", params).json()
        by_post = self.client.post("/contracts/api/filters/", params).json()
        self.assertEqual(by_post, by_get)
        # кросс-фильтрация действительно применилась: адрес SN150 не входит в выбранные 120
        self.assertEqual(by_post["choices"]["serial"][:3], ["SN001", "SN002", "SN003"])

    def test_post_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        self._login(client)
        self.assertEqual(client.post("/contracts/api/devices/", self.params).status_code, 403)
