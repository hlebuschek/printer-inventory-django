"""
prefetch_spec_caches: спецификации моделей и исключения по серийникам для месяца - двумя запросами,
а не запросом на каждую строку (после рестарта/сброса кэша страница месяца делала ~2.5 тыс. запросов).
Результат должен совпадать с get_spec_for_model_name / get_serial_override.
"""

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from monthly_report import specs
from monthly_report.models_modelspec import PrinterModelSpec, SerialEditOverride


class PrefetchSpecCachesTests(TestCase):
    def setUp(self):
        specs.clear_spec_cache()
        specs.clear_serial_override_cache()
        self.spec = PrinterModelSpec.objects.create(model_name="Kyocera ECOSYS M2040dn")
        self.override = SerialEditOverride.objects.create(serial_number="ABC123", allow_manual_edit=True)
        specs.clear_spec_cache()
        specs.clear_serial_override_cache()

    def tearDown(self):
        specs.clear_spec_cache()
        specs.clear_serial_override_cache()

    def test_prefetch_matches_lookup_without_per_row_queries(self):
        models = ["kyocera ecosys m2040dn", "Unknown Model"] * 50
        serials = ["abc123", "NOPE-1", "nope-2", ""] * 50

        with CaptureQueriesContext(connection) as queries:
            specs.prefetch_spec_caches(models, serials)
        self.assertEqual(len(queries), 2)

        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(specs.get_spec_for_model_name("KYOCERA ECOSYS M2040DN"), self.spec)
            self.assertEqual(specs.get_serial_override("ABC123 "), self.override)
            self.assertIsNone(specs.get_serial_override("nope-1"))
            self.assertIsNone(specs.get_serial_override("NOPE-2"))
        self.assertEqual(len(queries), 0)

    def test_missing_spec_not_cached(self):
        """Отсутствие спецификации не кэшируется, как и в get_spec_for_model_name: новая видна сразу."""
        specs.prefetch_spec_caches(["Unknown Model"], [])
        spec = PrinterModelSpec.objects.create(model_name="Unknown Model")
        self.assertEqual(specs.get_spec_for_model_name("Unknown Model"), spec)

    def test_non_ascii_keys_left_to_lookup(self):
        """Кириллицу регистр PostgreSQL (locale C) не сворачивает - такие ключи дочитывает get_* как раньше."""
        specs.prefetch_spec_caches([], ["АБВ-1"])
        self.assertNotIn("абв-1", specs.SERIAL_OVERRIDE_CACHE)
