"""The T-01 batch flow, stages S01 to S10: gates, HOLD, custody, decision,
evidence, second approval and certificate. Every step is also tried by the
wrong role and the wrong owner."""
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from mining.models import MineSite
from organisations.models import OrganisationType
from quality import rules
from quality import models as m
from quality.test_access import make_org, make_user, member
from quality.test_roles import grant

SITE = (9.896527, 8.858331)  # Jos, Plateau
TWELVE = [f"Evidence item {n}" for n in range(1, 13)]


def near(metres_north):
    """A point this many metres north of the site."""
    return round(SITE[0] + metres_north / 111_320, 6), SITE[1]


def set_value(key, value, user):
    rules.change(m.QualitySetting.objects.get(pk=key), value=value, effective_from=timezone.now(),
                 reason="Test value", user=user)


def pdf(name="report.pdf", body=b"%PDF-1.4 test"):
    return SimpleUploadedFile(name, body, content_type="application/pdf")


class BatchBase(APITestCase):
    """Organisations and people for one batch. fill_settings() enters test
    values for every placeholder the flow needs."""

    def setUp(self):
        media = TemporaryDirectory()
        self.addCleanup(media.cleanup)
        override = override_settings(MEDIA_ROOT=media.name)
        override.enable()
        self.addCleanup(override.disable)

        self.qc = make_user("qc@beldium.test", is_staff=True)
        self.qc2 = make_user("qc2@beldium.test", is_staff=True)
        self.approver = make_user("david@beldium.test")
        grant(self.approver, "CEO")

        self.supplier_org = make_org("Plateau Tin Mine", OrganisationType.MINING_COMPANY)
        self.other_supplier_org = make_org("Other Mine", OrganisationType.MINING_COMPANY)
        self.inspector_org = make_org("Inspect Co", OrganisationType.INSPECTION_BODY)
        self.other_inspector_org = make_org("Other Inspect", OrganisationType.INSPECTION_BODY)
        self.sampler_org = make_org("Sample Co", OrganisationType.COMPLIANCE_PARTNER)
        self.logistics_org = make_org("Move Co", OrganisationType.COMPLIANCE_PARTNER)
        self.lab_org = make_org("Jos Lab", OrganisationType.LABORATORY)
        self.other_lab_org = make_org("Other Lab", OrganisationType.LABORATORY)
        self.buyer_org = make_org("Buyer Ltd", OrganisationType.COMPLIANCE_PARTNER)

        self.supplier = member(self.supplier_org, "owner@plateau.test")
        self.other_supplier = member(self.other_supplier_org, "owner@other-mine.test")
        self.inspector = member(self.inspector_org, "ins@inspect.test")
        self.other_inspector = member(self.other_inspector_org, "ins@other-inspect.test")
        self.sampler = member(self.sampler_org, "smp@sample.test")
        grant(self.sampler, "SMP", organisation=self.sampler_org)
        self.driver = member(self.logistics_org, "driver@move.test")
        grant(self.driver, "LOG", organisation=self.logistics_org)
        self.lab = member(self.lab_org, "lab@jos-lab.test")
        self.other_lab = member(self.other_lab_org, "lab@other-lab.test")
        self.buyer = member(self.buyer_org, "buyer@buyer.test")
        grant(self.buyer, "BYR", organisation=self.buyer_org)

        self.site = MineSite.objects.create(
            organisation=self.supplier_org, name="Plateau pit 1", mineral="tin",
            latitude=SITE[0], longitude=SITE[1],
        )
        self.spec = m.BuyerSpec.objects.create(
            name="Tin spec", buyer_org="Buyer Ltd", buyer_organisation=self.buyer_org, material="tin",
            limits=[
                {"analyte": "Sn", "unit": "%", "min": "60", "max": "", "method": "XRF"},
                {"analyte": "As", "unit": "%", "min": "", "max": "0.5", "method": "ICP-MS"},
            ],
        )

    def fill_settings(self, **overrides):
        values = {
            "mineral_codes": ["SN"],
            "id_sequence_rule": {kind: {"prefix": f"T-{kind.upper()}", "digits": 4}
                                 for kind in ("batch", "sample", "assignment", "test_request", "certificate")},
            "seal_number_prefix": "GS-",
            "assignment_number_prefix": "ASG",
            "device_clock_gap_seconds": 300,
            "custody_time_gap_minutes": 240,
            "gps_tolerance_site_verification_m": 200,
            "gps_tolerance_custody_m": 100,
            "hold_deadline_days": 14,
            "borderline_rule": {"Sn": "Test rule for Sn", "As": "Test rule for As"},
            "evidence_package_items": TWELVE,
            "second_approver_email": self.approver.email,
        }
        values.update(overrides)
        for key, value in values.items():
            if value is not None:
                set_value(key, value, self.qc)

    # --- steps ----------------------------------------------------------------

    def as_user(self, user):
        self.client.force_authenticate(user)

    def post(self, user, name, body=None, *args, fmt="json"):
        self.as_user(user)
        url = reverse(f"quality-batch-{name}", args=[self.batch_id, *args]) if name != "list" else reverse("quality-batch-list")
        return self.client.post(url, body or {}, format=fmt)

    def get(self, user, batch_id=None):
        self.as_user(user)
        return self.client.get(reverse("quality-batch-detail", args=[batch_id or self.batch_id]))

    def gps(self, metres_north=0, minutes_ago=0):
        lat, lng = near(metres_north)
        return {"latitude": str(lat), "longitude": str(lng),
                "device_time": (timezone.now() - timedelta(minutes=minutes_ago)).isoformat()}

    def declare(self, user=None, **extra):
        self.as_user(user or self.supplier)
        body = {"mine_site_id": str(self.site.pk), "mineral_code": "SN", "declared_quantity_kg": "1000",
                "declared_grade": "65% Sn", "buyer_spec_id": str(self.spec.pk), **extra}
        response = self.client.post(reverse("quality-batch-list"), body, format="json")
        if response.status_code == 201:
            self.batch_id = response.data["id"]
        return response

    def ok(self, response, code=200):
        self.assertEqual(response.status_code, code, getattr(response, "data", response.content))
        return response

    def stage(self):
        return m.Batch.objects.get(pk=self.batch_id).stage

    def to_s02(self):
        self.ok(self.declare(), 201)
        self.ok(self.post(self.qc, "assign", {"kind": "site_inspection", "organisation_id": str(self.inspector_org.pk)}))
        self.ok(self.post(self.inspector, "site-inspection", {**self.gps(50), "site_matches_declaration": True}))

    def to_s03(self):
        self.to_s02()
        self.ok(self.post(self.qc, "assign", {"kind": "sampling", "organisation_id": str(self.sampler_org.pk)}))

    def sample_body(self, seal="GS-0001-000001", metres=100, **extra):
        return {**self.gps(metres), "seal_number": seal, "sample_mass_kg": "2.5", "no_conflict_of_interest": True, **extra}

    def to_s04(self):
        self.to_s03()
        self.ok(self.post(self.qc, "test-request", {"laboratory_id": str(self.lab_org.pk)}))
        self.ok(self.post(self.sampler, "sampling-record", self.sample_body()))

    def hand(self, giver, receiver_org, seal="GS-0001-000001"):
        return self.post(giver, "handover", {**self.gps(), "to_organisation_id": str(receiver_org.pk),
                                              "seal_number": seal, "seal_intact": True})

    def confirm(self, receiver, seal="GS-0001-000001", metres=0):
        return self.post(receiver, "confirm-handover", {**self.gps(metres), "seal_number": seal, "seal_intact": True})

    def to_s06(self):
        self.to_s04()
        self.ok(self.hand(self.sampler, self.logistics_org))
        self.ok(self.confirm(self.driver))
        self.ok(self.hand(self.driver, self.lab_org))
        self.ok(self.confirm(self.lab))
        self.ok(self.post(self.lab, "lab-receipt", {"seal_number": "GS-0001-000001", "seal_intact": True}))

    def assay(self, user=None, sn="65", arsenic="0.2", seal="GS-0001-000001"):
        import json

        results = [{"analyte": "Sn", "value": sn, "uncertainty": "0.5"}, {"analyte": "As", "value": arsenic, "uncertainty": "0.02"}]
        return self.post(user or self.lab, "assay-report",
                         {"file": pdf(), "seal_number": seal, "results": json.dumps(results)}, fmt="multipart")

    def to_s07(self):
        self.to_s06()
        self.ok(self.assay())

    def decide(self, sn="PASS", arsenic="PASS", user=None):
        return self.post(user or self.qc, "decision", {"parameters": [
            {"analyte": "Sn", "outcome": sn}, {"analyte": "As", "outcome": arsenic}]})

    def to_s08(self):
        self.to_s07()
        self.ok(self.decide())

    def upload(self, key, user=None, **extra):
        return self.post(user or self.qc, "evidence", {"item_key": key, "file": pdf(f"{key}.pdf"), **extra}, fmt="multipart")

    def fill_evidence(self):
        for key in TWELVE:
            self.ok(self.upload(key), 201)
            item = m.EvidenceItem.objects.get(batch_id=self.batch_id, item_key=key, superseded_by__isnull=True)
            self.ok(self.post(self.qc2, "review-evidence", {"verified": True}, str(item.pk)))

    def to_s09(self):
        self.to_s08()
        self.fill_evidence()
        self.ok(self.post(self.qc, "evidence-sign-off"))


class HappyPathTests(BatchBase):
    def setUp(self):
        super().setUp()
        self.fill_settings()

    def test_one_batch_from_declaration_to_certificate(self):
        self.to_s09()
        self.assertEqual(self.stage(), "S09")
        before = timezone.now()
        response = self.ok(self.post(self.qc, "certificate"), 201)
        self.assertEqual(response.data["stage"], "S10")
        cert = m.Certificate.objects.get(batch_id=self.batch_id)
        self.assertEqual(cert.reference, "T-CERTIFICATE-%d-0001" % timezone.localdate().year)
        self.assertEqual(cert.seal_number, "GS-0001-000001")
        self.assertAlmostEqual((cert.valid_until - before).total_seconds() / 86400, 90, delta=0.01)
        self.assertEqual(cert.rule_version, rules.current_rule_version())
        history = [row.to_stage for row in m.BatchStageChange.objects.filter(batch_id=self.batch_id).order_by("occurred_at")]
        self.assertEqual(history, ["S01", "S02", "S03", "S04", "S05", "S06", "S07", "S08", "S09", "S10"])
        self.assertEqual(m.QualityAuditEntry.objects.filter(action="batch.stage_changed", batch_id=self.batch_id).count(), 9)
        self.assertFalse(m.Hold.objects.exists())

        # The public check shows the batch certificate without party names.
        self.client.force_authenticate(None)
        public = self.client.get(reverse("quality-certificate-verify", args=[cert.verification_hash]))
        self.assertEqual(public.data["verification"], "valid")
        self.assertEqual(public.data["seal_number"], "GS-0001-000001")
        self.assertNotIn("Plateau", str(public.data))

        # Supplier and buyer read the certificate; the lab does not.
        for user, count in ((self.supplier, 1), (self.buyer, 1), (self.lab, 0), (self.other_supplier, 0)):
            self.as_user(user)
            self.assertEqual(self.client.get(reverse("quality-certificate-list")).data["count"], count, user.email)

    def test_every_decision_and_record_keeps_its_rule_version(self):
        self.to_s08()
        version = rules.current_rule_version()
        batch = m.Batch.objects.get(pk=self.batch_id)
        self.assertEqual(batch.rule_version, version)
        self.assertEqual(batch.decisions.get().rule_version, version)
        self.assertEqual(batch.sampling_records.get().rule_version, version)
        self.assertEqual(batch.decisions.get().parameters[0]["borderline_rule"], "Test rule for Sn")

    def test_records_are_append_only(self):
        self.to_s04()
        record = m.SamplingRecord.objects.get()
        with self.assertRaises(PermissionError):
            record.save()
        with self.assertRaises(PermissionError):
            m.SamplingRecord.objects.all().delete()
        for model in (m.SamplingRecord, m.CustodyHeader, m.BatchStageChange):
            table = model._meta.db_table
            key = model.objects.first().pk
            key = key.hex if connection.vendor == "sqlite" else key
            for sql in (f"UPDATE {table} SET id = id WHERE id = %s", f"DELETE FROM {table} WHERE id = %s"):
                with self.assertRaises((IntegrityError, DatabaseError)):
                    with transaction.atomic(), connection.cursor() as cursor:
                        cursor.execute(sql, [key])
        with self.assertRaises((IntegrityError, DatabaseError)):
            with transaction.atomic(), connection.cursor() as cursor:
                key = m.Batch.objects.get().pk
                cursor.execute(f"DELETE FROM {m.Batch._meta.db_table} WHERE id = %s", [key.hex if connection.vendor == "sqlite" else key])


class PlaceholderTests(BatchBase):
    def test_nothing_runs_on_a_placeholder(self):
        response = self.declare()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["error"]["code"], "rule_not_set")
        self.assertEqual(response.data["error"]["details"]["setting_key"], "mineral_codes")

    def test_hold_is_raised_without_a_deadline_while_that_is_a_placeholder(self):
        self.fill_settings(hold_deadline_days=None)
        self.to_s03()
        self.ok(self.post(self.sampler, "sampling-record", self.sample_body(metres=800)))
        hold = m.Hold.objects.get()
        self.assertIsNone(hold.deadline)

    def test_decision_needs_the_borderline_rule_for_every_parameter(self):
        self.fill_settings(borderline_rule={"Sn": "only Sn"})
        self.to_s07()
        response = self.decide()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["error"]["details"]["parameters"], ["As"])

    def test_evidence_list_must_have_exactly_twelve_items(self):
        self.fill_settings()
        self.as_user(self.qc)
        response = self.client.post(reverse("quality-setting-changes", args=["evidence_package_items"]), {
            "value": TWELVE[:11], "effective_from": (timezone.now() + timedelta(days=1)).isoformat(), "reason": "x"}, format="json")
        self.assertEqual(response.data["error"]["code"], "value_out_of_range")

    def test_second_approval_refuses_while_approver_is_a_placeholder(self):
        self.fill_settings(second_approver_email=None)
        self.ok(self.declare(self.qc, supplier_organisation_id=str(self.supplier_org.pk)), 201)
        request = m.SecondApprovalRequest.objects.get()
        self.as_user(self.approver)
        response = self.client.post(reverse("quality-second-approval-decide", args=[request.pk]), {"decision": "approved"}, format="json")
        self.assertEqual(response.status_code, 503)


class AccessTests(BatchBase):
    def setUp(self):
        super().setUp()
        self.fill_settings()

    def test_wrong_role_and_wrong_owner_on_declaration(self):
        for user in (self.lab, self.inspector, self.buyer, self.driver):
            self.assertEqual(self.declare(user).status_code, 403, user.email)
        # A supplier cannot declare on another supplier's site.
        self.assertEqual(self.declare(self.other_supplier).status_code, 404)
        # A supplier cannot declare on behalf of another company.
        self.assertEqual(self.declare(self.supplier, supplier_organisation_id=str(self.other_supplier_org.pk)).status_code, 403)
        self.assertFalse(m.Batch.objects.exists())

    def test_wrong_owner_cannot_see_the_batch(self):
        self.to_s04()
        for user in (self.other_supplier, self.other_inspector, self.other_lab, self.buyer):
            self.assertEqual(self.get(user).status_code, 404, user.email)
        for user in (self.supplier, self.inspector, self.sampler, self.lab, self.qc, self.approver):
            self.assertEqual(self.get(user).status_code, 200, user.email)

    def test_each_step_refuses_the_wrong_role_and_owner(self):
        self.ok(self.declare(), 201)
        assign = {"kind": "site_inspection", "organisation_id": str(self.inspector_org.pk)}
        self.assertEqual(self.post(self.supplier, "assign", assign).status_code, 403)
        self.assertEqual(self.post(self.approver, "assign", assign).status_code, 403)
        self.ok(self.post(self.qc, "assign", assign))
        body = {**self.gps(50), "site_matches_declaration": True}
        self.assertEqual(self.post(self.other_inspector, "site-inspection", body).status_code, 404)
        self.assertEqual(self.post(self.supplier, "site-inspection", body).status_code, 403)
        self.ok(self.post(self.inspector, "site-inspection", body))
        self.ok(self.post(self.qc, "assign", {"kind": "sampling", "organisation_id": str(self.sampler_org.pk)}))
        self.assertEqual(self.post(self.inspector, "sampling-record", self.sample_body()).status_code, 403)
        self.assertEqual(self.post(self.lab, "test-request", {"laboratory_id": str(self.lab_org.pk)}).status_code, 404)
        self.ok(self.post(self.qc, "test-request", {"laboratory_id": str(self.lab_org.pk)}))
        # The lab is now on the batch but may not sample or hand over.
        self.assertEqual(self.post(self.lab, "sampling-record", self.sample_body()).status_code, 403)
        self.ok(self.post(self.sampler, "sampling-record", self.sample_body()))
        self.assertEqual(self.hand(self.lab, self.logistics_org).status_code, 403)
        self.assertEqual(self.hand(self.driver, self.lab_org).status_code, 404)
        self.ok(self.hand(self.sampler, self.lab_org))
        self.assertEqual(self.confirm(self.other_lab).status_code, 404)
        self.assertEqual(self.confirm(self.sampler).status_code, 403)
        self.ok(self.confirm(self.lab))
        self.assertEqual(self.post(self.qc, "lab-receipt", {"seal_number": "GS-0001-000001", "seal_intact": True}).status_code, 403)
        self.ok(self.post(self.lab, "lab-receipt", {"seal_number": "GS-0001-000001", "seal_intact": True}))
        self.assertEqual(self.assay(self.qc).status_code, 403)
        self.assertEqual(self.assay(self.sampler).status_code, 403)
        self.ok(self.assay())
        self.assertEqual(self.decide(user=self.lab).status_code, 403)
        self.assertEqual(self.decide(user=self.approver).status_code, 403)
        self.ok(self.decide())
        self.assertEqual(self.upload(TWELVE[0], user=self.supplier).status_code, 403)
        self.assertEqual(self.post(self.approver, "certificate").status_code, 403)

    def test_partner_screens_show_only_their_own_next_step(self):
        self.ok(self.declare(), 201)
        self.assertIn("assign_site_inspection", self.get(self.qc).data["my_actions"])
        self.assertEqual(self.get(self.supplier).data["my_actions"], [])
        self.ok(self.post(self.qc, "assign", {"kind": "site_inspection", "organisation_id": str(self.inspector_org.pk)}))
        self.assertEqual(self.get(self.inspector).data["my_actions"], ["submit_site_inspection"])
        self.ok(self.post(self.inspector, "site-inspection", {**self.gps(50), "site_matches_declaration": True}))
        self.ok(self.post(self.qc, "assign", {"kind": "sampling", "organisation_id": str(self.sampler_org.pk)}))
        self.ok(self.post(self.qc, "test-request", {"laboratory_id": str(self.lab_org.pk)}))
        self.assertEqual(self.get(self.sampler).data["my_actions"], ["submit_sampling_record"])
        self.assertEqual(self.get(self.lab).data["my_actions"], [])
        self.ok(self.post(self.sampler, "sampling-record", self.sample_body()))
        self.assertEqual(self.get(self.sampler).data["my_actions"], ["hand_over"])
        self.ok(self.hand(self.sampler, self.lab_org))
        self.assertEqual(self.get(self.lab).data["my_actions"], ["confirm_handover"])
        self.ok(self.confirm(self.lab))
        self.assertEqual(self.get(self.lab).data["my_actions"], ["record_lab_receipt"])

    def test_laboratory_sees_no_supplier_or_buyer_names(self):
        self.to_s06()
        data = self.get(self.lab).data
        self.assertTrue(data["names_hidden"])
        self.assertNotIn("declaration", data)
        text = str(data)
        for name in ("Plateau", "Buyer Ltd", "Sample Co", "Move Co", self.supplier.email, self.sampler.email,
                     self.driver.email, self.inspector.email, self.qc.email):
            self.assertNotIn(name, text)
        self.assertIn(self.lab.email, text)  # its own people stay named
        self.assertEqual(data["sampling_record"]["seal_number"], "GS-0001-000001")
        # Q&C sees everything.
        self.assertIn("Plateau Tin Mine", str(self.get(self.qc).data))

    def test_supplier_sees_only_what_the_grid_allows(self):
        self.to_s07()
        data = self.get(self.supplier).data
        self.assertIn("declaration", data)
        for section in ("sampling_record", "custody", "assay_reports", "decisions", "evidence"):
            self.assertNotIn(section, data)


class HoldTests(BatchBase):
    def setUp(self):
        super().setUp()
        self.fill_settings()

    def test_sampling_beyond_500_m_raises_a_hold_that_q_and_c_releases(self):
        self.to_s03()
        self.ok(self.post(self.qc, "test-request", {"laboratory_id": str(self.lab_org.pk)}))
        response = self.ok(self.post(self.sampler, "sampling-record", self.sample_body(metres=650)))
        self.assertTrue(response.data["on_hold"])
        self.assertEqual(self.stage(), "S03")
        hold = m.Hold.objects.get()
        self.assertEqual(hold.reason, "sampling_distance")
        self.assertAlmostEqual((hold.deadline - hold.raised_at).total_seconds() / 86400, 14, delta=0.01)
        self.assertEqual(self.hand(self.sampler, self.lab_org).status_code, 409)
        self.assertEqual(self.post(self.sampler, "release-hold", {"reason": "x"}, str(hold.pk)).status_code, 403)
        self.ok(self.post(self.qc, "release-hold", {"reason": "Supplier showed the second pit is on the licence"}, str(hold.pk)))
        self.assertEqual(self.stage(), "S04")

    def test_499_m_is_inside_the_limit(self):
        self.to_s03()
        self.ok(self.post(self.sampler, "sampling-record", self.sample_body(metres=499)))
        self.assertFalse(m.Hold.objects.exists())
        self.assertEqual(self.stage(), "S04")

    def test_seal_rules(self):
        self.to_s03()
        bad = self.post(self.sampler, "sampling-record", self.sample_body(seal="XX-1"))
        self.assertEqual(bad.data["error"]["code"], "seal_format")
        self.ok(self.post(self.sampler, "sampling-record", self.sample_body()))
        self.ok(self.hand(self.sampler, self.logistics_org, seal="GS-0001-999999"))
        self.assertEqual(m.Hold.objects.get().reason, "seal_mismatch")

    def test_seal_cannot_be_reused_on_another_batch(self):
        self.to_s04()
        first = self.batch_id
        self.to_s03()
        self.assertNotEqual(first, self.batch_id)
        response = self.post(self.sampler, "sampling-record", self.sample_body())
        self.assertEqual(response.data["error"]["code"], "seal_already_used")

    def test_phone_clock_gap_raises_a_hold(self):
        self.to_s03()
        self.ok(self.post(self.sampler, "sampling-record", {**self.sample_body(), **self.gps(10, minutes_ago=60)}))
        self.assertEqual(m.Hold.objects.get().reason, "clock_gap")

    def test_giver_and_receiver_far_apart_raises_a_hold(self):
        self.to_s04()
        self.ok(self.hand(self.sampler, self.logistics_org))
        self.ok(self.confirm(self.driver, metres=1000))
        self.assertEqual(m.Hold.objects.get().reason, "custody_gps")
        self.assertEqual(self.stage(), "S04")

    def test_custody_time_gap_raises_a_hold(self):
        self.to_s04()
        later = timezone.now() + timedelta(hours=5)
        with mock.patch("django.utils.timezone.now", return_value=later):
            body = {"to_organisation_id": str(self.logistics_org.pk), "seal_number": "GS-0001-000001", "seal_intact": True,
                    "latitude": str(SITE[0]), "longitude": str(SITE[1]), "device_time": later.isoformat()}
            self.ok(self.post(self.sampler, "handover", body))
        self.assertEqual(m.Hold.objects.get().reason, "custody_time_gap")

    def test_seal_mismatch_at_evidence_sign_off_refuses_and_holds(self):
        self.to_s06()
        self.ok(self.assay(seal="GS-0001-000002"))
        hold = m.Hold.objects.get(reason="seal_mismatch")
        self.ok(self.post(self.qc, "release-hold", {"reason": "Typo on report, checked the physical seal"}, str(hold.pk)))
        self.ok(self.decide())
        self.fill_evidence()
        response = self.post(self.qc, "evidence-sign-off")
        self.assertEqual(response.data["error"]["code"], "seal_mismatch")
        self.assertEqual(m.Hold.objects.filter(reason="seal_mismatch").count(), 2)
        self.assertEqual(self.stage(), "S08")

    def test_manual_hold_blocks_the_certificate(self):
        self.to_s09()
        self.ok(self.post(self.qc, "holds", {"detail": "Check the licence again"}))
        self.assertEqual(self.post(self.qc, "certificate").data["error"]["code"], "batch_on_hold")
        self.assertFalse(m.Certificate.objects.exists())


class DecisionTests(BatchBase):
    def setUp(self):
        super().setUp()
        self.fill_settings()

    def test_pass_outside_the_spec_is_refused(self):
        self.to_s06()
        self.ok(self.assay(sn="55"))
        self.assertEqual(self.decide().data["error"]["code"], "pass_outside_spec")
        self.assertEqual(self.stage(), "S07")

    def test_assay_needs_every_parameter_with_uncertainty(self):
        import json

        self.to_s06()
        results = [{"analyte": "Sn", "value": "65"}]
        response = self.post(self.lab, "assay-report", {"file": pdf(), "seal_number": "GS-0001-000001",
                                                        "results": json.dumps(results)}, fmt="multipart")
        self.assertEqual(response.data["error"]["code"], "assay_results_incomplete")
        self.assertIn("uncertainty", response.data["message"])
        self.assertIn("As is missing", response.data["message"])

    def test_assay_rejects_signaling_nan_uncertainty(self):
        import json

        self.to_s06()
        results = [
            {"analyte": "Sn", "value": "65", "uncertainty": "sNaN"},
            {"analyte": "As", "value": "0.2", "uncertainty": "0.02"},
        ]
        response = self.post(self.lab, "assay-report", {
            "file": pdf(), "seal_number": "GS-0001-000001", "results": json.dumps(results),
        }, fmt="multipart")
        self.assertEqual(response.data["error"]["code"], "assay_results_incomplete")
        self.assertEqual(self.stage(), "S06")

    def test_borderline_goes_to_hold_then_a_new_decision(self):
        self.to_s07()
        response = self.ok(self.decide(sn="BORDERLINE"))
        self.assertTrue(response.data["on_hold"])
        self.assertEqual(self.stage(), "S07")
        hold = m.Hold.objects.get()
        self.assertEqual(hold.reason, "borderline")
        self.assertEqual(self.decide().data["error"]["code"], "batch_on_hold")
        self.ok(self.post(self.qc, "release-hold", {"reason": "Second reading agreed"}, str(hold.pk)))
        self.ok(self.decide())
        self.assertEqual(self.stage(), "S08")
        latest = m.QualityDecision.objects.get(superseded_by__isnull=True)
        self.assertEqual(latest.supersedes.outcome, "BORDERLINE")

    def test_fail_is_final(self):
        self.to_s07()
        self.ok(self.decide(arsenic="FAIL"))
        self.assertEqual(self.stage(), "FAILED")
        nc = m.QualityNonConformity.objects.get()
        self.assertEqual(nc.batch_id, m.Batch.objects.get().pk)
        self.assertEqual(nc.against, "Plateau Tin Mine")
        self.assertTrue(m.QualityNotification.objects.filter(recipient=self.supplier, event="batch_failed").exists())
        self.assertEqual(self.decide().data["error"]["code"], "batch_failed")
        self.assertEqual(self.post(self.qc, "holds", {"detail": "x"}).data["error"]["code"], "batch_failed")
        self.assertEqual(self.post(self.qc, "advance").data["error"]["code"], "batch_failed")
        self.assertEqual(self.get(self.qc).data["my_actions"], [])

    def test_assay_can_be_corrected_until_the_decision(self):
        self.to_s07()
        self.ok(self.assay(sn="66"))
        self.assertEqual(m.AssayReport.objects.count(), 2)
        self.ok(self.decide())
        self.assertEqual(self.assay(sn="67").data["error"]["code"], "wrong_stage")


class EvidenceAndCertificateTests(BatchBase):
    def setUp(self):
        super().setUp()
        self.fill_settings()

    def test_sign_off_needs_all_twelve_verified(self):
        self.to_s08()
        for key in TWELVE[:11]:
            self.ok(self.upload(key), 201)
        response = self.post(self.qc, "evidence-sign-off")
        self.assertEqual(response.data["error"]["code"], "evidence_incomplete")
        self.assertIn(TWELVE[11], response.data["error"]["details"])
        self.assertIn("Not verified", response.data["error"]["details"][TWELVE[0]])

    def test_uploader_cannot_verify_their_own_evidence(self):
        self.to_s08()
        self.ok(self.upload(TWELVE[0]), 201)
        item = m.EvidenceItem.objects.get()
        response = self.post(self.qc, "review-evidence", {"verified": True}, str(item.pk))
        self.assertEqual(response.data["error"]["code"], "same_person")

    def test_unknown_evidence_item_is_refused(self):
        self.to_s08()
        self.assertEqual(self.upload("Something else").data["error"]["code"], "unknown_evidence_item")

    def test_certificate_only_from_s09(self):
        self.to_s08()
        self.assertEqual(self.post(self.qc, "certificate").data["error"]["code"], "wrong_stage")

    def test_on_behalf_upload_needs_the_second_approver(self):
        self.to_s08()
        self.fill_evidence()
        self.ok(self.upload(TWELVE[0], on_behalf_of_id=str(self.supplier_org.pk)), 201)
        item = m.EvidenceItem.objects.get(item_key=TWELVE[0], superseded_by__isnull=True)
        self.ok(self.post(self.qc2, "review-evidence", {"verified": True}, str(item.pk)))
        response = self.post(self.qc, "evidence-sign-off")
        self.assertIn("second approver", response.data["error"]["details"][TWELVE[0]])
        request = m.SecondApprovalRequest.objects.get(target_id=str(item.pk))
        self.as_user(self.approver)
        self.ok(self.client.post(reverse("quality-second-approval-decide", args=[request.pk]), {"decision": "approved"}, format="json"))
        self.ok(self.post(self.qc, "evidence-sign-off"))
        self.assertEqual(self.stage(), "S09")


class SecondApprovalTests(BatchBase):
    def setUp(self):
        super().setUp()
        self.fill_settings()

    def decide_url(self, request):
        return reverse("quality-second-approval-decide", args=[request.pk])

    def test_on_behalf_declaration_waits_for_the_second_approver(self):
        self.ok(self.declare(self.qc, supplier_organisation_id=str(self.supplier_org.pk)), 201)
        batch = m.Batch.objects.get()
        self.assertTrue(batch.on_behalf)
        self.ok(self.post(self.qc, "assign", {"kind": "site_inspection", "organisation_id": str(self.inspector_org.pk)}))
        self.ok(self.post(self.inspector, "site-inspection", {**self.gps(50), "site_matches_declaration": True}))
        self.assertEqual(self.stage(), "S01")
        self.assertEqual(self.post(self.qc, "advance").data["error"]["code"], "gate_not_met")
        request = m.SecondApprovalRequest.objects.get()

        # Wrong people.
        for user in (self.qc, self.qc2, self.supplier, self.lab):
            self.as_user(user)
            self.assertEqual(self.client.post(self.decide_url(request), {"decision": "approved"}, format="json").status_code, 403, user.email)

        self.as_user(self.approver)
        pending = self.client.get(reverse("quality-second-approval-list"), {"status": "pending"})
        self.assertEqual(pending.data["count"], 1)
        self.ok(self.client.post(self.decide_url(request), {"decision": "approved", "reason": "Checked with supplier"}, format="json"))
        self.assertEqual(self.client.post(self.decide_url(request), {"decision": "approved"}, format="json").status_code, 409)
        self.assertIn("advance", self.get(self.qc).data["my_actions"])
        self.ok(self.post(self.qc, "advance"))
        self.assertEqual(self.stage(), "S02")

    def test_approver_cannot_approve_their_own_request(self):
        set_value("second_approver_email", self.qc.email, self.qc2)
        self.ok(self.declare(self.qc, supplier_organisation_id=str(self.supplier_org.pk)), 201)
        self.as_user(self.qc)
        response = self.client.post(self.decide_url(m.SecondApprovalRequest.objects.get()), {"decision": "approved"}, format="json")
        self.assertEqual(response.data["error"]["code"], "same_person")

    def test_queue_is_closed_to_others(self):
        for user in (self.supplier, self.lab, self.buyer):
            self.as_user(user)
            self.assertEqual(self.client.get(reverse("quality-second-approval-list")).status_code, 403)

    def test_self_declaration_needs_no_second_approval(self):
        self.ok(self.declare(), 201)
        self.assertFalse(m.SecondApprovalRequest.objects.exists())


class DemoCommandTests(APITestCase):
    def test_refused_outside_local(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with override_settings(ENVIRONMENT="production"):
            with self.assertRaises(CommandError):
                call_command("seed_t01_demo", "--fill-placeholders")
        self.assertFalse(m.QualityRoleAssignment.objects.exists())

    def test_local_run_fills_only_placeholders(self):
        from io import StringIO

        from django.core.management import call_command

        with override_settings(ENVIRONMENT="local"):
            call_command("seed_t01_demo", "--fill-placeholders", stdout=StringIO())
            call_command("seed_t01_demo", "--fill-placeholders", stdout=StringIO())
        self.assertFalse(rules.is_placeholder("evidence_package_items"))
        self.assertEqual(rules.get("certificate_validity_days"), 90)
        self.assertEqual(m.QualitySettingChange.objects.filter(reason="LOCAL TEST VALUE, not from Q&C").count(), 12)


class TwelveRolesTests(BatchBase):
    """Batch access for each of the 12 roles follows the access grid."""

    def setUp(self):
        super().setUp()
        self.fill_settings()

    def test_each_role_sees_what_the_grid_gives(self):
        self.to_s04()
        holders = {}
        for code in ("CEO", "TL", "ADM", "LGL", "EXP"):
            user = make_user(f"{code.lower()}@beldium.test")
            grant(user, code)
            holders[code] = user
        holders["QC"] = self.qc
        expected = {"QC": 1, "CEO": 1, "TL": 1, "ADM": 1, "LGL": 0, "EXP": 0}
        for code, user in holders.items():
            self.as_user(user)
            response = self.client.get(reverse("quality-batch-list"))
            self.assertEqual(response.data["count"], expected[code], code)
        partners = {"SUP": self.supplier, "INS": self.inspector, "SMP": self.sampler, "LAB": self.lab, "BYR": self.buyer}
        for code, user in partners.items():
            self.as_user(user)
            self.assertEqual(self.client.get(reverse("quality-batch-list")).data["count"], 0 if code == "BYR" else 1, code)
        # Read only roles act on nothing.
        for code in ("CEO", "TL", "ADM"):
            self.assertEqual(self.get(holders[code]).data["my_actions"], [], code)
            self.assertEqual(self.post(holders[code], "holds", {"detail": "x"}).status_code, 403, code)
        # The driver sees the batch only once named on a handover.
        self.as_user(self.driver)
        self.assertEqual(self.client.get(reverse("quality-batch-list")).data["count"], 0)
        self.ok(self.hand(self.sampler, self.logistics_org))
        self.as_user(self.driver)
        self.assertEqual(self.client.get(reverse("quality-batch-list")).data["count"], 1)


class BatchAuditTests(BatchBase):
    def test_every_step_is_in_the_audit_log_under_the_batch(self):
        self.fill_settings()
        self.to_s04()
        actions = set(m.QualityAuditEntry.objects.filter(batch_id=self.batch_id).values_list("action", flat=True))
        for action in ("batch.create", "batch.assign", "batch.site_inspection", "batch.test_request",
                       "batch.sampling_record", "batch.stage_changed"):
            self.assertIn(action, actions)
        self.assertEqual(
            set(m.QualityAuditEntry.objects.filter(batch_id=self.batch_id).values_list("rule_version", flat=True)),
            {rules.current_rule_version()},
        )
