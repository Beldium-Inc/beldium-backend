"""LC-01: evidence submitted against an approval condition, and its explicit resolution."""
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from accounts.models import AccountAuditEvent
from logistics.models import (
    ApprovalCondition,
    LogisticsApplication,
    LogisticsCompany,
    LogisticsDocument,
    ScopeRestriction,
)
from logistics.tests import LogisticsTestCase

CAC = "logistics_cac_incorporation"


def pdf(name="cac.pdf"):
    return SimpleUploadedFile(name, b"%PDF-1.4", content_type="application/pdf")


class ConditionEvidenceTests(LogisticsTestCase):
    def setUp(self):
        super().setUp()
        self.application = self.complete_application(
            self.make_application(status="conditionally_approved", reviewer=self.reviewer))
        self.original = self.application.documents.get(document_type=CAC, is_current=True)
        # Overdue, like the condition on BLD-LOG-2026-3D0D62AFA8.
        self.condition = ApprovalCondition.objects.create(
            application=self.application, title="Resubmit the CAC", description="The scan is unreadable.",
            due_date=timezone.localdate() - timedelta(days=2), requested_document_type=CAC, domain="corporate",
        )

    def upload_evidence(self, user=None, name="cac-v2.pdf", **extra):
        self.client.force_authenticate(user or self.owner)
        return self.client.post(
            reverse("logistics-condition-evidence", args=[self.condition.id]),
            {"title": "CAC certificate", "file": pdf(name), **extra}, format="multipart")

    def review_document(self, document_id, status, notes="Checked"):
        self.client.force_authenticate(self.reviewer)
        return self.client.post(reverse("logistics-document-review", args=[document_id]),
                                {"status": status, "notes": notes}, format="json")

    def resolve(self, user=None, notes="Replacement CAC matches the registry."):
        self.client.force_authenticate(user or self.reviewer)
        return self.client.post(reverse("logistics-condition-resolve", args=[self.condition.id]),
                                {"notes": notes}, format="json")

    def condition_data(self):
        self.client.force_authenticate(self.reviewer)
        return self.client.get(reverse("logistics-condition-detail", args=[self.condition.id])).data

    def test_replacement_of_an_unlinked_document_is_linked_without_duplication(self):
        response = self.upload_evidence()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(str(response.data["condition"]), str(self.condition.id))
        self.assertEqual(response.data["version"], self.original.version + 1)
        self.assertEqual(response.data["document_type"], CAC)

        current = LogisticsDocument.objects.filter(application=self.application, document_type=CAC, is_current=True)
        self.assertEqual(current.count(), 1)
        self.original.refresh_from_db()
        self.assertFalse(self.original.is_current)

        self.client.force_authenticate(self.reviewer)
        register = self.client.get(reverse("logistics-application-documents", args=[self.application.id])).data
        register_ids = [row["id"] for row in register if row["document_type"] == CAC and row["is_current"]]
        evidence_ids = [row["id"] for row in self.condition_data()["evidence"]]
        self.assertEqual(register_ids, [response.data["id"]])
        self.assertEqual(evidence_ids, [response.data["id"]])

    def test_upload_alone_does_not_resolve_or_reset_the_section(self):
        self.upload_evidence()
        self.condition.refresh_from_db()
        self.assertIsNone(self.condition.cleared_at)
        self.assertEqual(self.condition_data()["status"], "under_review")
        self.assertEqual(self.application.sections.get(key="corporate").status, "passed")
        self.assertEqual(self.resolve().status_code, 409)

    def test_rejected_evidence_keeps_condition_open_and_allows_resubmission(self):
        first = self.upload_evidence().data
        self.assertEqual(self.review_document(first["id"], "rejected", "Still unreadable").status_code, 200)
        self.assertEqual(self.condition_data()["status"], "evidence_rejected")
        self.assertEqual(self.resolve().status_code, 409)

        second = self.upload_evidence(name="cac-v3.pdf")
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(second.data["version"], first["version"] + 1)
        data = self.condition_data()
        self.assertEqual(data["status"], "under_review")
        self.assertEqual([row["version"] for row in data["evidence"]], [second.data["version"], first["version"]])

    def test_accepted_evidence_still_blocks_approval_until_resolved(self):
        document = self.upload_evidence().data
        self.review_document(document["id"], "verified")
        self.assertEqual(self.condition_data()["status"], "evidence_accepted")
        self.client.force_authenticate(self.reviewer)
        response = self.client.post(reverse("logistics-application-decide", args=[self.application.id]),
                                    {"status": "approved", "rationale": "All clear"}, format="json")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"]["code"], "conditions_not_cleared")

    def test_resolving_the_last_condition_records_who_why_and_which_version_then_allows_approval(self):
        restriction = ScopeRestriction.objects.create(company=self.company, service_scope="mineral haulage",
                                                      reason="Until the CAC is replaced", source_condition=self.condition)
        document = self.upload_evidence().data
        self.review_document(document["id"], "verified")
        response = self.resolve()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "resolved")
        self.assertEqual(str(response.data["cleared_by"]), str(self.reviewer.id))
        self.assertEqual(response.data["resolution_notes"], "Replacement CAC matches the registry.")
        self.assertEqual(str(response.data["resolved_document"]), document["id"])
        self.assertEqual(response.data["resolved_version"], document["version"])
        restriction.refresh_from_db()
        self.assertIsNotNone(restriction.resolved_at)
        self.assertTrue(AccountAuditEvent.objects.filter(event_type="logistics.condition_cleared").exists())

        self.client.force_authenticate(self.reviewer)
        response = self.client.post(reverse("logistics-application-decide", args=[self.application.id]),
                                    {"status": "approved", "rationale": "Condition resolved"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "approved")

    def test_resolution_is_refused_twice(self):
        document = self.upload_evidence().data
        self.review_document(document["id"], "verified")
        self.assertEqual(self.resolve().status_code, 200)
        self.assertEqual(self.resolve().status_code, 409)
        self.assertEqual(self.upload_evidence().status_code, 409)

    def test_only_reviewers_resolve_and_only_the_company_uploads(self):
        document = self.upload_evidence().data
        self.review_document(document["id"], "verified")
        self.assertEqual(self.resolve(user=self.owner).status_code, 403)
        self.assertEqual(self.resolve(user=self.regulator).status_code, 403)
        self.assertEqual(self.resolve(user=self.outsider).status_code, 404)
        self.assertEqual(self.upload_evidence(user=self.reviewer).status_code, 403)
        self.assertEqual(self.upload_evidence(user=self.outsider).status_code, 404)

    def test_wrong_document_type_for_the_condition_is_refused(self):
        response = self.upload_evidence(document_type="logistics_tax_documentation")
        self.assertEqual(response.status_code, 400)

    def test_old_review_route_accepts_json(self):
        document = self.upload_evidence().data
        self.review_document(document["id"], "verified")
        self.client.force_authenticate(self.reviewer)
        response = self.client.post(reverse("logistics-condition-review", args=[self.condition.id]),
                                    {"notes": "ok"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)


class ConditionLinkingTests(LogisticsTestCase):
    """Evidence that reaches the general register still ends up under its condition."""

    def setUp(self):
        super().setUp()
        self.application = self.complete_application(
            self.make_application(status="conditionally_approved", reviewer=self.reviewer))

    def make_condition(self, **extra):
        return ApprovalCondition.objects.create(
            application=self.application, title="Resubmit the CAC", description="Unreadable scan",
            due_date=timezone.localdate() + timedelta(days=7), **extra)

    def general_upload(self, **extra):
        self.client.force_authenticate(self.owner)
        return self.client.post(reverse("logistics-application-documents", args=[self.application.id]),
                                 {"domain": "corporate", "document_type": CAC, "title": "CAC", "file": pdf(), **extra},
                                 format="multipart")

    def test_general_upload_naming_the_condition_replaces_an_unlinked_document(self):
        condition = self.make_condition()
        response = self.general_upload(condition=str(condition.id))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(str(response.data["condition"]), str(condition.id))

    def test_general_upload_links_to_the_one_condition_asking_for_that_type(self):
        condition = self.make_condition(requested_document_type=CAC, domain="corporate")
        response = self.general_upload()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(str(response.data["condition"]), str(condition.id))

    def test_reviewer_links_evidence_that_arrived_unlinked_then_resolves(self):
        condition = self.make_condition()
        self.application.status = "awaiting_information"
        self.application.save(update_fields=["status"])
        uploaded = self.general_upload()
        self.assertEqual(uploaded.status_code, 201, uploaded.data)
        self.assertIsNone(uploaded.data["condition"])

        self.client.force_authenticate(self.owner)
        response = self.client.post(reverse("logistics-condition-link-evidence", args=[condition.id]),
                                    {"document": uploaded.data["id"]}, format="json")
        self.assertEqual(response.status_code, 403)

        self.client.force_authenticate(self.reviewer)
        response = self.client.post(reverse("logistics-condition-link-evidence", args=[condition.id]),
                                    {"document": uploaded.data["id"]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row["id"] for row in response.data["evidence"]], [uploaded.data["id"]])

        self.client.post(reverse("logistics-document-review", args=[uploaded.data["id"]]),
                         {"status": "verified", "notes": "Readable"}, format="json")
        response = self.client.post(reverse("logistics-condition-resolve", args=[condition.id]),
                                    {"notes": "Resolved"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def test_link_refuses_a_document_from_another_application(self):
        condition = self.make_condition()
        other_company = LogisticsCompany.objects.create(
            organisation=self.other_org, contact_name="Other", contact_email="ops@other.example",
            contact_phone="+2348000000001", services=["general freight"])
        other = LogisticsApplication.objects.create(company=other_company, created_by=self.outsider)
        stray = self.add_document(other, "corporate", document_type="stray", uploaded_by=self.outsider)
        self.client.force_authenticate(self.reviewer)
        response = self.client.post(reverse("logistics-condition-link-evidence", args=[condition.id]),
                                    {"document": str(stray.id)}, format="json")
        self.assertEqual(response.status_code, 409)

    def test_new_condition_records_requested_type_section_and_instructions(self):
        self.application.status = "under_review"
        self.application.save(update_fields=["status"])
        self.client.force_authenticate(self.reviewer)
        response = self.client.post(
            reverse("logistics-application-conditions", args=[self.application.id]),
            {"title": "Resubmit the CAC", "description": "Unreadable", "due_date": str(timezone.localdate() + timedelta(days=7)),
             "requested_document_type": CAC, "instructions": "Upload a colour scan of all pages."},
            format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["domain"], "corporate")
        self.assertEqual(response.data["status"], "open")
        self.assertEqual(response.data["instructions"], "Upload a colour scan of all pages.")
