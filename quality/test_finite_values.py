"""Non-finite assay values must never produce a passing verdict."""
from django.test import SimpleTestCase

from quality import services, workflow


class FiniteValueTests(SimpleTestCase):
    def test_non_finite_measurements_never_pass(self):
        for value in ("NaN", "Infinity", "-Infinity", "sNaN"):
            with self.subTest(value=value):
                self.assertIsNone(services.parse_number(value))
                self.assertNotEqual(services.limit_verdict({"min": "60"}, value), "pass")
                self.assertIsNone(workflow.to_decimal(value))

    def test_invalid_limit_cannot_pass(self):
        for value in ("NaN", "Infinity", "sNaN"):
            with self.subTest(value=value):
                self.assertNotEqual(services.limit_verdict({"max": value}, "10"), "pass")
