"""Legacy rows stay read only in the API (decision 6, completes G2)."""
from django.urls import reverse
from django.utils import timezone

from quality.models import (
    AuditOutcome,
    Certificate,
    CertificateStatus,
    QualityAuditEntry,
    QualityNonConformity,
    NCStatus,
    Sample,
    SampleStatus,
)
from quality.test_access import QualityAccessBase


class LegacyReadOnlyTests(QualityAccessBase):
    def setUp(self):
        super().setUp()
        self.old = Sample.objects.create(
            material="gold", buyer_spec=self.spec, miner_organisation=self.mine_a, miner_org=self.mine_a.name,
            registered_by=self.miner_a, partner_organisation=self.lab_one, partner_org=self.lab_one.name,
            status=SampleStatus.TESTING, is_legacy=True,
            results=[{"id": "r1", "analyte": "Au", "value": "", "limit": {"min": "95"}, "verdict": "pending"}],
        )

    def assert_legacy_refused(self, response):
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.data["error"]["code"], "legacy_read_only")

    def test_legacy_sample_can_still_be_read(self):
        self.as_user(self.operator)
        response = self.client.get(self.url("quality-sample-detail", self.old.pk))
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.data["is_legacy"], True)

    def test_every_sample_write_is_refused(self):
        calls = [
            (self.operator, "patch", self.url("quality-sample-detail", self.old.pk), {"status": "rejected"}),
            (self.miner_a, "post", self.url("quality-sample-custody", self.old.pk), {"action": "Collected"}),
            (self.lab1, "patch", self.url("quality-sample-result", self.old.pk, "r1"), {"value": "97"}),
            (self.operator, "post", self.url("quality-sample-review", self.old.pk), {"verdict": "pass"}),
            (self.operator, "post", self.url("quality-sample-certificate", self.old.pk), {}),
        ]
        for user, method, url, body in calls:
            self.as_user(user)
            self.assert_legacy_refused(getattr(self.client, method)(url, body, format="json"))
        self.old.refresh_from_db()
        self.assertEqual(self.old.status, SampleStatus.TESTING)
        self.assertEqual(self.old.custody, [])
        self.assertEqual(self.old.results[0]["value"], "")
        self.assertFalse(self.old.quality_review)
        self.assertFalse(Certificate.objects.filter(sample=self.old).exists())

    def test_refusal_is_kept_in_the_audit_log(self):
        self.as_user(self.operator)
        self.client.patch(self.url("quality-sample-detail", self.old.pk), {"status": "rejected"}, format="json")
        entry = QualityAuditEntry.objects.get(outcome=AuditOutcome.REFUSED, record_id=str(self.old.pk))
        self.assertIn("legacy", entry.reason)

    def test_wrong_owner_and_wrong_role_are_still_refused_first(self):
        self.as_user(self.miner_b)
        response = self.client.post(self.url("quality-sample-custody", self.old.pk), {"action": "x"}, format="json")
        self.assertEqual(response.status_code, 404)
        self.as_user(self.lab1)
        response = self.client.post(self.url("quality-sample-review", self.old.pk), {"verdict": "pass"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["error"]["code"], "permission_denied")

    def test_legacy_certificate_cannot_be_revoked(self):
        cert = Certificate.objects.create(
            sample=self.old, verification_hash="legacy-cert-hash", is_legacy=True,
            valid_until=timezone.now() + timezone.timedelta(days=10),
        )
        self.as_user(self.operator)
        self.assert_legacy_refused(self.client.post(reverse("quality-certificate-revoke", args=[cert.pk])))
        cert.refresh_from_db()
        self.assertEqual(cert.status, CertificateStatus.ACTIVE)

    def test_legacy_nonconformity_cannot_be_changed(self):
        nc = QualityNonConformity.objects.create(title="Old NC", is_legacy=True)
        self.as_user(self.operator)
        self.assert_legacy_refused(self.client.post(reverse("quality-non-conformity-close", args=[nc.pk])))
        self.assert_legacy_refused(self.client.post(
            reverse("quality-non-conformity-capa", args=[nc.pk]), {"action": "Retrain"}, format="json",
        ))
        nc.refresh_from_db()
        self.assertEqual(nc.status, NCStatus.OPEN)
        self.assertEqual(nc.capa, [])

    def test_new_sample_is_not_blocked(self):
        self.as_user(self.miner_a)
        response = self.client.post(self.url("quality-sample-custody", self.sample.pk), {"action": "Collected"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
