"""QC-02: application documents go from the browser straight to storage.

S3 is not available in tests, so the presigned form is stubbed and the
browser's upload is simulated by writing the bytes to the test storage under
the key the API handed out. Everything the API itself checks runs for real.
"""
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import User
from compliance.direct_uploads import clean_expired_uploads
from compliance.models import ApplicationStatus, ComplianceApplication, ComplianceDocument, PendingDocumentUpload
from organisations.models import MembershipRole, Organisation, OrganisationMembership

PDF = b"%PDF-1.4 accreditation certificate"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
EXE = b"MZ" + b"\x00" * 64

MEDIA = tempfile.mkdtemp(prefix="beldium-direct-uploads-")


def fake_form(key, content_type, max_size):
    return {"url": "https://bucket.s3.amazonaws.com/", "fields": {"key": key, "Content-Type": content_type}}


@override_settings(MEDIA_ROOT=MEDIA, PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
@patch("compliance.direct_uploads.presigned_post", side_effect=fake_form)
@patch("compliance.direct_uploads.enabled", return_value=True)
class DirectUploadTests(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        self.owner = User.objects.create_user("owner@lab.test", "pw", email_verified_at=timezone.now())
        self.staff = User.objects.create_user("staff@lab.test", "pw", email_verified_at=timezone.now())
        self.outsider = User.objects.create_user("outsider@else.test", "pw", email_verified_at=timezone.now())
        self.org = Organisation.objects.create(name="Lagos Assay Lab", organisation_type="laboratory")
        OrganisationMembership.objects.create(organisation=self.org, user=self.owner, role=MembershipRole.OWNER)
        OrganisationMembership.objects.create(organisation=self.org, user=self.staff, role=MembershipRole.MEMBER)
        other = Organisation.objects.create(name="Other Lab", organisation_type="laboratory")
        OrganisationMembership.objects.create(organisation=other, user=self.outsider, role=MembershipRole.OWNER)
        self.application = ComplianceApplication.objects.create(
            organisation=self.org, created_by=self.owner, sector="quality",
            quality_profile={"organisation": {"legal_name": "Lagos Assay Lab"}},
        )

    def start(self, user=None, **overrides):
        self.client.force_authenticate(user or self.owner)
        body = {
            "document_type": "qc_accreditation_certificate",
            "file_name": "certificate.pdf",
            "content_type": "application/pdf",
            "size": len(PDF),
            **overrides,
        }
        return self.client.post(
            reverse("compliance-application-start-document-upload", args=[self.application.id]), body, format="json"
        )

    def complete(self, upload_id, user=None):
        self.client.force_authenticate(user or self.owner)
        return self.client.post(
            reverse("compliance-application-complete-document-upload", args=[self.application.id, upload_id])
        )

    def browser_sends(self, started, content=PDF):
        default_storage.save(started.data["fields"]["key"], ContentFile(content))

    def test_start_returns_a_form_locked_to_one_key(self, *_):
        response = self.start()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["mode"], "direct")
        self.assertEqual(response.data["max_size"], 10 * 1024 * 1024)
        pending = PendingDocumentUpload.objects.get(id=response.data["upload_id"])
        self.assertEqual(response.data["fields"]["key"], pending.key)
        self.assertTrue(pending.key.startswith("compliance/documents/"))
        self.assertTrue(pending.key.endswith("/certificate.pdf"))
        self.assertLessEqual(len(pending.key), 100)
        # Nothing on the application changes until the upload finishes.
        self.assertFalse(self.application.documents.exists())

    def test_full_upload_attaches_the_document_as_submitted(self, *_):
        started = self.start()
        self.browser_sends(started)
        finished = self.complete(started.data["upload_id"])
        self.assertEqual(finished.status_code, status.HTTP_201_CREATED, finished.data)
        document = ComplianceDocument.objects.get(id=finished.data["id"])
        self.assertEqual(document.title, "Accreditation Certificate")
        self.assertEqual(document.status, ComplianceDocument.Status.SUBMITTED)
        self.assertEqual(document.file.name, started.data["fields"]["key"])
        self.assertEqual(finished.data["original_name"], "certificate.pdf")
        # The reviewer's download serves the same bytes.
        with document.file.open("rb") as stored:
            self.assertEqual(stored.read(), PDF)

    def test_finishing_twice_returns_the_same_document(self, *_):
        started = self.start()
        self.browser_sends(started)
        first = self.complete(started.data["upload_id"])
        again = self.complete(started.data["upload_id"])
        self.assertEqual(again.status_code, 200)
        self.assertEqual(first.data["id"], again.data["id"])
        self.assertEqual(self.application.documents.count(), 1)

    def test_a_retried_upload_replaces_rather_than_duplicates(self, *_):
        first = self.start()
        self.browser_sends(first)
        self.complete(first.data["upload_id"])
        second = self.start(file_name="certificate-v2.pdf")
        self.browser_sends(second)
        replaced = self.complete(second.data["upload_id"])
        self.assertEqual(replaced.status_code, 200)
        self.assertEqual(self.application.documents.count(), 1)
        self.assertEqual(replaced.data["original_name"], "certificate-v2.pdf")

    def test_replacing_a_rejected_document_resets_the_review(self, *_):
        ComplianceDocument.objects.create(
            application=self.application, document_type="qc_accreditation_certificate", title="Accreditation Certificate",
            status=ComplianceDocument.Status.REJECTED, review_notes="Expired", reviewed_by=self.outsider,
            reviewed_at=timezone.now(),
        )
        started = self.start()
        self.browser_sends(started)
        response = self.complete(started.data["upload_id"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "submitted")
        self.assertEqual(response.data["review_notes"], "")
        self.assertIsNone(response.data["reviewed_at"])

    def test_finishing_before_the_file_arrives_is_refused_and_can_be_retried(self, *_):
        started = self.start()
        early = self.complete(started.data["upload_id"])
        self.assertEqual(early.status_code, 400)
        self.assertEqual(early.data["error"]["code"], "upload_not_received")
        self.browser_sends(started)
        self.assertEqual(self.complete(started.data["upload_id"]).status_code, 201)

    def test_bytes_that_do_not_match_the_type_are_refused_and_deleted(self, *_):
        for content, overrides in (
            (EXE, {}),
            (PNG, {}),
        ):
            with self.subTest(content=content[:4]):
                started = self.start(**overrides)
                self.browser_sends(started, content)
                response = self.complete(started.data["upload_id"])
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["error"]["code"], "validation_error")
                self.assertFalse(default_storage.exists(started.data["fields"]["key"]))
        self.assertFalse(self.application.documents.exists())

    def test_infected_file_is_refused_and_deleted(self, *_):
        started = self.start()
        self.browser_sends(started)
        with patch("compliance.direct_uploads.inspect_upload", return_value={
            "sha256": "x", "size": len(PDF), "sniffed_type": "application/pdf", "scan_status": "infected",
        }):
            response = self.complete(started.data["upload_id"])
        self.assertEqual(response.data["error"]["code"], "upload_infected")
        self.assertFalse(default_storage.exists(started.data["fields"]["key"]))

    def test_start_refuses_bad_size_type_or_name(self, *_):
        for overrides, field in (
            ({"size": 10 * 1024 * 1024 + 1}, "size"),
            ({"size": 0}, "size"),
            ({"content_type": "application/zip"}, "content_type"),
            ({"file_name": "setup.exe"}, "file_name"),
        ):
            with self.subTest(field=field):
                response = self.start(**overrides)
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.data["error"]["details"])
        self.assertFalse(PendingDocumentUpload.objects.exists())

    def test_start_refuses_a_document_that_was_not_requested(self, *_):
        response = self.start(document_type="something_else")
        self.assertEqual(response.data["error"]["code"], "unknown_document_type")

    def test_member_without_edit_role_and_outsider_are_refused(self, *_):
        self.assertEqual(self.start(user=self.staff).status_code, 403)
        self.assertIn(self.start(user=self.outsider).status_code, (403, 404))

    def test_only_the_person_who_started_may_finish(self, *_):
        started = self.start()
        self.browser_sends(started)
        admin = User.objects.create_user("admin@lab.test", "pw", email_verified_at=timezone.now())
        OrganisationMembership.objects.create(organisation=self.org, user=admin, role=MembershipRole.ADMIN)
        self.assertEqual(self.complete(started.data["upload_id"], user=admin).status_code, 403)
        self.assertIn(self.complete(started.data["upload_id"], user=self.outsider).status_code, (403, 404))

    def test_verified_application_is_closed_to_uploads(self, *_):
        self.application.status = ApplicationStatus.VERIFIED
        self.application.save(update_fields=["status"])
        self.assertIn(self.start().status_code, (403, 409))

    def test_server_mode_when_files_are_not_in_s3(self, enabled, *_):
        enabled.return_value = False
        response = self.start()
        self.assertEqual(response.data, {"mode": "server"})
        self.assertFalse(PendingDocumentUpload.objects.exists())

    def test_cleanup_removes_only_stale_unfinished_uploads(self, *_):
        stale = self.start()
        self.browser_sends(stale)
        done = self.start(document_type="qc_tin", file_name="tin.pdf")
        self.browser_sends(done)
        self.complete(done.data["upload_id"])
        fresh = self.start(document_type="qc_accreditation_scope", file_name="scope.pdf")
        PendingDocumentUpload.objects.filter(id__in=[stale.data["upload_id"], done.data["upload_id"]]).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        self.assertEqual(clean_expired_uploads(), 1)
        self.assertFalse(PendingDocumentUpload.objects.filter(id=stale.data["upload_id"]).exists())
        self.assertFalse(default_storage.exists(stale.data["fields"]["key"]))
        # The finished one keeps its file, which is now the document.
        self.assertTrue(default_storage.exists(done.data["fields"]["key"]))
        self.assertTrue(PendingDocumentUpload.objects.filter(id=fresh.data["upload_id"]).exists())
