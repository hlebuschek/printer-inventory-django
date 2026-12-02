"""Начальные режимы PJL: Kyocera — сверка + запасной опрос, HP и Xerox — только собирать счётчик."""

from django.db import migrations
from django.db.models import Q

CHECK_Q = Q(name__icontains="kyocera")
COLLECT_Q = Q(name__icontains="hewlett") | Q(name__iexact="hp") | Q(name__istartswith="hp ") | Q(name__icontains="xerox")


def forwards(apps, schema_editor):
    Manufacturer = apps.get_model("contracts", "Manufacturer")
    Manufacturer.objects.filter(CHECK_Q).update(pjl_mode="check")
    Manufacturer.objects.filter(COLLECT_Q).exclude(CHECK_Q).update(pjl_mode="collect")


class Migration(migrations.Migration):
    dependencies = [("contracts", "0013_pjl_mode")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
