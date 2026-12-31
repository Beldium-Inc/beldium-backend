from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts import totp
from accounts.models import AuthenticatorDevice
from accounts.models import User
from insurance.models import (
    InsuranceApplication, InsuranceApplicationStatus, InsuranceClaim, InsuranceClaimPayment,
    InsuranceComplianceAppeal, InsuranceComplianceCase, InsuranceFamily, InsuranceInstitutionMember,
    InsuranceInstitutionProfile, InsuranceOpportunity, InsurancePolicy, InsurancePremiumRecord,
    InsuranceProfessionalProfile,
    InsuranceQuote, InsuranceRole, InsuranceReviewerAppointment,
)
from organisations.models import Organisation
from organisations.rights import build_me


class InsuranceServicingTests(APITestCase):
    def setUp(self):
        self.org = Organisation.objects.create(name="Test insurer", organisation_type="insurance_institution")
        self.institution = InsuranceInstitutionProfile.objects.create(
            organisation=self.org, classification="General insurance company", family=InsuranceFamily.INSURER,
            status=InsuranceInstitutionProfile.Status.APPROVED,
        )
        self.policy_admin = User.objects.create_user("policy@example.com", "Password-2026!")
        self.finance_user = User.objects.create_user("finance@example.com", "Password-2026!")
        InsuranceInstitutionMember.objects.create(institution=self.institution, user=self.policy_admin,
            role=InsuranceRole.POLICY_ADMIN, status=InsuranceInstitutionMember.Status.ACTIVE)
        InsuranceInstitutionMember.objects.create(institution=self.institution, user=self.finance_user,
            role=InsuranceRole.FINANCE, status=InsuranceInstitutionMember.Status.ACTIVE)
        opportunity = InsuranceOpportunity.objects.create(transaction_reference="TX-1", source_event_id="event-1")
        quote = InsuranceQuote.objects.create(opportunity=opportunity, institution=self.institution, currency="USD",
            premium=Decimal("100.00"), limit=Decimal("1000.00"), valid_until=timezone.localdate()+timedelta(days=10),
            status=InsuranceQuote.Status.ACCEPTED, created_by=self.policy_admin)
        self.policy = InsurancePolicy.objects.create(quote=quote, policy_number="POL-1", currency="USD",
            premium=Decimal("100.00"), limit=Decimal("1000.00"), starts_on=timezone.localdate(),
            ends_on=timezone.localdate()+timedelta(days=365), status=InsurancePolicy.Status.ISSUED)
        InsurancePremiumRecord.objects.create(policy=self.policy, kind=InsurancePremiumRecord.Kind.DUE,
            amount=Decimal("100.00"), currency="USD", reference="DUE-POL-1", recorded_by=self.policy_admin)

    def test_policy_activates_only_after_full_premium_is_recorded(self):
        self.client.force_authenticate(self.policy_admin)
        url = f"/api/v1/insurance/policies/{self.policy.id}/"
        response = self.client.patch(url, {"action": "activate"}, format="json")
        self.assertEqual(response.status_code, 400)

        self.client.force_authenticate(self.finance_user)
        response = self.client.post(f"/api/v1/insurance/policies/{self.policy.id}/premiums/", {
            "kind": "Received", "amount": "100.00", "reference": "RCPT-1",
        }, format="json")
        self.assertEqual(response.status_code, 201)

        self.client.force_authenticate(self.policy_admin)
        response = self.client.patch(url, {"action": "activate"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.status, InsurancePolicy.Status.ACTIVE)

    def test_claim_payments_cannot_exceed_approval_and_settle_when_fully_paid(self):
        claim = InsuranceClaim.objects.create(policy=self.policy, reference="CLM-1", amount_claimed=Decimal("100.00"),
            amount_approved=Decimal("80.00"), currency="USD", status=InsuranceClaim.Status.APPROVED,
            reserve=Decimal("80.00"), created_by=self.policy_admin)
        self.client.force_authenticate(self.finance_user)
        url = f"/api/v1/insurance/claims/{claim.id}/payments/"
        response = self.client.post(url, {"amount": "80.01", "reference": "PAY-1"}, format="json")
        self.assertEqual(response.status_code, 400)
        response = self.client.post(url, {"amount": "80.00", "reference": "PAY-2"}, format="json")
        self.assertEqual(response.status_code, 201)
        claim.refresh_from_db()
        self.assertEqual(claim.status, InsuranceClaim.Status.SETTLED)
        self.assertEqual(claim.reserve, Decimal("0.00"))
        self.assertEqual(InsuranceClaimPayment.objects.filter(claim=claim).count(), 1)


class InsuranceComplianceReviewTests(APITestCase):
    def setUp(self):
        self.staff = User.objects.create_user("staff-review@example.com", "Password-2026!", is_staff=True)
        self.applicant = User.objects.create_user("applicant-review@example.com", "Password-2026!")
        self.reviewer = User.objects.create_user("reviewer@example.com", "Password-2026!")
        self.other_reviewer = User.objects.create_user("other-reviewer@example.com", "Password-2026!")
        self.senior = User.objects.create_user("senior@example.com", "Password-2026!")
        self.appeals = User.objects.create_user("appeals@example.com", "Password-2026!")
        self.outsider = User.objects.create_user("outsider@example.com", "Password-2026!")
        self.application = InsuranceApplication.objects.create(
            applicant=self.applicant, pathway=InsuranceApplication.Pathway.INSTITUTION,
            status=InsuranceApplicationStatus.INTAKE,
        )
        self.case = InsuranceComplianceCase.objects.create(application=self.application, assigned_reviewer=self.reviewer)
        self.other_application = InsuranceApplication.objects.create(
            applicant=self.outsider, pathway=InsuranceApplication.Pathway.INSTITUTION,
            status=InsuranceApplicationStatus.INTAKE,
        )
        self.other_case = InsuranceComplianceCase.objects.create(application=self.other_application)
        self.appoint(self.reviewer, "Insurance Compliance Reviewer", [self.case])
        self.appoint(self.other_reviewer, "Insurance Compliance Reviewer", [self.other_case])
        self.appoint(self.senior, "Senior Insurance Compliance Approver", [self.case])
        self.appoint(self.appeals, "Insurance Appeals Officer", [self.case])

    def appoint(self, user, role, cases):
        return InsuranceReviewerAppointment.objects.create(
            reviewer=user, role=role, invited_by=self.staff,
            scope_all_cases=False, case_ids=[str(case.pk) for case in cases],
        )

    def enable_mfa(self, user):
        return AuthenticatorDevice.objects.create(
            user=user, secret=totp.generate_secret(), confirmed_at=timezone.now(),
        )

    def code(self, device):
        return totp.code_at_step(device.secret, totp.current_step() + 1)

    def case_url(self, case=None):
        return f"/api/v1/insurance/compliance/cases/{(case or self.case).id}/"

    def test_case_scope_hides_other_cases_and_reviewer_cannot_self_assign(self):
        self.client.force_authenticate(self.reviewer)
        listing = self.client.get("/api/v1/insurance/compliance/cases/")
        self.assertEqual([item["id"] for item in listing.data], [str(self.case.id)])
        self.assertEqual(self.client.get(self.case_url(self.other_case)).status_code, 403)
        response = self.client.post(self.case_url(), {"action": "assign", "reviewerId": str(self.reviewer.id)}, format="json")
        self.assertEqual(response.status_code, 403)

    def test_assigned_reviewer_cannot_make_final_decision_and_scoped_senior_can(self):
        self.client.force_authenticate(self.reviewer)
        refused = self.client.post(self.case_url(), {"action": "decision", "outcome": "Approved", "reason": "reviewed"}, format="json")
        self.assertEqual(refused.status_code, 403)

        self.client.force_authenticate(self.staff)
        staff_refused = self.client.post(self.case_url(), {"action": "decision", "outcome": "Approved", "reason": "staff"}, format="json")
        self.assertEqual(staff_refused.status_code, 403)

        device = self.enable_mfa(self.senior)
        self.client.force_authenticate(self.senior)
        missing_reviews = self.client.post(self.case_url(), {
            "action": "decision", "outcome": "Approved", "reason": "Independent review complete.", "mfaCode": self.code(device),
        }, format="json")
        self.assertEqual(missing_reviews.status_code, 400)
        self.case.evidence_reviews = [{"documentId": "DOC-1", "status": "Verified", "reviewerId": str(self.reviewer.id)}]
        self.case.assessments = [{"type": "Corporate verification", "result": "Pass", "reviewerId": str(self.reviewer.id)}]
        self.case.save(update_fields=["evidence_reviews", "assessments", "updated_at"])
        response = self.client.post(self.case_url(), {
            "action": "decision", "outcome": "Approved", "reason": "Independent review complete.", "mfaCode": self.code(device),
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["decision"]["decidedBy"], str(self.senior.id))

    def test_appeal_requires_a_different_scoped_officer_and_mfa(self):
        self.case.decision = {"outcome": "Rejected", "decidedBy": str(self.senior.id)}
        self.case.save(update_fields=["decision", "updated_at"])
        appeal = InsuranceComplianceAppeal.objects.create(
            application=self.application, appellant=self.applicant, reason="Please reconsider.",
        )
        payload = {"action": "appeal_decision", "appealId": str(appeal.id), "outcome": "Upheld", "reason": "Evidence confirms the original decision."}
        self.client.force_authenticate(self.senior)
        self.assertEqual(self.client.post(self.case_url(), {**payload, "mfaCode": "000000"}, format="json").status_code, 403)

        device = self.enable_mfa(self.appeals)
        self.client.force_authenticate(self.appeals)
        response = self.client.post(self.case_url(), {**payload, "mfaCode": self.code(device)}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        appeal.refresh_from_db()
        self.assertEqual(appeal.decided_by_id, self.appeals.id)

    def test_independent_insurance_professional_gets_their_insurance_dashboard(self):
        person = User.objects.create_user("independent-insurance@example.com", "Password-2026!")
        profile = InsuranceProfessionalProfile.objects.create(
            user=person, profession="Loss adjuster", status=InsuranceProfessionalProfile.Status.APPROVED,
        )
        me = build_me(person, "insurance")
        self.assertEqual(me["dashboard"], "operator")
        self.assertEqual(me["membership_role"], "independent_insurance_professional")
        self.assertEqual(me["insurance_profession"], profile.profession)

    def test_wrong_final_decision_codes_persist_and_lock_out(self):
        self.enable_mfa(self.senior)
        self.case.evidence_reviews = [{"documentId": "DOC-1", "status": "Verified", "reviewerId": str(self.reviewer.id)}]
        self.case.assessments = [{"type": "Corporate verification", "result": "Pass", "reviewerId": str(self.reviewer.id)}]
        self.case.save(update_fields=["evidence_reviews", "assessments", "updated_at"])
        self.client.force_authenticate(self.senior)
        payload = {"action": "decision", "outcome": "Approved", "reason": "Independent decision.", "mfaCode": "000000"}
        statuses = [self.client.post(self.case_url(), payload, format="json").status_code for _ in range(5)]
        self.assertEqual(statuses, [400, 400, 400, 400, 400])
        device = AuthenticatorDevice.objects.get(user=self.senior)
        self.assertIsNotNone(device.locked_until)
        self.assertEqual(device.failed_attempts, 0)
        locked = self.client.post(self.case_url(), payload, format="json")
        self.assertEqual(locked.status_code, 429)

    def test_later_application_step_cannot_replace_identity(self):
        identity_user = User.objects.create_user("identity-review@example.com", "Password-2026!")
        app = InsuranceApplication.objects.create(
            applicant=identity_user, pathway=InsuranceApplication.Pathway.INSTITUTION,
            values={"classification": "General insurance company", "legalName": "Original Insurance Ltd", "registration": "REG-1", "incorporationCountry": "Nigeria"},
        )
        self.client.force_authenticate(identity_user)
        response = self.client.patch("/api/v1/insurance/applications/current/", {
            "step": 8, "data": {"legalName": "Changed Insurance Ltd"},
        }, format="json")
        self.assertEqual(response.status_code, 400)
        app.refresh_from_db()
        self.assertEqual(app.values["legalName"], "Original Insurance Ltd")
