"""
Группа «Перезагрузка принтеров» для прода, где deploy.sh не запускает bootstrap_roles.

Только добавляет: создаёт группу, если её нет, и дописывает права. Состав прав совпадает
с reboot_codes в access/management/commands/bootstrap_roles.py.
"""

from django.contrib.auth.management import create_permissions
from django.db import migrations

GROUP_NAME = "Перезагрузка принтеров"
CODENAMES = ["access_inventory_app", "manage_printer_reboot"]


def add_group(apps, schema_editor):
    # Права из Meta.permissions Django создаёт только в post_migrate — создаём явно
    app_config = apps.get_app_config("inventory")
    app_config.models_module = True
    create_permissions(app_config, apps=apps, verbosity=0)
    app_config.models_module = None

    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")

    group, _ = Group.objects.get_or_create(name=GROUP_NAME)
    perms = Permission.objects.filter(content_type__app_label="inventory", codename__in=CODENAMES)
    group.permissions.add(*perms)


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0031_printer_reboot"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    # Откат группу не удаляет: в ней уже могут быть пользователи
    operations = [migrations.RunPython(add_group, migrations.RunPython.noop)]
