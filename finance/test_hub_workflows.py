from datetime import timedelta

from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APITestCase

from accounts.models import User
from finance.models import (
    FinanceCaseRequest,
    FinanceComplianceCase,
    FinanceEligibilityRecord,
    FinanceInstitution,
    FinanceInstitutionApplication,
    FinanceInstitutionClassification,
    FinanceInstitutionMember,
    FinanceInstitutionRole,
    FinanceInstitutionStatus,
    FinanceReviewerAppointment,
    FinanceReviewerRole,
)
from finance.views import FINANCE_ACTION_ROLES, FINANCE_STEPS, finance_member_for
from organisations.models import MembershipRole, Organisation, OrganisationMembership


class FinanceHubWorkflowTests(APITestCase):
    def make_institution(self, name, status=FinanceInstitutionStatus.VERIFIED):
        org = Organisation.objects.create(name=name, organisation_type="financing_institution")
        institution = FinanceInstitution.objects.create(
            organisation=org,
            classification=FinanceInstitutionClassification.values[0],
            status=status,
        )
        return institution

    def make_member(self, institution, role, email):
        user = User.objects.create_user(email, "Password-2026!")
        org_member = OrganisationMembership.objects.create(
            organisation=institution.organisation,
            user=user,
            role=MembershipRole.ADMIN if role == FinanceInstitutionRole.ADMIN else MembershipRole.MEMBER,
            is_active=True,
        )
        member = FinanceInstitutionMember.objects.create(
            institution=institution,
            membership=org_member,
            user=user,
            role=role,
            status=FinanceInstitutionMember.Status.APPROVED,
            appointment_evidence=["test appointment"],
        )
        return user, member

    def test_each_application_step_rejects_incomplete_step_data(self):
        for step, (name, _required) in enumerate(FINANCE_STEPS, start=1):
            with self.subTest(step=step, name=name):
                user = User.objects.create_user(f"step{step}@example.com", "Password-2026!")
                completed = [item[0] for item in FINANCE_STEPS[:step - 1]]
                application = FinanceInstitutionApplication.objects.create(
                    applicant=user,
                    completed_steps=completed,
                    data={"classification": FinanceInstitutionClassification.values[0]},
                )
                self.client.force_authenticate(user)
                payload = {"step": step, "data": {}}
                if step == 9:
                    payload["personnel"] = [{}]
                response = self.client.patch("/api/v1/finance/applications/current/", payload, format="json")
                self.assertEqual(response.status_code, 400)
                application.refresh_from_db()
                self.assertEqual(application.completed_steps, completed)

    def test_all_finance_role_action_refusals_follow_the_permission_matrix(self):
        institution = self.make_institution("Role matrix bank")
        for index, role in enumerate(FinanceInstitutionRole.values):
            user, member = self.make_member(institution, role, f"role{index}@example.com")
            for action, allowed_roles in FINANCE_ACTION_ROLES.items():
                with self.subTest(role=role, action=action):
                    if role in allowed_roles:
                        self.assertEqual(finance_member_for(user, institution.organisation_id, action), member)
                    else:
                        with self.assertRaises(PermissionDenied):
                            finance_member_for(user, institution.organisation_id, action)

    def test_institution_routes_accept_organisation_id_and_isolate_other_institutions(self):
        first = self.make_institution("First bank")
        second = self.make_institution("Second bank")
        first_user, _ = self.make_member(first, FinanceInstitutionRole.ADMIN, "first-admin@example.com")
        self.make_member(second, FinanceInstitutionRole.ADMIN, "second-admin@example.com")
        self.client.force_authenticate(first_user)
        for endpoint in ("invitations", "authority", "products"):
            own = self.client.get(f"/api/v1/finance/institutions/{first.organisation_id}/{endpoint}/")
            other = self.client.get(f"/api/v1/finance/institutions/{second.organisation_id}/{endpoint}/")
            with self.subTest(endpoint=endpoint):
                self.assertEqual(own.status_code, 200)
                self.assertEqual(other.status_code, 403)

    def test_members_can_create_invitations_authority_and_products_with_organisation_id(self):
        institution = self.make_institution("Writable route bank")
        admin, _ = self.make_member(institution, FinanceInstitutionRole.ADMIN, "route-admin@example.com")
        committee, committee_member = self.make_member(institution, FinanceInstitutionRole.COMMITTEE, "committee@example.com")
        self.client.force_authenticate(admin)

        invitation = self.client.post(
            f"/api/v1/finance/institutions/{institution.organisation_id}/invitations/",
            {"email": "new-member@example.com", "role": FinanceInstitutionRole.OBSERVER}, format="json",
        )
        self.assertEqual(invitation.status_code, 201)

        product = self.client.post(
            f"/api/v1/finance/institutions/{institution.organisation_id}/products/",
            {"name": "Trade line", "instrument": "Trade finance", "minimumUsd": "100", "maximumUsd": "10000",
             "maximumTenorDays": 90, "delegatedAuthorityUsd": "5000"}, format="json",
        )
        self.assertEqual(product.status_code, 201)

        authority = self.client.post(
            f"/api/v1/finance/institutions/{institution.organisation_id}/authority/",
            {"userId": str(committee.id), "amount": "5000", "expiresAt": (timezone.now() + timedelta(days=30)).isoformat(), "reason": "Test delegation"},
            format="json",
        )
        self.assertEqual(authority.status_code, 201)

    def test_compliance_assign_request_and_decision_use_defined_statuses(self):
        staff = User.objects.create_user("staff@example.com", "Password-2026!", is_staff=True, is_superuser=True)
        applicant = User.objects.create_user("applicant@example.com", "Password-2026!")
        reviewer = User.objects.create_user("reviewer@example.com", "Password-2026!")
        institution = self.make_institution("Review bank", status=FinanceInstitutionStatus.SUBMITTED)
        application = FinanceInstitutionApplication.objects.create(
            applicant=applicant, institution=institution, status=FinanceInstitutionStatus.SUBMITTED,
            submitted_at=timezone.now(),
        )
        case = FinanceComplianceCase.objects.create(
            application=application, institution=institution, name=institution.organisation.name,
            classification=institution.classification, jurisdiction="NG", status=FinanceInstitutionStatus.SUBMITTED,
            submitted_at=timezone.now(), deadline=timezone.localdate() + timedelta(days=14),
        )
        FinanceReviewerAppointment.objects.create(
            user=reviewer, job_title="Intake officer", role=FinanceReviewerRole.INTAKE,
            scope_all_cases=True, authority=FinanceReviewerAppointment.Authority.REVIEW,
            ends_at=timezone.now() + timedelta(days=30), status=FinanceReviewerAppointment.Status.APPROVED,
            appointed_by=staff, approved_by=staff,
        )
        self.client.force_authenticate(staff)
        url = f"/api/v1/finance/compliance/cases/{case.id}/"
        assign = self.client.post(url, {"action": "assign", "reviewerId": str(reviewer.id)}, format="json")
        self.assertEqual(assign.status_code, 200)
        self.assertEqual(assign.data["status"], FinanceInstitutionStatus.PRELIMINARY)

        request_response = self.client.post(url, {
            "action": "request", "subject": "Updated licence", "detail": "Upload the current licence.",
        }, format="json")
        self.assertEqual(request_response.status_code, 200)
        self.assertEqual(request_response.data["status"], FinanceInstitutionStatus.INFORMATION_REQUIRED)
        self.assertEqual(FinanceCaseRequest.objects.filter(case=case).count(), 1)

        decision = self.client.post(url, {"action": "decide", "outcome": FinanceInstitutionStatus.REJECTED}, format="json")
        self.assertEqual(decision.status_code, 200)
        application.refresh_from_db()
        institution.refresh_from_db()
        self.assertEqual(application.status, FinanceInstitutionStatus.REJECTED)
        self.assertEqual(institution.status, FinanceInstitutionStatus.REJECTED)
        self.assertEqual(FinanceEligibilityRecord.objects.filter(case=case).count(), 1)
