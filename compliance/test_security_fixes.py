"""Vetting fixes from the December 2026 security review.

1. A verified company's name, registration number, tax ID and address cannot
   be rewritten by a new draft application, from either the compliance forms
   or the participant onboarding forms. Staff still can.
2. Vetting uploads are checked by their own bytes, not by the type the
   browser claims.
"""
import shutil
import tempfile

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import User
from compliance.models import ApplicationStatus, ComplianceApplication, ComplianceDocument
from onboarding.models import ParticipantApplication
from organisations.models import Organisation

MEDIA = tempfile.mkdtemp()
PASSWORD = "SafePassword-2026!"

ORGANISATION_SECTION = {
    "name": "Assurance Ltd", "organisation_type": "compliance_partner",
    "registration_number": "RC-90001", "tax_identifier": "TIN-90001",
    "year_established": 2020, "website": "https://assurance.example.com",
    "registered_address": "Abuja", "operating_address": "Abuja",
    "country": "Nigeria", "state": "FCT", "lga": "AMAC",
}


def error_code(response):
    return (response.data.get("error") or {}).get("code")


@override_settings(
    MEDIA_ROOT=MEDIA,
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class SecurityFixTestCase(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user("owner@example.com", PASSWORD, email_verified_at=timezone.now())
        self.admin = User.objects.create_superuser("admin@example.com", PASSWORD)
        self.client.force_authenticate(self.owner)
        response = self.client.post(reverse("organisation-list"), {
            "name": "Assurance Ltd", "organisation_type": "compliance_partner", "registration_number": "RC-90001",
        })
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.organisation = Organisation.objects.get(id=response.data["id"])


class VerifiedCompanyLockTests(SecurityFixTestCase):
    def setUp(self):
        super().setUp()
        Organisation.objects.filter(pk=self.organisation.pk).update(
            verification_status="verified", verified_at=timezone.now(),
            tax_identifier="TIN-90001", address="Abuja", country="Nigeria", state="FCT",
        )
        self.organisation.refresh_from_db()
        self.application = ComplianceApplication.objects.create(organisation=self.organisation, created_by=self.owner)

    def save_organisation(self, user, **changes):
        self.client.force_authenticate(user)
        return self.client.patch(
            reverse("compliance-application-organisation-section", args=[self.application.id]),
            {"data": {**ORGANISATION_SECTION, **changes}}, format="json",
        )

    def test_owner_cannot_rename_a_verified_company(self):
        response = self.save_organisation(self.owner, name="Someone Else Ltd")
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        self.assertEqual(error_code(response), "change_request_required")
        self.organisation.refresh_from_db()
        self.assertEqual(self.organisation.name, "Assurance Ltd")
        self.application.refresh_from_db()
        self.assertNotEqual(self.application.organisation_profile.get("name"), "Someone Else Ltd")

    def test_owner_cannot_change_registration_number_tax_id_or_address(self):
        for field, value in [
            ("registration_number", "RC-11111"), ("tax_identifier", "TIN-11111"), ("registered_address", "Kano"),
        ]:
            with self.subTest(field=field):
                response = self.save_organisation(self.owner, **{field: value})
                self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        self.organisation.refresh_from_db()
        self.assertEqual(
            (self.organisation.registration_number, self.organisation.tax_identifier, self.organisation.address),
            ("RC-90001", "TIN-90001", "Abuja"),
        )

    def test_owner_can_resave_the_same_details_and_change_the_website(self):
        response = self.save_organisation(self.owner, website="https://new.example.com")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.organisation.refresh_from_db()
        self.assertEqual(self.organisation.website, "https://new.example.com")

    def test_staff_can_still_correct_a_verified_company(self):
        response = self.save_organisation(self.admin, name="Assurance Nigeria Ltd")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.organisation.refresh_from_db()
        self.assertEqual(self.organisation.name, "Assurance Nigeria Ltd")

    def test_an_unverified_company_can_still_be_edited(self):
        Organisation.objects.filter(pk=self.organisation.pk).update(verification_status="under_review")
        response = self.save_organisation(self.owner, name="Assurance Partners Ltd")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_onboarding_company_section_cannot_rewrite_a_verified_company(self):
        owner = User.objects.create_user("owner@jos.test", PASSWORD)
        self.client.force_authenticate(owner)
        created = self.client.post(reverse("participant-application-list"), {"sector": "processing", "name": "Jos Processing Ltd"})
        self.assertEqual(created.status_code, 201, created.data)
        application = ParticipantApplication.objects.get(pk=created.data["id"])
        organisation = application.organisation
        Organisation.objects.filter(pk=organisation.pk).update(verification_status="verified")
        url = reverse("participant-application-step", args=[application.id, 1])

        renamed = self.client.patch(url, {"registeredName": "Different Ltd", "cacNumber": "RC-NEW"}, format="json")
        self.assertEqual(renamed.status_code, status.HTTP_409_CONFLICT, renamed.data)
        self.assertEqual(error_code(renamed), "change_request_required")
        organisation.refresh_from_db()
        self.assertEqual(organisation.name, "Jos Processing Ltd")

        same = self.client.patch(url, {"registeredName": "Jos Processing Ltd", "cacNumber": "", "businessPhone": "+2348012345678"}, format="json")
        self.assertEqual(same.status_code, status.HTTP_200_OK, same.data)
        organisation.refresh_from_db()
        self.assertEqual(organisation.name, "Jos Processing Ltd")
        self.assertEqual(organisation.registration_number, "")
        self.assertEqual(organisation.phone_number, "+2348012345678")


class UploadTypeTests(SecurityFixTestCase):
    def setUp(self):
        super().setUp()
        self.application = ComplianceApplication.objects.create(
            organisation=self.organisation, status=ApplicationStatus.UNDER_REVIEW,
        )
        self.client.force_authenticate(self.admin)
        requested = self.client.post(
            reverse("compliance-application-request-document", args=[self.application.id]),
            {"document_type": "insurance", "title": "Insurance", "request_message": "Upload current cover."},
        )
        self.assertEqual(requested.status_code, status.HTTP_201_CREATED)
        self.client.force_authenticate(self.owner)

    def upload(self, name, content, content_type):
        return self.client.post(
            reverse("compliance-application-documents", args=[self.application.id]),
            {"document_type": "insurance", "title": "Insurance",
             "file": SimpleUploadedFile(name, content, content_type=content_type)},
            format="multipart",
        )

    def test_a_real_pdf_is_accepted(self):
        response = self.upload("insurance.pdf", b"%PDF-1.4 test", "application/pdf")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_real_png_is_accepted(self):
        response = self.upload("scan.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_html_claiming_to_be_a_pdf_is_refused(self):
        response = self.upload("insurance.pdf", b"<html><script>alert(1)</script></html>", "application/pdf")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(ComplianceDocument.objects.get().status, ComplianceDocument.Status.REQUESTED)

    def test_svg_claiming_to_be_a_png_is_refused(self):
        response = self.upload("scan.png", b"<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>", "image/png")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)

    def test_a_pdf_named_as_a_web_page_is_refused(self):
        response = self.upload("insurance.html", b"%PDF-1.4 test", "application/pdf")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)

    def test_a_png_claiming_to_be_a_pdf_is_refused(self):
        response = self.upload("insurance.pdf", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "application/pdf")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)

    def test_a_program_is_refused(self):
        response = self.upload("insurance.pdf", b"MZ\x90\x00" + b"\x00" * 16, "application/pdf")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
