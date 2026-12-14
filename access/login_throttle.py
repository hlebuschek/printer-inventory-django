"""
Ограничение перебора паролей для локального входа (/accounts/django-login/, /login/, /admin/login/).

LoginThrottleBackend стоит в AUTHENTICATION_BACKENDS перед ModelBackend: если для логина или IP набралось слишком много
неудачных попыток, он поднимает PermissionDenied — authenticate() сразу возвращает None, пароль даже не
проверяется. Попытки считает сигнал user_login_failed, успешный вход сбрасывает счётчик логина.
Вход через Keycloak (без username в credentials) не считается и не блокируется.

Счётчики — в кеше Django (Redis): окно LOGIN_LOCKOUT_SECONDS отсчитывается от первой неудачи в серии.
Если кеш недоступен, вход не блокируется (fail open) — иначе падение Redis закрыло бы вход всем.
"""

import hashlib
import logging

from django.conf import settings
from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.core.cache import cache
from django.core.exceptions import PermissionDenied

logger = logging.getLogger("access.login_throttle")

KEY_PREFIX = "login_fail"


def _limits():
    return (
        int(getattr(settings, "LOGIN_FAILURE_LIMIT", 5)),
        int(getattr(settings, "LOGIN_IP_FAILURE_LIMIT", 20)),
        int(getattr(settings, "LOGIN_LOCKOUT_SECONDS", 900)),
    )


def _user_key(username):
    digest = hashlib.sha256(str(username).strip().lower().encode()).hexdigest()[:32]
    return f"{KEY_PREFIX}:u:{digest}"


def _ip(request):
    if request is None:
        return ""
    from printer_inventory.middleware import _get_client_ip

    return _get_client_ip(request) or ""


def _keys(request, username):
    """[(ключ, лимит)] для логина и IP."""
    user_limit, ip_limit, _ = _limits()
    keys = [(_user_key(username), user_limit)]
    ip = _ip(request)
    if ip:
        keys.append((f"{KEY_PREFIX}:ip:{ip}", ip_limit))
    return keys


def _ttl(key, default):
    ttl = getattr(cache, "ttl", None)  # есть у django-redis; у LocMemCache — нет
    try:
        value = ttl(key) if ttl else None
    except Exception:
        value = None
    return value if isinstance(value, int) and value > 0 else default


def lockout_seconds(request, username) -> int:
    """Сколько секунд ещё заблокирован вход для этого логина/IP; 0 — не заблокирован."""
    if not username:
        return 0
    _, _, window = _limits()
    try:
        for key, limit in _keys(request, username):
            if int(cache.get(key) or 0) >= limit:
                return _ttl(key, window)
    except Exception:
        logger.exception("login throttle: кеш недоступен, проверка пропущена")
    return 0


def register_failure(request, username):
    _, _, window = _limits()
    try:
        for key, limit in _keys(request, username):
            cache.add(key, 0, window)  # окно отсчитывается от первой неудачи
            try:
                count = cache.incr(key)
            except ValueError:  # ключ истёк между add и incr
                cache.set(key, 1, window)
                count = 1
            if count == limit:
                logger.warning(
                    "login throttle: блокировка по %s на %s с, логин %r, IP %s",
                    "IP" if ":ip:" in key else "логину",
                    window,
                    str(username)[:150],
                    _ip(request) or "-",
                )
    except Exception:
        logger.exception("login throttle: кеш недоступен, попытка не учтена")


def reset_user(username):
    try:
        cache.delete(_user_key(username))
    except Exception:
        logger.exception("login throttle: кеш недоступен, счётчик не сброшен")


class LoginThrottleBackend:
    """Ставится перед ModelBackend; сам никого не аутентифицирует."""

    def authenticate(self, request, username=None, **kwargs):
        if username and lockout_seconds(request, username):
            raise PermissionDenied("слишком много неудачных попыток входа")
        return None

    def get_user(self, user_id):
        return None


def _on_login_failed(sender, credentials, request=None, **kwargs):
    username = (credentials or {}).get("username")
    if username:
        register_failure(request, username)


def _on_logged_in(sender, request, user, **kwargs):
    reset_user(user.get_username())


def connect_signals():
    user_login_failed.connect(_on_login_failed, dispatch_uid="access.login_throttle.failed")
    user_logged_in.connect(_on_logged_in, dispatch_uid="access.login_throttle.logged_in")
