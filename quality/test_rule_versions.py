"""A rule version on every decision, and a settings history that the
database itself will not let anyone change (completes G5)."""
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.urls import reverse
from django.utils import timezone

from quality import rules
from quality.models import (
    AuditOutcome,
    QualityAuditEntry,
    QualityRuleVersion,
    QualitySetting,
    QualitySettingChange,
    SampleStatus,
)
from quality.test_access import QualityAccessBase

# The seeded rule version in force, and the one a settings change starts.
# Version 1 is the Release 1 seed; migration 0016 starts version 2.
CURRENT, NEXT = "2", "3"


class DecisionsKeepTheirRuleVersionTests(QualityAccessBase):
    def enter_result(self, user, value="97"):
        self.as_user(user)
        return self.client.patch(
            self.url("quality-sample-result", self.sample.pk, self.sample.results[0]["id"]), {"value": value}, format="json",
        )

    def test_result_verdict_and_review_store_the_version(self):
        self.request_test(laboratory=self.lab_one)
        response = self.enter_result(self.lab1)
        self.assertEqual(response.status_code, 200, response.content)
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.results[0]["rule_version"], CURRENT)
        self.assertEqual(self.sample.audit[-1]["rule_version"], CURRENT)

        self.as_user(self.operator)
        self.client.post(self.url("quality-sample-review", self.sample.pk), {"verdict": "pass"}, format="json")
        self.sample.refresh_from_db()
        by_action = {entry["action"]: entry for entry in self.sample.audit}
        self.assertEqual(by_action["reviewed"]["rule_version"], CURRENT)
        for action in ("sample.result", "sample.review"):
            entry = QualityAuditEntry.objects.get(action=action, outcome=AuditOutcome.SUCCESS)
            self.assertEqual(entry.rule_version, CURRENT, action)

    def test_a_decision_after_a_settings_change_uses_the_new_version(self):
        self.request_test(laboratory=self.lab_one)
        rules.change(
            QualitySetting.objects.get(pk="certificate_validity_days"), value=60,
            effective_from=timezone.now(), reason="Q&C letter", user=self.operator,
        )
        self.enter_result(self.lab1)
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.results[0]["rule_version"], NEXT)

    def test_a_pending_change_does_not_move_the_version_yet(self):
        rules.change(
            QualitySetting.objects.get(pk="certificate_validity_days"), value=60,
            effective_from=timezone.now() + timezone.timedelta(days=3), reason="Next quarter", user=self.operator,
        )
        self.request_test(laboratory=self.lab_one)
        self.enter_result(self.lab1)
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.results[0]["rule_version"], CURRENT)

    def test_manual_rejection_and_revocation_store_the_version(self):
        self.as_user(self.operator)
        response = self.client.patch(self.url("quality-sample-detail", self.sample.pk), {"status": "rejected"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.status, SampleStatus.REJECTED)
        self.assertEqual(self.sample.audit[-1]["rule_version"], CURRENT)
        self.assertEqual(QualityAuditEntry.objects.get(action="sample.partial_update").rule_version, CURRENT)

    def test_refused_decisions_are_logged_with_the_version(self):
        self.request_test(laboratory=self.lab_one)
        # Wrong role: a laboratory may not review.
        self.as_user(self.lab1)
        response = self.client.post(self.url("quality-sample-review", self.sample.pk), {"verdict": "pass"}, format="json")
        self.assertEqual(response.status_code, 403)
        # Wrong owner: another laboratory may not enter a result.
        response = self.enter_result(self.lab2)
        self.assertEqual(response.status_code, 404)
        refused = QualityAuditEntry.objects.filter(outcome=AuditOutcome.REFUSED)
        self.assertEqual(refused.count(), 2)
        self.assertEqual(set(refused.values_list("rule_version", flat=True)), {CURRENT})
        self.sample.refresh_from_db()
        self.assertFalse(self.sample.quality_review)
        self.assertEqual(self.sample.results[0]["value"], "")


class SettingsHistoryIsLockedInTheDatabaseTests(QualityAccessBase):
    def run_sql(self, sql, params):
        with self.assertRaises((IntegrityError, DatabaseError)):
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(sql, params)

    def test_change_log_rows_cannot_be_updated_or_deleted(self):
        row = QualitySettingChange.objects.get(setting_id="certificate_validity_days")
        table = QualitySettingChange._meta.db_table
        key = row.pk.hex if connection.vendor == "sqlite" else row.pk
        self.run_sql(f"UPDATE {table} SET reason = 'x' WHERE id = %s", [key])
        self.run_sql(f"DELETE FROM {table} WHERE id = %s", [key])
        row.refresh_from_db()
        self.assertNotEqual(row.reason, "x")

    def test_rule_versions_cannot_be_updated_or_deleted(self):
        table = QualityRuleVersion._meta.db_table
        self.run_sql(f"UPDATE {table} SET effective_from = effective_from WHERE number = %s", [1])
        self.run_sql(f"DELETE FROM {table} WHERE number = %s", [1])
        self.assertTrue(QualityRuleVersion.objects.filter(number=1).exists())

    def test_settings_cannot_be_deleted(self):
        table = QualitySetting._meta.db_table
        self.run_sql(f"DELETE FROM {table} WHERE key = %s", ["certificate_validity_days"])
        with self.assertRaises(PermissionError):
            QualitySetting.objects.filter(pk="certificate_validity_days").delete()
        self.assertTrue(QualitySetting.objects.filter(pk="certificate_validity_days").exists())

    def test_a_new_change_is_still_allowed(self):
        rules.change(
            QualitySetting.objects.get(pk="hold_deadline_days"), value=14,
            effective_from=timezone.now(), reason="Q&C letter", user=self.operator,
        )
        self.assertEqual(rules.get("hold_deadline_days"), 14)
