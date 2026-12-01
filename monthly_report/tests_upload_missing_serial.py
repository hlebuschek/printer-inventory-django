"""Загрузка Excel: строки без серийного номера отклоняют файл (как и прочие проверки по договорам)."""

import io
from datetime import date

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from inventory.models import Organization
from monthly_report.forms import ContractDeviceMismatchError, ExcelUploadForm
from monthly_report.models import MonthlyReport

HEADER = [
    "№ п/п",
    "Организация",
    "Филиал",
    "Город",
    "Адрес",
    "Модель и наименование оборудования",
    "Серийный номер оборудования",
    "Инв номер",
    "A4 ч/б начало",
    "A4 ч/б конец",
]


def _xlsx(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(HEADER)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return SimpleUploadedFile("r.xlsx", buf.getvalue())


class UploadMissingSerialTests(TestCase):
    def setUp(self):
        Organization.objects.create(name="Org One")

    def _form(self, rows):
        form = ExcelUploadForm(data={"month": "2026-12-01"}, files={"excel_file": _xlsx(rows)})
        self.assertTrue(form.is_valid(), form.errors)
        return form

    def test_row_without_serial_rejects_file(self):
        form = self._form([[1608, "Org One", "Ф", "Город", "ул. 1", "Xerox B210", "", "отсутствует", 17765, 18402]])
        with self.assertRaises(ContractDeviceMismatchError) as cm:
            form.process_data()
        self.assertEqual(
            cm.exception.missing_serial,
            [
                {
                    "order_number": 1608,
                    "organization": "Org One",
                    "equipment_model": "Xerox B210",
                    "inventory_number": "отсутствует",
                    "address": "ул. 1",
                }
            ],
        )
        self.assertFalse(MonthlyReport.objects.filter(month=date(2026, 12, 1)).exists())

    def test_missing_serial_reported_together_with_contract_check(self):
        form = self._form(
            [
                [1, "Org One", "Ф", "Город", "ул. 1", "HP LaserJet 1020", "SN-NOT-IN-CONTRACT", "отсутствует", 1, 2],
                [2, "Org One", "Ф", "Город", "ул. 2", "Xerox B210", "", "", 5, 9],
            ]
        )
        with self.assertRaises(ContractDeviceMismatchError) as cm:
            form.process_data()
        self.assertEqual([m["serial_number"] for m in cm.exception.missing], ["SN-NOT-IN-CONTRACT"])
        self.assertEqual([m["order_number"] for m in cm.exception.missing_serial], [2])
