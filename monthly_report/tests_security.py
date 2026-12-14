"""Security review (декабрь 2026): сброс ручных флагов не меняет закрытый месяц; WebSocket — Origin и права."""

import json
from datetime import date, timedelta

from channels.testing import WebsocketCommunicator

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.test import TestCase, TransactionTestCase, modify_settings, override_settings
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
class ClosedMonthResetTests(TestCase):
    def setUp(self):
        self.month = date(2026, 10, 1)
        self.report = MonthlyReport.objects.create(
            month=self.month,
            organization="Org",
            branch="b",
            city="c",
            address="a",
            equipment_model="Kyocera ECOSYS M2040dn",
            serial_number="SN-CLOSED-1",
            inventory_number="INV1",
            a4_bw_start=1000,
            a4_bw_end=1000,
            a4_bw_end_manual=True,
            a4_bw_end_auto=1500,
        )
        user = get_user_model().objects.create_user("closer", password="x")
        for codename in ("access_monthly_report", "can_reset_auto_polling"):
            user.user_permissions.add(Permission.objects.get(codename=codename))
        self.client.force_login(user)

    def post(self, url, payload):
        return self.client.post(url, data=json.dumps(payload), content_type="application/json")

    def assert_untouched(self):
        self.report.refresh_from_db()
        self.assertEqual(self.report.a4_bw_end, 1000)
        self.assertTrue(self.report.a4_bw_end_manual)

    def test_reset_all_flags_closed_month(self):
        MonthControl.objects.create(month=self.month, edit_until=timezone.now() - timedelta(days=1))
        resp = self.post(reverse("reset_manual_flags"), {"report_id": self.report.id})
        self.assertEqual(resp.status_code, 403)
        self.assert_untouched()

    def test_reset_one_flag_without_month_control(self):
        resp = self.post(reverse("api_reset_manual_flag", args=[self.report.id]), {"field": "a4_bw_end"})
        self.assertEqual(resp.status_code, 403)
        self.assert_untouched()


@override_settings(
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    ALLOWED_HOSTS=["printers.example"],
)
class WebSocketAccessTests(TransactionTestCase):
    async def connect(self, consumer, path, user, origin=b"https://printers.example"):
        communicator = WebsocketCommunicator(consumer, path, headers=[(b"origin", origin)])
        communicator.scope["user"] = user
        connected, _ = await communicator.connect()
        await communicator.disconnect()
        return connected

    async def test_foreign_origin_rejected(self):
        from channels.security.websocket import AllowedHostsOriginValidator

        from inventory.consumers import InventoryConsumer

        user = await self._user("ws-origin", "access_inventory_app")
        app = AllowedHostsOriginValidator(InventoryConsumer.as_asgi())
        self.assertFalse(await self.connect(app, "/ws/inventory/", user, origin=b"https://evil.example"))
        self.assertTrue(await self.connect(app, "/ws/inventory/", user))

    async def test_permissions_required(self):
        from inventory.consumers import InventoryConsumer
        from monthly_report.consumers import MonthlyReportConsumer

        inv = InventoryConsumer.as_asgi()
        self.assertFalse(await self.connect(inv, "/ws/inventory/", AnonymousUser()))
        self.assertFalse(await self.connect(inv, "/ws/inventory/", await self._user("ws-none")))
        self.assertTrue(await self.connect(inv, "/ws/inventory/", await self._user("ws-inv", "access_inventory_app")))

        inactive = await self._user("ws-off", "access_inventory_app", active=False)
        self.assertFalse(await self.connect(inv, "/ws/inventory/", inactive))

        monthly = MonthlyReportConsumer.as_asgi()
        user = await self._user("ws-month", "access_monthly_report")
        communicator = WebsocketCommunicator(monthly, "/ws/monthly-report/2026/10/")
        communicator.scope["user"] = user
        communicator.scope["url_route"] = {"kwargs": {"year": "2026", "month": "10"}}
        connected, _ = await communicator.connect()
        self.assertTrue(connected)
        await communicator.disconnect()

        communicator = WebsocketCommunicator(monthly, "/ws/monthly-report/2026/10/")
        communicator.scope["user"] = await self._user("ws-nomonth", "access_inventory_app")
        communicator.scope["url_route"] = {"kwargs": {"year": "2026", "month": "10"}}
        connected, _ = await communicator.connect()
        self.assertFalse(connected)

    async def _user(self, username, *codenames, active=True):
        from asgiref.sync import sync_to_async

        @sync_to_async
        def make():
            user = get_user_model().objects.create_user(username, password="x", is_active=active)
            user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
            return get_user_model().objects.get(pk=user.pk)  # сбрасываем кеш прав

        return await make()
