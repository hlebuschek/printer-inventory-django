import os
import platform
import sys
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv
from kombu import Exchange, Queue

from celery.schedules import crontab

load_dotenv()

# ──────────────────────────────────────────────────────────────────────────────
# БАЗА
# ──────────────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.getenv("SECRET_KEY", "REPLACE_ME_WITH_SECURE_KEY")
DEBUG = os.getenv("DEBUG", "False").strip().lower() == "true"

if not DEBUG and SECRET_KEY == "REPLACE_ME_WITH_SECURE_KEY":
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(
        "SECRET_KEY must be set via environment variable in production! "
        'Generate one with: python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"'
    )

# Определяем окружение (production использует HTTPS)
USE_HTTPS = os.getenv("USE_HTTPS", "False").strip().lower() == "true"

ALLOWED_HOSTS = [h.strip() for h in os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]
# Прокси, которым верим в X-Forwarded-For (IP клиента в журналах аудита). По умолчанию — nginx на этом же хосте;
# в Docker nginx — отдельный контейнер: задайте его адрес.
TRUSTED_PROXY_IPS = [h.strip() for h in os.getenv("TRUSTED_PROXY_IPS", "127.0.0.1,::1").split(",") if h.strip()]

# CSRF настройки (из переменных окружения)
CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CSRF_TRUSTED_ORIGINS", "http://localhost:8000,https://localhost:8000").split(",")
    if origin.strip()
]

# Настройки для HTTPS (только для production)
if USE_HTTPS:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True  # Только через HTTPS
    CSRF_COOKIE_SECURE = True  # Только через HTTPS
    CSRF_COOKIE_HTTPONLY = False  # Должно быть False для работы с JavaScript
    SESSION_COOKIE_HTTPONLY = True
    # Для Safari/Firefox при разных доменах Django и Keycloak в production
    # SameSite=None требует Secure=True (HTTPS)
    SESSION_COOKIE_SAMESITE = "None"  # Разрешает cookies при cross-site редиректах
    CSRF_COOKIE_SAMESITE = "None"
else:
    # Для development (HTTP)
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False
    CSRF_COOKIE_HTTPONLY = False
    SESSION_COOKIE_HTTPONLY = True
    # В development используем 'Lax' т.к. 'None' требует HTTPS
    SESSION_COOKIE_SAMESITE = "Lax"
    CSRF_COOKIE_SAMESITE = "Lax"

CSRF_FAILURE_VIEW = "printer_inventory.errors.custom_csrf_failure"

# Базовые URL / Keycloak
BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")
KEYCLOAK_SERVER_URL = os.getenv("KEYCLOAK_SERVER_URL", "http://localhost:8080")
KEYCLOAK_REALM = os.getenv("KEYCLOAK_REALM", "printer-inventory")

# ──────────────────────────────────────────────────────────────────────────────
# REDIS (общая часть)
# ──────────────────────────────────────────────────────────────────────────────
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("REDIS_DB", "0"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD", "")


def _build_redis_url(host: str, port: int, db: int = 0, password: str | None = None) -> str:
    if password:
        return f"redis://:{quote(password)}@{host}:{port}/{db}"
    return f"redis://{host}:{port}/{db}"


REDIS_URL = _build_redis_url(REDIS_HOST, REDIS_PORT, 0, REDIS_PASSWORD or None)
REDIS_CHANNEL_URL = _build_redis_url(REDIS_HOST, REDIS_PORT, REDIS_DB, REDIS_PASSWORD or None)

# ──────────────────────────────────────────────────────────────────────────────
# APPS / MIDDLEWARE
# ──────────────────────────────────────────────────────────────────────────────
INSTALLED_APPS = [
    # Django
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party
    "channels",
    "mozilla_django_oidc",
    # REST Framework
    "rest_framework",
    "drf_spectacular",
    # Project
    "inventory.apps.InventoryConfig",
    "contracts",
    "access",
    "monthly_report.apps.MonthlyReportConfig",
    "integrations.apps.IntegrationsConfig",
    "dashboard.apps.DashboardConfig",
    "supplies_report.apps.SuppliesReportConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # WhiteNoise нужен всегда при использовании Daphne/ASGI, т.к. они не обслуживают статику
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "printer_inventory.middleware.SecurityHeadersMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "printer_inventory.middleware.AjaxSessionRefreshMiddleware",
    "mozilla_django_oidc.middleware.SessionRefresh",
    "access.middleware.AppAccessMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

AUTHENTICATION_BACKENDS = [
    "printer_inventory.auth_backends.CustomOIDCAuthenticationBackend",
    # До ModelBackend: отказ без проверки пароля, если логин/IP заблокированы за перебор (access/login_throttle.py).
    # Не первым: первый бэкенд берут force_login/login() по умолчанию, а этот пользователей не возвращает.
    "access.login_throttle.LoginThrottleBackend",
    "django.contrib.auth.backends.ModelBackend",
]

# Локальный вход по паролю: после LOGIN_FAILURE_LIMIT неудач для логина (LOGIN_IP_FAILURE_LIMIT — для IP)
# вход блокируется до конца окна LOGIN_LOCKOUT_SECONDS, отсчитанного от первой неудачи
LOGIN_FAILURE_LIMIT = int(os.getenv("LOGIN_FAILURE_LIMIT", "5"))
LOGIN_IP_FAILURE_LIMIT = int(os.getenv("LOGIN_IP_FAILURE_LIMIT", "20"))
LOGIN_LOCKOUT_SECONDS = int(os.getenv("LOGIN_LOCKOUT_SECONDS", "900"))

# ──────────────────────────────────────────────────────────────────────────────
# REST FRAMEWORK & API DOCUMENTATION
# ──────────────────────────────────────────────────────────────────────────────
# Проверяем наличие drf-spectacular для условного добавления настроек
try:
    import drf_spectacular  # noqa

    DRF_SPECTACULAR_AVAILABLE = True
except ImportError:
    DRF_SPECTACULAR_AVAILABLE = False

if DRF_SPECTACULAR_AVAILABLE:
    REST_FRAMEWORK = {
        "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
        "DEFAULT_AUTHENTICATION_CLASSES": [
            "rest_framework.authentication.SessionAuthentication",
        ],
        "DEFAULT_PERMISSION_CLASSES": [
            "rest_framework.permissions.IsAuthenticated",
        ],
        "DEFAULT_RENDERER_CLASSES": [
            "rest_framework.renderers.JSONRenderer",
        ],
        "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
        "PAGE_SIZE": 100,
    }

    SPECTACULAR_SETTINGS = {
        "TITLE": "Printer Inventory API",
        "DESCRIPTION": "API для управления инвентаризацией принтеров, отчётами и интеграциями",
        "VERSION": "1.0.0",
        "SERVE_INCLUDE_SCHEMA": False,
        "COMPONENT_SPLIT_REQUEST": True,
        "SCHEMA_PATH_PREFIX": "/api",
        "SCHEMA_HINTS": False,
        "TAGS": [
            {
                "name": "inventory",
                "description": "Опрос принтеров, SNMP, Web-парсинг",
            },
            {
                "name": "printers",
                "description": "Управление принтерами",
            },
            {
                "name": "contracts",
                "description": "Договоры и устройства",
            },
            {
                "name": "monthly_report",
                "description": "Ежемесячные отчёты",
            },
            {
                "name": "integrations",
                "description": "Интеграции с GLPI, Okdesk",
            },
            {
                "name": "dashboard",
                "description": "Статистика и метрики",
            },
            {
                "name": "system",
                "description": "Системное состояние и health check",
            },
        ],
    }
else:
    REST_FRAMEWORK = {
        "DEFAULT_AUTHENTICATION_CLASSES": [
            "rest_framework.authentication.SessionAuthentication",
        ],
        "DEFAULT_PERMISSION_CLASSES": [
            "rest_framework.permissions.IsAuthenticated",
        ],
        "DEFAULT_RENDERER_CLASSES": [
            "rest_framework.renderers.JSONRenderer",
        ],
        "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
        "PAGE_SIZE": 100,
    }

ROOT_URLCONF = "printer_inventory.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "printer_inventory.wsgi.application"
ASGI_APPLICATION = "printer_inventory.asgi.application"

# ──────────────────────────────────────────────────────────────────────────────
# CHANNELS / REDIS (без ключа "password" в CONFIG!)
# ──────────────────────────────────────────────────────────────────────────────
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            # socket_timeout обязан быть больше channels_redis brpop_timeout (5 c):
            # redis-py 8 ввёл дефолт socket_timeout=5 и обрывает блокирующий
            # BZPOPMIN ровно на этом же таймауте, ломая WebSocket-соединения.
            "hosts": [{"address": REDIS_CHANNEL_URL, "socket_timeout": 30}],
            "capacity": 1500,
            "expiry": 60,
        },
    },
}

# Фоллбэк на InMemory, если Redis недоступен.
# redis-py 8 по умолчанию ретраит и ждёт ответ socket_timeout=5с — без явных
# таймаутов и retry=0 каждый такой ping при недоступном Redis висит ~10 секунд.
try:
    import redis as _redis_check  # noqa
    from redis.backoff import NoBackoff as _NoBackoff
    from redis.retry import Retry as _Retry

    _rc = _redis_check.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=REDIS_DB,
        password=REDIS_PASSWORD or None,
        socket_connect_timeout=0.3,
        socket_timeout=0.3,
        retry=_Retry(_NoBackoff(), 0),
    )
    _rc.ping()
except Exception:
    CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

# ──────────────────────────────────────────────────────────────────────────────
# DATABASES
# ──────────────────────────────────────────────────────────────────────────────
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME", "printer_inventory"),
        "USER": os.getenv("DB_USER", "postgres"),
        "PASSWORD": os.getenv("DB_PASSWORD", ""),
        "HOST": os.getenv("DB_HOST", "localhost"),
        "PORT": os.getenv("DB_PORT", "5432"),
    }
}

# ──────────────────────────────────────────────────────────────────────────────
# CACHES (обязательно есть алиас 'sessions')
# ──────────────────────────────────────────────────────────────────────────────
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": _build_redis_url(REDIS_HOST, REDIS_PORT, REDIS_DB, REDIS_PASSWORD or None),
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "IGNORE_EXCEPTIONS": True,
            "CONNECTION_POOL_KWARGS": {"max_connections": 50, "retry_on_timeout": True},
            "SERIALIZER": "django_redis.serializers.json.JSONSerializer",
            "COMPRESSOR": "django_redis.compressors.zlib.ZlibCompressor",
        },
        "KEY_PREFIX": "printer_inventory",
        "VERSION": 1,
        "TIMEOUT": 60 * 15,
    },
    "sessions": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": _build_redis_url(REDIS_HOST, REDIS_PORT, REDIS_DB + 1, REDIS_PASSWORD or None),
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "IGNORE_EXCEPTIONS": True,
        },
        "KEY_PREFIX": "sessions",
        "TIMEOUT": 60 * 60 * 24 * 7,
    },
    "inventory": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": _build_redis_url(REDIS_HOST, REDIS_PORT, REDIS_DB + 2, REDIS_PASSWORD or None),
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "IGNORE_EXCEPTIONS": True,
        },
        "KEY_PREFIX": "inventory_cache",
        "TIMEOUT": 60 * 30,
    },
}

# Если Redis недоступен — фоллбэк на LocMemCache + БД-сессии,
# чтобы Django поднимался в dev-окружении без установленного Redis.
try:
    import redis as _redis_check_cache  # noqa
    from redis.backoff import NoBackoff as _NoBackoffCache
    from redis.retry import Retry as _RetryCache

    _rc_cache = _redis_check_cache.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        db=REDIS_DB,
        password=REDIS_PASSWORD or None,
        socket_connect_timeout=0.3,
        socket_timeout=0.3,
        retry=_RetryCache(_NoBackoffCache(), 0),
    )
    _rc_cache.ping()
    _redis_cache_available = True
except Exception:
    _redis_cache_available = False

if not _redis_cache_available:
    CACHES = {
        alias: {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"locmem-{alias}",
        }
        for alias in CACHES
    }

SESSION_ENGINE = (
    "django.contrib.sessions.backends.cache" if _redis_cache_available else "django.contrib.sessions.backends.db"
)
SESSION_CACHE_ALIAS = "sessions"
SESSION_COOKIE_AGE = 60 * 60 * 24 * 7
SESSION_SAVE_EVERY_REQUEST = True
SESSION_COOKIE_NAME = "printer_inventory_sessionid"  # Уникальное имя для избежания конфликтов
SESSION_COOKIE_DOMAIN = None  # Позволяет работать на localhost и 127.0.0.1
CSRF_COOKIE_DOMAIN = None  # Позволяет работать на localhost и 127.0.0.1
# Примечание: SESSION_COOKIE_SAMESITE и CSRF_COOKIE_SAMESITE настроены выше в блоке USE_HTTPS

# ──────────────────────────────────────────────────────────────────────────────
# EMAIL (SMTP)
# ──────────────────────────────────────────────────────────────────────────────
# По умолчанию — console-backend (письма выводятся в консоль воркера, не уходят).
# Для прод-отправки задать EMAIL_HOST и EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend"
# через переменные окружения.
EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "25"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "False").strip().lower() == "true"
EMAIL_USE_SSL = os.getenv("EMAIL_USE_SSL", "False").strip().lower() == "true"
EMAIL_TIMEOUT = int(os.getenv("EMAIL_TIMEOUT", "20"))
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "noreply@localhost")

# Главный флаг автоотправки расходников. Если False — beat-entry ниже
# не добавляется и dispatch не запускается, даже если на группе включено
# auto_send_enabled. На прод включается отдельно после согласования.
SUPPLIES_REPORT_AUTOSEND_ENABLED = os.getenv("SUPPLIES_REPORT_AUTOSEND_ENABLED", "False").strip().lower() == "true"

# ──────────────────────────────────────────────────────────────────────────────
# CELERY
# ──────────────────────────────────────────────────────────────────────────────
CELERY_BROKER_URL = _build_redis_url(REDIS_HOST, REDIS_PORT, REDIS_DB + 3, REDIS_PASSWORD or None)
CELERY_RESULT_BACKEND = CELERY_BROKER_URL
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = os.getenv("CELERY_TIMEZONE", "Asia/Irkutsk")
CELERY_ENABLE_UTC = True

# Настройки очередей с приоритетами
CELERY_TASK_DEFAULT_QUEUE = "low_priority"

# Определяем exchanges
default_exchange = Exchange("default", type="direct")
priority_exchange = Exchange("priority", type="direct")

CELERY_TASK_ROUTES = {
    # Пользовательские задачи - высокий приоритет
    "inventory.tasks.run_inventory_task_priority": {"queue": "high_priority"},
    # Периодические задачи - низкий приоритет
    "inventory.tasks.run_inventory_task": {"queue": "low_priority"},
    # Демон
    "inventory.tasks.inventory_daemon_task": {"queue": "daemon"},
    # Сканирование сетей - своя очередь и свой воркер (start_workers.sh)
    "inventory.tasks.dispatch_due_network_scans": {"queue": "netscan"},
    "inventory.tasks.scan_network_chunk_task": {"queue": "netscan"},
    "inventory.tasks.check_network_glpi_task": {"queue": "netscan"},
    "inventory.tasks.push_network_glpi_task": {"queue": "netscan"},
    # Перезагрузка принтеров с зависшим SNMP - своя очередь и свой воркер (Selenium, по одному)
    "inventory.tasks.detect_hung_printers_task": {"queue": "printer_reboot"},
    "inventory.tasks.dispatch_night_reboots_task": {"queue": "printer_reboot"},
    "inventory.tasks.reboot_printer_task": {"queue": "printer_reboot"},
    "inventory.tasks.verify_reboot_task": {"queue": "printer_reboot"},
    # GLPI интеграция - высокий приоритет для быстрого тестирования после релиза
    "integrations.tasks.check_all_devices_in_glpi": {"queue": "high_priority"},
    "integrations.tasks.check_single_device_in_glpi": {"queue": "high_priority"},
    "integrations.tasks.export_monthly_report_to_glpi": {"queue": "high_priority"},
    # supplies_report
    "supplies_report.tasks.send_supplies_report_task": {"queue": "low_priority"},
    "supplies_report.tasks.dispatch_due_supplies_reports": {"queue": "low_priority"},
    # Интерактивный экспорт Okdesk - отдельная очередь, не конкурирует с опросом
    "integrations.tasks.build_okdesk_export_task": {"queue": "exports"},
    # Интерактивная выгрузка статистики дашборда - та же очередь exports
    "dashboard.tasks.build_statistics_export_task": {"queue": "exports"},
    # Проверка кандидатов на автоопрос в GLPI - несколько запросов на серийник
    "contracts.tasks.probe_autopoll_candidates_task": {"queue": "exports"},
    # Пробный опрос кандидата - netdiscovery молчащего IP тянется до полутора минут
    "contracts.tasks.verify_autopoll_candidate_task": {"queue": "exports"},
}

# settings.py

CELERY_BEAT_SCHEDULE = {
    "cleanup-queue-before-daemon": {
        "task": "inventory.tasks.cleanup_queue_if_needed",
        "schedule": crontab(minute=55),  # За 5 минут до daemon (XX:55)
        "options": {"queue": "daemon", "priority": 9},  # Высокий приоритет - должна выполниться до daemon
    },
    "inventory-daemon-every-hour": {
        "task": "inventory.tasks.inventory_daemon_task",
        "schedule": crontab(minute=0),  # Каждый час (XX:00)
        "options": {"queue": "daemon", "priority": 5},
    },
    "cleanup-old-data-daily": {
        "task": "inventory.tasks.cleanup_old_inventory_data",
        "schedule": crontab(hour=3, minute=0),  # 03:00 каждый день
        "options": {"queue": "low_priority", "priority": 1},
    },
    "auto-link-devices-daily": {
        "task": "contracts.tasks.auto_link_devices_task",
        "schedule": crontab(hour=4, minute=0),  # 04:00 каждый день
        "options": {"queue": "low_priority", "priority": 1},
    },
    "glpi-check-all-devices-daily": {
        "task": "integrations.tasks.check_all_devices_in_glpi",
        "schedule": crontab(hour=2, minute=0),  # 02:00 каждый день
        "options": {"queue": "high_priority", "priority": 5},  # Высокий приоритет для быстрого выполнения
    },
    "glpi-cross-check-daily": {
        "task": "integrations.tasks.cross_check_glpi_task",
        "schedule": crontab(hour=5, minute=0),  # 05:00 каждый день
        "options": {"queue": "low_priority", "priority": 1},
    },
    "okdesk-sync-issues": {
        "task": "integrations.tasks.sync_okdesk_issues",
        "schedule": crontab(hour="*/4", minute=30),  # Каждые 4 часа — быстрая (пропускает закрытые)
        "options": {"queue": "low_priority", "priority": 1},
    },
    "okdesk-full-sync-issues": {
        "task": "integrations.tasks.sync_okdesk_issues",
        "schedule": crontab(hour=3, minute=0),  # 03:00 — полная синхронизация (включая закрытые)
        "kwargs": {"full_sync": True},
        "options": {"queue": "low_priority", "priority": 1},
    },
    "okdesk-sync-comments": {
        "task": "integrations.tasks.sync_okdesk_comments",
        "schedule": crontab(hour="*/4", minute=45),  # Через 15 мин после issues sync
        "options": {"queue": "low_priority", "priority": 1},
    },
    "okdesk-sync-equipment": {
        "task": "integrations.tasks.sync_okdesk_equipment",
        "schedule": crontab(hour=3, minute=30),  # Раз в сутки, после полной синхронизации заявок (03:00)
        "options": {"queue": "low_priority", "priority": 1},
    },
    "netscan-dispatch-every-15-min": {
        "task": "inventory.tasks.dispatch_due_network_scans",
        "schedule": crontab(minute="*/15"),  # сам решает, каким сетям подошёл интервал
        "options": {"queue": "netscan"},
    },
    "printer-reboot-detect-hourly": {
        "task": "inventory.tasks.detect_hung_printers_task",
        "schedule": crontab(minute=45),  # после часового опроса (XX:00)
        "options": {"queue": "printer_reboot"},
    },
    "printer-reboot-night-dispatch": {
        # окно проверяет сама задача (REBOOT_WINDOW_START..END), здесь — с запасом по часам
        "task": "inventory.tasks.dispatch_night_reboots_task",
        "schedule": crontab(minute="*/10"),
        "options": {"queue": "printer_reboot"},
    },
    "cleanup-old-glpi-syncs-weekly": {
        "task": "integrations.tasks.cleanup_old_glpi_syncs",
        "schedule": crontab(hour=4, minute=30, day_of_week=0),  # Воскресенье 04:30
        "kwargs": {"days_to_keep": 90},  # Храним 90 дней истории
        "options": {"queue": "low_priority", "priority": 1},
    },
}

# Автоотправка отчётов по расходникам — отдельным флагом, чтобы можно было
# включить только в проде после настройки SMTP.
if SUPPLIES_REPORT_AUTOSEND_ENABLED:
    CELERY_BEAT_SCHEDULE["dispatch-supplies-reports-every-minute"] = {
        "task": "supplies_report.tasks.dispatch_due_supplies_reports",
        "schedule": crontab(minute="*"),
        "options": {"queue": "low_priority", "priority": 3},
    }

# ===== ОПРЕДЕЛЕНИЕ ОЧЕРЕДЕЙ =====
CELERY_TASK_QUEUES = (
    # Высокий приоритет - для пользовательских запросов
    Queue("high_priority", exchange=priority_exchange, routing_key="high", queue_arguments={"x-max-priority": 10}),
    # Низкий приоритет - для периодических задач
    Queue("low_priority", exchange=default_exchange, routing_key="low", queue_arguments={"x-max-priority": 10}),
    # Отдельная очередь для демона
    Queue("daemon", exchange=default_exchange, routing_key="daemon"),
    # Отдельная очередь для интерактивных экспортов (Excel и т.п.),
    # чтобы они не ждали за бэклогом массового опроса в low_priority.
    Queue("exports", exchange=default_exchange, routing_key="exports"),
    # Сканирование сетей glpi-netdiscovery — отдельно от опроса, чтобы результат был сразу
    Queue("netscan", exchange=default_exchange, routing_key="netscan"),
    # Перезагрузка принтеров с зависшим SNMP (Selenium) — свой воркер на 1 процесс
    Queue("printer_reboot", exchange=default_exchange, routing_key="printer_reboot"),
)

CELERY_TASK_ANNOTATIONS = {
    "inventory.tasks.run_inventory_task_priority": {
        "rate_limit": "30/m",  # Максимум 30 пользовательских запросов в минуту
        "time_limit": 300,  # 5 минут максимум
    },
    "inventory.tasks.run_inventory_task": {
        "rate_limit": "100/m",  # 100 фоновых задач в минуту
        "time_limit": 600,  # 10 минут максимум
    },
}
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_WORKER_MAX_TASKS_PER_CHILD = 100
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True

# ──────────────────────────────────────────────────────────────────────────────
# I18N / STATIC
# ──────────────────────────────────────────────────────────────────────────────
AUTH_PASSWORD_VALIDATORS = []
LANGUAGE_CODE = "ru"
TIME_ZONE = os.getenv("TIME_ZONE", "Asia/Irkutsk")
USE_I18N = True
USE_L10N = True
USE_TZ = True

# Папка со статикой в исходниках
STATICFILES_DIRS = [
    BASE_DIR / "static",
]

# Куда собирать для production
STATIC_ROOT = BASE_DIR / "staticfiles"

STATIC_URL = "/static/"

# Загружаемые файлы (PDF приёмки и т.п.). Наружу MEDIA_URL не публикуется:
# файлы отдаются через авторизованные view, а не напрямую веб-сервером.
MEDIA_ROOT = BASE_DIR / "media"
MEDIA_URL = "/media/"

# Static files finders
STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]

# Хэши в именах файлов: после апгрейда браузеры сами подтягивают новую статику
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# Тесты гоняются без collectstatic — манифеста нет, {% static %} падал бы
# с "Missing staticfiles manifest entry", поэтому обычный storage
if "test" in sys.argv:
    STORAGES["staticfiles"]["BACKEND"] = "django.contrib.staticfiles.storage.StaticFilesStorage"

DATA_UPLOAD_MAX_NUMBER_FIELDS = 8000

# ──────────────────────────────────────────────────────────────────────────────
# LOGGING (оптимизированное для Celery)
# ──────────────────────────────────────────────────────────────────────────────
LOGS_DIR = BASE_DIR / "logs"
LOGS_DIR.mkdir(exist_ok=True)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {process:d} {thread:d} {message}",
            "style": "{",
        },
        "simple": {
            "format": "{levelname} {message}",
            "style": "{",
        },
        "celery_compact": {
            "format": "{asctime} [{levelname}] {message}",
            "style": "{",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "filters": {
        "require_debug_false": {
            "()": "django.utils.log.RequireDebugFalse",
        },
        "require_debug_true": {
            "()": "django.utils.log.RequireDebugTrue",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "simple",
            "level": "INFO",  # INFO и выше в консоль (для отладки)
        },
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOGS_DIR / "django.log",
            "formatter": "verbose",
            "maxBytes": 10 * 1024 * 1024,  # 10 MB
            "backupCount": 3,
            "level": "INFO",
        },
        "error_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOGS_DIR / "errors.log",
            "formatter": "verbose",
            "maxBytes": 10 * 1024 * 1024,  # 10 MB
            "backupCount": 5,
            "level": "ERROR",
        },
        "redis_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOGS_DIR / "redis.log",
            "formatter": "verbose",
            "maxBytes": 5 * 1024 * 1024,  # 5 MB
            "backupCount": 2,
            "level": "WARNING",  # Только WARNING и выше
        },
        "celery_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOGS_DIR / "celery.log",
            "formatter": "celery_compact",
            "maxBytes": 20 * 1024 * 1024,  # 20 MB
            "backupCount": 3,
            "level": "WARNING",  # ВАЖНО: только WARNING и выше
        },
        "celery_errors": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": LOGS_DIR / "celery_errors.log",
            "formatter": "verbose",
            "maxBytes": 10 * 1024 * 1024,  # 10 MB
            "backupCount": 3,
            "level": "ERROR",
        },
    },
    "loggers": {
        "django": {
            "handlers": ["console", "file"],
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["error_file"],
            "level": "ERROR",
            "propagate": False,
        },
        "printer_inventory": {
            "handlers": ["console", "file"],
            "level": "INFO",
            "propagate": False,
        },
        "inventory": {
            "handlers": ["console", "file"],
            "level": "INFO",
            "propagate": False,
        },
        "redis": {
            "handlers": ["redis_file"],
            "level": "WARNING",  # Только WARNING и выше
            "propagate": False,
        },
        # ===== ОПТИМИЗИРОВАННЫЕ НАСТРОЙКИ CELERY =====
        "celery": {
            "handlers": ["celery_file", "celery_errors"],
            "level": "WARNING",  # Только WARNING и выше
            "propagate": False,
        },
        "celery.worker": {
            "handlers": ["celery_file", "celery_errors"],
            "level": "WARNING",
            "propagate": False,
        },
        "celery.task": {
            "handlers": ["celery_file", "celery_errors"],
            "level": "WARNING",
            "propagate": False,
        },
        "celery.beat": {
            "handlers": ["celery_file", "celery_errors"],
            "level": "WARNING",
            "propagate": False,
        },
        "inventory.tasks": {
            "handlers": ["celery_file", "celery_errors"],
            "level": "WARNING",  # Логируем только проблемы
            "propagate": False,
        },
        "integrations": {
            "handlers": ["console", "file"],
            "level": "WARNING",  # Только WARNING и выше (меньше "шума")
            "propagate": False,
        },
    },
}

# ──────────────────────────────────────────────────────────────────────────────
# OIDC / KEYCLOAK
# ──────────────────────────────────────────────────────────────────────────────
OIDC_RP_CLIENT_ID = os.getenv("OIDC_CLIENT_ID", "")
OIDC_RP_CLIENT_SECRET = os.getenv("OIDC_CLIENT_SECRET", "")
OIDC_OP_AUTHORIZATION_ENDPOINT = f"{KEYCLOAK_SERVER_URL}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/auth"
OIDC_OP_TOKEN_ENDPOINT = f"{KEYCLOAK_SERVER_URL}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/token"
OIDC_OP_USER_ENDPOINT = f"{KEYCLOAK_SERVER_URL}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/userinfo"
OIDC_OP_JWKS_ENDPOINT = f"{KEYCLOAK_SERVER_URL}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/certs"

OIDC_RP_SIGN_ALGO = "RS256"
OIDC_RP_SCOPES = "openid profile email roles"
OIDC_RENEW_ID_TOKEN_EXPIRY_SECONDS = 15 * 60
OIDC_TOKEN_USE_BASIC_AUTH = False
OIDC_DEFAULT_GROUPS = ["Наблюдатель"]
OIDC_EXEMPT_URLS = ["/api/reauth-complete/", "/api/heartbeat/"]

# Сохранение токенов в сессии (важно для Safari/Firefox)
OIDC_STORE_ID_TOKEN = True
OIDC_STORE_ACCESS_TOKEN = True
OIDC_USE_NONCE = True
OIDC_CREATE_USER = True

# Отключение проверки SSL для development (может понадобиться для локального Keycloak)
OIDC_VERIFY_SSL = os.getenv("OIDC_VERIFY_SSL", "True").strip().lower() == "true"

OIDC_RP_POST_LOGOUT_REDIRECT_URI = f"{BASE_URL}/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/accounts/login/"
LOGIN_URL = "/accounts/login/"

# ──────────────────────────────────────────────────────────────────────────────
# СКАНИРОВАНИЕ СЕТЕЙ (inventory/services_netscan.py)
# ──────────────────────────────────────────────────────────────────────────────
NETSCAN_CHUNK_PREFIX = int(os.getenv("NETSCAN_CHUNK_PREFIX", "26"))  # кусок на одну задачу: /26 = 64 адреса
NETSCAN_THREADS = int(os.getenv("NETSCAN_THREADS", "20"))  # --threads glpi-netdiscovery
NETSCAN_SNMP_TIMEOUT = int(os.getenv("NETSCAN_SNMP_TIMEOUT", "1"))  # --timeout, сек
NETSCAN_CHUNK_TIMEOUT = int(os.getenv("NETSCAN_CHUNK_TIMEOUT", "600"))  # убить netdiscovery, если кусок висит
NETSCAN_MISSING_AFTER = int(os.getenv("NETSCAN_MISSING_AFTER", "3"))  # «не отвечает» после N сканов подряд
NETSCAN_MAX_HOSTS = int(os.getenv("NETSCAN_MAX_HOSTS", "65536"))  # больше /16 не даём завести
NETSCAN_DUPLICATE_DAYS = int(os.getenv("NETSCAN_DUPLICATE_DAYS", "3"))  # окно поиска одинаковых серийников в др. сетях
NETSCAN_GLPI_BATCH = int(os.getenv("NETSCAN_GLPI_BATCH", "40"))  # устройств на одну задачу сверки с GLPI
NETSCAN_GLPI_PUSH_BATCH = int(os.getenv("NETSCAN_GLPI_PUSH_BATCH", "10"))  # устройств на задачу постановки в GLPI
# Перед переносом прежнего диапазона GLPI опросить его адрес вживую (не занят ли другим устройством)
NETSCAN_GLPI_PUSH_LIVE_CHECK = os.getenv("NETSCAN_GLPI_PUSH_LIVE_CHECK", "True").strip().lower() == "true"

# ──────────────────────────────────────────────────────────────────────────────
# ПЕРЕЗАГРУЗКА ПРИНТЕРОВ С ЗАВИСШИМ SNMP (inventory/services_reboot.py)
# ──────────────────────────────────────────────────────────────────────────────
REBOOT_HUNG_HOURS = int(os.getenv("REBOOT_HUNG_HOURS", "24"))  # ни одного ответа по SNMP за столько часов
REBOOT_WINDOW_START = int(os.getenv("REBOOT_WINDOW_START", "1"))  # ночное окно, час по времени сервера
REBOOT_WINDOW_END = int(os.getenv("REBOOT_WINDOW_END", "5"))  # до этого часа (не включая)
REBOOT_MAX_PER_NIGHT = int(os.getenv("REBOOT_MAX_PER_NIGHT", "50"))
REBOOT_MIN_INTERVAL_HOURS = int(os.getenv("REBOOT_MIN_INTERVAL_HOURS", "72"))  # не чаще раза в 3 суток на принтер
REBOOT_MAX_FAILED = int(os.getenv("REBOOT_MAX_FAILED", "2"))  # столько раз не помогло — больше не планируем
REBOOT_VERIFY_EXTRA_MINUTES = int(os.getenv("REBOOT_VERIFY_EXTRA_MINUTES", "6"))  # запас на опрос после загрузки
# Если «зависли» больше этой доли опрошенных — это сбой опроса у нас, состояния не трогаем
REBOOT_MASS_FAILURE_SHARE = float(os.getenv("REBOOT_MASS_FAILURE_SHARE", "0.3"))

APP_ACCESS_RULES = {
    "inventory": "inventory.access_inventory_app",
    "contracts": "contracts.access_contracts_app",
}


# ──────────────────────────────────────────────────────────────────────────────
# GLPI — КРОССПЛАТФОРМЕННО
# ──────────────────────────────────────────────────────────────────────────────
def _get_default_glpi_path() -> str:
    """
    Возвращает каталог, где лежат glpi-netinventory / glpi-netdiscovery.
    """
    sysname = platform.system().lower()

    if sysname == "windows":
        candidates = [
            r"C:\Program Files\GLPI-Agent",
            r"C:\Program Files (x86)\GLPI-Agent",
            r"C:\GLPI-Agent",
        ]
        for p in candidates:
            if os.path.isdir(p):
                return p
        return r"C:\Program Files\GLPI-Agent"

    if sysname == "linux":
        candidates = ["/usr/bin", "/usr/local/bin", "/opt/glpi-agent/bin", "/snap/bin"]
        for p in candidates:
            if os.path.exists(os.path.join(p, "glpi-netinventory")):
                return p
        return "/usr/bin"

    if sysname == "darwin":  # macOS
        candidates = [
            "/Applications/GLPI-Agent/bin",  # pkg
            "/Applications/GLPI-Agent.app/Contents/MacOS",  # внутри .app
            "/opt/homebrew/bin",  # Homebrew (ARM)
            "/usr/local/bin",  # Homebrew (Intel) / make install
            "/usr/bin",
        ]
        for p in candidates:
            if os.path.exists(os.path.join(p, "glpi-netinventory")):
                return p
        return "/Applications/GLPI-Agent/bin"

    raise RuntimeError(f"Неподдерживаемая ОС: {sysname}")


GLPI_PATH = os.getenv("GLPI_PATH", _get_default_glpi_path())
GLPI_PLATFORM = platform.system().lower()

if GLPI_PLATFORM in ("linux", "darwin"):
    GLPI_USER = os.getenv("GLPI_USER", "").strip()
    GLPI_USE_SUDO = os.getenv("GLPI_USE_SUDO", "False").strip().lower() == "true"
else:
    GLPI_USER = ""
    GLPI_USE_SUDO = False

HTTP_CHECK = os.getenv("HTTP_CHECK", "True").strip().lower() == "true"

# Опрос по PJL (порт 9100): режим задаётся у производителя / модели (pjl_mode в админке справочников),
# см. inventory/services_pjl.py. PJL_ENABLED=False — аварийно выключить для всех.
PJL_ENABLED = os.getenv("PJL_ENABLED", "True").strip().lower() == "true"
# Допустимое расхождение SNMP (A4+A3) и PJL, страниц: принтер мог печатать между двумя запросами
PJL_CROSSCHECK_TOLERANCE = int(os.getenv("PJL_CROSSCHECK_TOLERANCE", "50"))
# Сколько последних успешных SNMP-опросов подряд PJL должен совпасть с SNMP, чтобы ему доверять
# (отклонять SNMP по сверке и снимать счётчик по PJL, когда SNMP молчит)
PJL_TRUST_SAMPLES = int(os.getenv("PJL_TRUST_SAMPLES", "3"))
POLL_INTERVAL_MINUTES = int(os.getenv("POLL_INTERVAL_MINUTES", "60"))

# ═══════════════════════════════════════════════════════════════
# ЗАЩИТА ОТ АНОМАЛЬНЫХ СЧЕТЧИКОВ (Kyocera bug protection)
# ═══════════════════════════════════════════════════════════════
# Некоторые принтеры Kyocera иногда отдают завышенные счетчики
# Эти настройки определяют пороги для обнаружения аномалий

# Время между опросами для применения проверки аномалий (часы)
# Если последний опрос был в течение этого времени - применяем строгую проверку
ANOMALY_CHECK_TIME_WINDOW_HOURS = int(os.getenv("ANOMALY_CHECK_TIME_WINDOW_HOURS", "24"))

# Порог увеличения счетчика, считающийся аномальным (страниц)
# Если в течение ANOMALY_CHECK_TIME_WINDOW_HOURS счетчик вырос больше этого значения - отклоняем
ANOMALY_JUMP_THRESHOLD = int(os.getenv("ANOMALY_JUMP_THRESHOLD", "5000"))

# Период без опросов, после которого пропускаем проверку аномалий (дни)
# Если принтер не опрашивался дольше этого времени - считаем что он мог много печатать (например, по USB)
ANOMALY_SKIP_CHECK_DAYS = int(os.getenv("ANOMALY_SKIP_CHECK_DAYS", "30"))

# Автоблокировка ручного редактирования end-полей (дни)
# Если принтер успешно опрашивался в течение этого срока — end-поля заблокированы
AUTO_LOCK_FRESHNESS_DAYS = int(os.getenv("AUTO_LOCK_FRESHNESS_DAYS", "7"))

# ──────────────────────────────────────────────────────────────────────────────
# USB AGENT (PrinterCollector) — мастер-ключ для self-registration агентов
# ──────────────────────────────────────────────────────────────────────────────
USB_AGENT_REGISTRATION_KEY = os.getenv("USB_AGENT_REGISTRATION_KEY", "")

# Машинные REST-endpoints USB-агентов авторизуются Bearer-токеном (см.
# inventory.authentication.usb_agent_required) или публичны (health) и НЕ
# должны попадать под AppAccessMiddleware (который редиректит на /accounts/login/).
APP_ACCESS_EXEMPT_PREFIXES = (
    "/static/",
    "/media/",
    "/ws/",
    "/api/v1/inventory/usb-",
    "/api/v1/inventory/health/",
)

# Доп. диагностический флаг
REDIS_STATS_ENABLED = DEBUG

EDGEDRIVER_PATH = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
# ──────────────────────────────────────────────────────────────────────────────
# GLPI INTEGRATION
# ──────────────────────────────────────────────────────────────────────────────
# Настройки для интеграции с GLPI через REST API
GLPI_API_URL = os.getenv("GLPI_API_URL", "")  # Например: https://glpi.company.com/apirest.php
GLPI_APP_TOKEN = os.getenv("GLPI_APP_TOKEN", "")
GLPI_USER_TOKEN = os.getenv("GLPI_USER_TOKEN", "")

# Альтернативно можно использовать username/password:
GLPI_USERNAME = os.getenv("GLPI_USERNAME", "")
GLPI_PASSWORD = os.getenv("GLPI_PASSWORD", "")

# ID полей для поиска принтеров
GLPI_SERIAL_FIELD_ID = os.getenv("GLPI_SERIAL_FIELD_ID", "5")  # Стандартное поле serial
GLPI_LABEL_SERIAL_FIELD_ID = os.getenv("GLPI_LABEL_SERIAL_FIELD_ID", "")  # Кастомное поле "серийный номер на бирке"
GLPI_MAC_FIELD_ID = os.getenv("GLPI_MAC_FIELD_ID", "21")
# SNMP-учётки GLPI (id через запятую, порядок = rank) для диапазонов, которые создаёт постановка на опрос из «Сетей»
GLPI_NETSCAN_SNMP_CREDENTIALS = os.getenv(
    "GLPI_NETSCAN_SNMP_CREDENTIALS", "1,2"
)  # поле поиска «MAC-адрес» сетевого порта (сверка сетей)

# SSL сертификат для GLPI API
GLPI_VERIFY_SSL = os.getenv("GLPI_VERIFY_SSL", "True").strip().lower() == "true"

# Настройки для обновления поля "Заявлен в договоре"
GLPI_CONTRACT_FIELD_NAME = os.getenv("GLPI_CONTRACT_FIELD_NAME", "")  # Имя поля в PluginFields
GLPI_CONTRACT_RESOURCE_NAME = os.getenv("GLPI_CONTRACT_RESOURCE_NAME", "")  # Ресурс PluginFields

# Порог свежести данных GLPI для кросс-проверки (дни)
GLPI_FRESHNESS_DAYS = int(os.getenv("GLPI_FRESHNESS_DAYS", "7"))

# ===== Okdesk =====
# Конфигурация инстансов Okdesk (URL, системный токен, verify_ssl) хранится
# в БД: админка → Integrations → Okdesk instances (модель OkdeskInstance).
