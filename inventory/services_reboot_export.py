"""Выгрузка принтеров с зависшим SNMP и истории перезагрузок в Excel."""

from io import BytesIO

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from printer_inventory.excel_safety import neutralize_formulas


def _naive(value):
    """Excel не умеет даты с часовым поясом — пишем местное время."""
    return timezone.localtime(value).replace(tzinfo=None) if value else None


def _yes_no(value):
    return "" if value is None else ("да" if value else "нет")


def _org(printer):
    return printer.organization.name if printer.organization_id else ""


HUNG_COLUMNS = [
    ("IP", 15, lambda h: h.printer.ip_address),
    ("Серийный номер", 20, lambda h: h.printer.serial_number),
    ("Модель", 32, lambda h: h.printer.model_display),
    ("Организация", 32, lambda h: _org(h.printer)),
    ("Состояние", 30, lambda h: h.get_state_display()),
    ("Пояснение", 50, lambda h: h.message),
    ("Можно перезагрузить", 50, lambda h: "; ".join(h.blockers) if h.blockers else "да"),
    ("Учётка", 16, lambda h: h.cred_label),
    ("Последний успешный опрос", 18, lambda h: _naive(h.last_success_at)),
    ("Последняя ошибка опроса", 50, lambda h: h.last_error),
    (
        "PJL: режим",
        14,
        lambda h: getattr(h, "pjl_mode_label", ""),
    ),
    (
        "PJL: счётчик",
        12,
        lambda h: h.pjl_ok.pjl_total if getattr(h, "pjl_ok", None) else None,
    ),
    (
        "PJL: снят",
        18,
        lambda h: _naive(h.pjl_ok.task_timestamp) if getattr(h, "pjl_ok", None) else None,
    ),
    ("PJL: панель", 40, lambda h: getattr(h, "pjl_panel", "")),
    ("PJL: почему не снять", 40, lambda h: getattr(h, "pjl_skip", "")),
    ("PJL: сверка с SNMP", 40, lambda h: h.pjl_trust["text"] if getattr(h, "pjl_trust", None) else ""),
    ("Веб отвечает", 10, lambda h: _yes_no(h.http_ok)),
    ("Веб: код ответа", 10, lambda h: h.http_code),
    ("Веб: заголовок или ошибка", 40, lambda h: h.http_note),
    ("Веб проверен", 18, lambda h: _naive(h.http_checked_at)),
    ("Обнаружен", 18, lambda h: _naive(h.detected_at)),
    ("Запланировал", 18, lambda h: h.scheduled_by.username if h.scheduled_by_id else ""),
    ("Последняя перезагрузка", 18, lambda h: _naive(h.last_reboot_at)),
    ("Перезагрузок без результата", 12, lambda h: h.failed_reboots),
    ("Восстановился", 18, lambda h: _naive(h.recovered_at)),
]

LOG_COLUMNS = [
    ("Время", 18, lambda r: _naive(r.started_at)),
    ("IP", 15, lambda r: r.printer.ip_address),
    ("Серийный номер", 20, lambda r: r.printer.serial_number),
    ("Модель", 32, lambda r: r.printer.model_display),
    ("Организация", 32, lambda r: _org(r.printer)),
    ("Запуск", 16, lambda r: r.get_trigger_display()),
    ("Кто", 16, lambda r: r.user.username if r.user_id else ""),
    ("Результат", 30, lambda r: r.get_result_display()),
    ("Пояснение", 50, lambda r: r.message),
    ("Помогло", 9, lambda r: _yes_no(r.recovered)),
    ("Проверено", 18, lambda r: _naive(r.verified_at)),
]


def to_xlsx(rows, columns, title) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append([name for name, _, _ in columns])
    fill = PatternFill("solid", fgColor="DDEBF7")
    for idx, (_, width, _) in enumerate(columns, 1):
        cell = ws.cell(row=1, column=idx)
        cell.font = Font(bold=True)
        cell.fill = fill
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(idx)].width = width
    for row in rows:
        ws.append([fn(row) for _, _, fn in columns])
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if hasattr(cell.value, "year"):
                cell.number_format = "DD.MM.YYYY HH:MM"
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    buf = BytesIO()
    neutralize_formulas(wb)
    wb.save(buf)
    return buf.getvalue()
