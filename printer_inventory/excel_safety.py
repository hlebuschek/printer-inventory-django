"""Защита Excel-выгрузок от подстановки формул (CSV/formula injection)."""


def neutralize_formulas(wb):
    """
    Ячейки, которые openpyxl принял за формулы (строка начинается с «=»), сохраняются как текст.

    В выгрузки попадают строки с устройств и из внешних систем (SNMP-модель, серийник, заголовки заявок
    Okdesk); «=HYPERLINK(...)» оттуда не должна стать живой формулой у того, кто откроет файл.
    Своих формул в выгрузках нет — если понадобятся, добавлять их после этого вызова.
    """
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    return wb
