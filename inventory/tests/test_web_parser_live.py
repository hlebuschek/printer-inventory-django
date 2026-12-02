"""Эндпоинт записи правил веб-парсера кликами: права и ответы без живого браузера."""

import json

from django.contrib.auth.models import Permission, User
from django.test import TestCase, modify_settings

URL = "/inventory/api/web-parser/live/"


@modify_settings(
    MIDDLEWARE={
        "remove": [
            "mozilla_django_oidc.middleware.SessionRefresh",
            "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
        ]
    }
)
class WebParserLiveEndpointTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("live", password="x")
        self.client.force_login(self.user)

    def post(self, data):
        return self.client.post(URL, json.dumps(data), content_type="application/json")

    def grant(self):
        self.user.user_permissions.add(
            *Permission.objects.filter(codename__in=["access_inventory_app", "manage_web_parsing"])
        )

    def test_requires_manage_web_parsing(self):
        self.assertEqual(self.post({"op": "act"}).status_code, 403)

    def test_closed_session(self):
        self.grant()
        resp = self.post({"op": "act", "sid": "nope", "x": 1, "y": 1})
        self.assertEqual(resp.status_code, 410)
        self.assertIn("сессия записи закрыта", resp.json()["error"])

    def test_unknown_printer_is_404(self):
        self.grant()
        self.assertEqual(self.post({"op": "start", "printer_id": 999999}).status_code, 404)

    def test_get_not_allowed(self):
        self.grant()
        self.assertEqual(self.client.get(URL).status_code, 405)
