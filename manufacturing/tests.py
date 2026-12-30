from datetime import timedelta

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts import totp
from accounts.models import AuthenticatorDevice, User
from manufacturing.models import (
    ManufacturingApplication, ProfessionalApplication, ProfessionalEligibilityRecord,
)
from manufacturing.permissions import APPROVER, HEAD, current_role


class ManufacturingReviewFixTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user("staff-mfg@example.com", "Password-2026!", is_staff=True)
        self.applicant = User.objects.create_user("applicant-mfg@example.com", "Password-2026!")
        self.application = ManufacturingApplication.objects.create(
            institution_name="North Forge Manufacturing", location="Lagos", classification="Manufacturer",
            owner=self.applicant,
        )

    def enable_mfa(self, user):
        return AuthenticatorDevice.objects.create(
            user=user, secret=totp.generate_secret(), confirmed_at=timezone.now(),
        )

    def grant_role(self, user, role):
        application = ProfessionalApplication.objects.create(
            user=user, role=role, classification="Beldium compliance personnel",
            institution="Beldium", jurisdiction="Nigeria", status="Approved",
        )
        return ProfessionalEligibilityRecord.objects.create(
            application=application, user=user, role=role, jurisdiction="Nigeria", status="Approved",
            valid_until=timezone.localdate() + timedelta(days=60), approver=self.staff,
            version=application.version, rationale="Test appointment.",
        )

    def test_senior_approver_can_open_application_eligibility(self):
        senior = User.objects.create_user("senior-mfg@example.com", "Password-2026!")
        self.enable_mfa(senior)
        self.grant_role(senior, APPROVER)
        self.client.force_authenticate(senior)
        response = self.client.get(f"/api/v1/manufacturing/compliance/applications/{self.application.id}/eligibility/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, [])

    def test_staff_can_bootstrap_first_head_and_senior_but_regular_users_cannot(self):
        head = User.objects.create_user("head-mfg@example.com", "Password-2026!")
        self.enable_mfa(head)
        endpoint = "/api/v1/manufacturing/compliance/professionals/bootstrap/"
        payload = {"email": head.email, "role": HEAD, "jurisdiction": "Nigeria"}
        self.client.force_authenticate(self.applicant)
        self.assertEqual(self.client.post(endpoint, payload, format="json").status_code, 403)

        self.client.force_authenticate(self.staff)
        response = self.client.post(endpoint, payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(current_role(head), HEAD)
        duplicate = self.client.post(endpoint, payload, format="json")
        self.assertEqual(duplicate.status_code, 400)

        senior = User.objects.create_user("senior-bootstrap@example.com", "Password-2026!")
        self.enable_mfa(senior)
        response = self.client.post(endpoint, {"email": senior.email, "role": APPROVER, "jurisdiction": "Nigeria"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(current_role(senior), APPROVER)

    def test_register_record_ignores_requested_verified_status(self):
        head = User.objects.create_user("register-head@example.com", "Password-2026!")
        self.enable_mfa(head)
        self.grant_role(head, HEAD)
        self.client.force_authenticate(head)
        response = self.client.post(
            "/api/v1/manufacturing/compliance/registers/assessments/",
            {"application": str(self.application.id), "name": "Corporate review", "area": "Corporate verification", "status": "Verified"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "Under review")

