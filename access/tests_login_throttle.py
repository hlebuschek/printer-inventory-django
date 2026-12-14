"""Ограничение перебора паролей локального входа (access/login_throttle.py)."""

import time
from unittest import mock

from django.contrib.auth import authenticate, get_user_model
from django.test import RequestFactory, TestCase, modify_settings, override_settings

NO_OIDC_REFRESH = {
    "remove": [
        "mozilla_django_oidc.middleware.SessionRefresh",
        "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
    ]
}
LOCMEM = {
    alias: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"login-throttle-{alias}"}
    for alias in ("default", "sessions", "inventory")
}


@modify_settings(MIDDLEWARE=NO_OIDC_REFRESH)
@override_settings(CACHES=LOCMEM, LOGIN_FAILURE_LIMIT=3, LOGIN_IP_FAILURE_LIMIT=5, LOGIN_LOCKOUT_SECONDS=900)
class LoginThrottleTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user("alice", password="right-pass")
        self.admin = User.objects.create_superuser("root", password="root-pass")

    def login(self, username, password, ip="10.0.0.7"):
        return self.client.post("/accounts/django-login/", {"username": username, "password": password}, REMOTE_ADDR=ip)

    def logged_in(self):
        return "_auth_user_id" in self.client.session

    def test_lockout_after_limit_even_with_right_password(self):
        for _ in range(3):
            self.login("alice", "wrong")
        resp = self.login("alice", "right-pass")
        self.assertFalse(self.logged_in())
        self.assertContains(resp, "Слишком много неудачных попыток")

    def test_lockout_applies_to_admin_login_and_is_case_insensitive(self):
        for _ in range(3):
            self.login("ROOT", "wrong")
        resp = self.client.post(
            "/admin/login/?next=/admin/", {"username": "root", "password": "root-pass"}, REMOTE_ADDR="10.0.0.8"
        )
        self.assertEqual(resp.status_code, 200)  # форма с ошибкой, а не редирект в админку
        self.assertFalse(self.logged_in())

    def test_success_resets_user_counter(self):
        for _ in range(2):
            self.login("alice", "wrong")
        self.login("alice", "right-pass")
        self.assertTrue(self.logged_in())
        self.client.logout()
        for _ in range(2):
            self.login("alice", "wrong")
        self.login("alice", "right-pass")
        self.assertTrue(self.logged_in())

    def test_ip_limit_across_usernames(self):
        for i in range(5):
            self.login(f"guess{i}", "wrong", ip="10.0.0.9")
        self.login("alice", "right-pass", ip="10.0.0.9")
        self.assertFalse(self.logged_in())
        self.login("alice", "right-pass", ip="10.0.0.10")  # с другого адреса — можно
        self.assertTrue(self.logged_in())

    @override_settings(LOGIN_LOCKOUT_SECONDS=1)
    def test_lock_expires(self):
        for _ in range(3):
            self.login("alice", "wrong")
        time.sleep(1.2)
        self.login("alice", "right-pass")
        self.assertTrue(self.logged_in())

    def test_cache_failure_does_not_block_login(self):
        request = RequestFactory().post("/accounts/django-login/")
        with (
            mock.patch("access.login_throttle.cache.get", side_effect=ConnectionError("redis down")),
            mock.patch("access.login_throttle.cache.add", side_effect=ConnectionError("redis down")),
        ):
            self.assertIsNone(authenticate(request, username="alice", password="wrong"))
            self.assertEqual(authenticate(request, username="alice", password="right-pass"), self.user)

    def test_force_login_unaffected(self):
        self.client.force_login(self.user)
        resp = self.client.get("/inventory/")
        self.assertNotEqual(resp.status_code, 302)
