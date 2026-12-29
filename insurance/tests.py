from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from insurance.models import (
    InsuranceClaim, InsuranceClaimPayment, InsuranceFamily, InsuranceInstitutionMember,
    InsuranceInstitutionProfile, InsuranceOpportunity, InsurancePolicy, InsurancePremiumRecord,
    InsuranceQuote, InsuranceRole,
)
from organisations.models import Organisation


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
