"""
Только чтение. Расхождения SNMP и PJL (порт 9100) за последние часы: на сколько PJL больше SNMP
и совпадает ли разница с числом листов A3 (гипотеза: PJL считает A3 за 2 страницы).

Запуск на сервере:  python manage.py shell < scripts/diag_pjl_mismatch.py
Часы и модель можно поменять ниже.
"""

import re
from datetime import timedelta

from django.utils import timezone

from inventory.models import DataSource, InventoryTask, PageCounter

HOURS = 24
MODEL_SUBSTR = ""  # например "1801"; пусто — все модели

since = timezone.now() - timedelta(hours=HOURS)
tasks = (
    InventoryTask.objects.filter(task_timestamp__gte=since, pjl_total__isnull=False)
    .exclude(data_source=DataSource.PJL)
    .select_related("printer__device_model__manufacturer")
    .order_by("printer_id", "-task_timestamp")
)
if MODEL_SUBSTR:
    tasks = tasks.filter(printer__device_model__name__icontains=MODEL_SUBSTR)

seen = set()
rows = []
for t in tasks:
    if t.printer_id in seen:
        continue  # одна, самая свежая задача на принтер
    seen.add(t.printer_id)
    if t.status == "SUCCESS":
        c = PageCounter.objects.filter(task=t).first()
        snmp_total = c.total_pages if c else None
    else:
        # отклонённая сверкой: счётчиков нет, SNMP-итог берём из текста ошибки
        m = re.search(r"Общий счётчик по SNMP (\d+)", t.error_message or "")
        snmp_total = int(m.group(1)) if m else None
        c = None
    # A4/A3 — из этой задачи или последнего успешного опроса
    last = (
        c
        or PageCounter.objects.filter(task__printer_id=t.printer_id, task__status="SUCCESS")
        .exclude(task__data_source=DataSource.PJL)
        .order_by("-task__task_timestamp")
        .first()
    )
    a4 = (last.bw_a4 or 0) + (last.color_a4 or 0) if last else None
    a3 = (last.bw_a3 or 0) + (last.color_a3 or 0) if last else None
    diff = t.pjl_total - snmp_total if snmp_total is not None else None
    rows.append(
        (
            str(t.printer.device_model) if t.printer.device_model else "-",
            t.printer.ip_address,
            t.status,
            snmp_total,
            t.pjl_total,
            diff,
            a4,
            a3,
            (t.pjl_total - (a4 + 2 * a3)) if a4 is not None else None,
        )
    )

hdr = ("модель", "ip", "статус", "SNMP total", "PJL", "PJL-SNMP", "A4", "A3", "PJL-(A4+2*A3)")
print(";".join(hdr))
for r in sorted(rows, key=lambda r: (abs(r[5] or 0) <= 50, r[0])):
    print(";".join("" if v is None else str(v) for v in r))
bad = [r for r in rows if r[5] is not None and abs(r[5]) > 50]
print(f"\nпринтеров с PJL за {HOURS} ч: {len(rows)}, расходятся больше 50 стр.: {len(bad)}")
for model in sorted({r[0] for r in bad}):
    ok_a3 = sum(1 for r in bad if r[0] == model and r[8] is not None and abs(r[8]) <= 50)
    n = sum(1 for r in bad if r[0] == model)
    print(f"  {model}: {n} расходятся, из них PJL = A4 + 2*A3 (±50) у {ok_a3}")
