from django.apps import AppConfig


class AccessConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "access"
    verbose_name = "Управление доступом"

    def ready(self):
        from .login_throttle import connect_signals

        connect_signals()
