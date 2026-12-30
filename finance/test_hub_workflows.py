from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APITestCase

from accounts import totp
from accounts.models import AuthenticatorDevice, User
from finance.models import (
    FinanceCollateral,
    FinanceCaseRequest,
    FinanceComplianceCase,
    FinanceDisbursement,
    FinanceEligibilityRecord,
    FinanceFacility,
    FinanceInsuranceCover,
    FinanceInstitution,
    FinanceInstitutionApplication,
    FinanceInstitutionClassification,
    FinanceInstitutionMember,
    FinanceInstitutionRole,
    FinanceInstitutionStatus,
    FinanceOffer,
    FinanceProduct,
    FinanceReviewerAppointment,
    FinanceReviewerRole,
    FinanceTransaction,
    FinanceTransactionApplication,
)
from finance.views import FINANCE_ACTION_ROLES, FINANCE_STEPS, finance_member_for
from organisations.models import MembershipRole, Organisation, OrganisationMembership
from organisations.rights import build_me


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

    def make_transaction_application(self, institution, prefix):
        relationship, _ = self.make_member(institution, FinanceInstitutionRole.RELATIONSHIP, f"{prefix}-rm@example.com")
        analyst, _ = self.make_member(institution, FinanceInstitutionRole.CREDIT, f"{prefix}-analyst@example.com")
        product = FinanceProduct.objects.create(
            institution=institution, name=f"{prefix} trade line", instrument="Trade finance",
            minimum_usd=Decimal("1000"), maximum_usd=Decimal("100000"), maximum_tenor_days=365,
            annual_pricing_percent=Decimal("8"), fee_percent=Decimal("1"),
            delegated_authority_usd=Decimal("100000"), status=FinanceProduct.Status.ACTIVE,
            created_by=relationship,
        )
        transaction = FinanceTransaction.objects.create(
            reference=f"TX-{prefix}", mineral="Lithium", country="Nigeria",
            total_execution_cost=Decimal("80000"), commercial_value=Decimal("100000"),
        )
        application = FinanceTransactionApplication.objects.create(
            transaction=transaction, institution=institution, product=product,
            relationship_manager=relationship, analyst=analyst,
            deadline=timezone.localdate() + timedelta(days=30),
        )
        return transaction, application, relationship, analyst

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

    def test_later_application_steps_cannot_replace_institution_identity(self):
        applicant = User.objects.create_user("identity-lock@example.com", "Password-2026!")
        application = FinanceInstitutionApplication.objects.create(
            applicant=applicant,
            completed_steps=[FINANCE_STEPS[0][0], FINANCE_STEPS[1][0]],
            data={"legalName": "Original Finance Ltd", "registration": "RC-100", "country": "Nigeria", "classification": FinanceInstitutionClassification.values[0]},
        )
        self.client.force_authenticate(applicant)
        response = self.client.patch("/api/v1/finance/applications/current/", {
            "step": 3,
            "data": {
                "regulator": "CBN", "licenceCategory": "Bank", "licenceRef": "LIC-1",
                "permitted": "Trade finance", "restrictions": "None", "legalEstablishment": "Established",
                "legalName": "Replacement Finance Ltd",
            },
        }, format="json")
        self.assertEqual(response.status_code, 400)
        application.refresh_from_db()
        self.assertEqual(application.data["legalName"], "Original Finance Ltd")

    def test_transaction_interest_is_scoped_to_an_approved_finance_member(self):
        institution = self.make_institution("Transaction access bank")
        relationship, _ = self.make_member(institution, FinanceInstitutionRole.RELATIONSHIP, "transaction-rm@example.com")
        transaction = FinanceTransaction.objects.create(reference="TX-INTEREST", mineral="Lithium", country="Nigeria")
        self.client.force_authenticate(relationship)
        response = self.client.post(
            f"/api/v1/finance/transactions/{transaction.id}/actions/interest/",
            {"institutionId": str(institution.organisation_id)}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(institution.audit_events.filter(action="transaction.interest").exists())

    def test_finance_branch_can_build_an_insurance_dashboard_without_insurance_app(self):
        user = User.objects.create_user("insurance-portal-on-finance-branch@example.com", "Password-2026!")
        payload = build_me(user, "insurance")
        self.assertIn("dashboard", payload)

    def test_reviewer_without_institution_membership_cannot_act_on_a_transaction(self):
        institution = self.make_institution("Reviewer refusal bank")
        transaction, _application, _relationship, _analyst = self.make_transaction_application(institution, "review-refusal")
        reviewer = User.objects.create_user("independent-reviewer@example.com", "Password-2026!")
        staff = User.objects.create_user("review-appointing-staff@example.com", "Password-2026!", is_staff=True, is_superuser=True)
        FinanceReviewerAppointment.objects.create(
            user=reviewer, job_title="Reviewer", role=FinanceReviewerRole.RISK,
            scope_all_cases=True, authority=FinanceReviewerAppointment.Authority.REVIEW,
            ends_at=timezone.now() + timedelta(days=30), status=FinanceReviewerAppointment.Status.APPROVED,
            appointed_by=staff, approved_by=staff,
        )
        self.client.force_authenticate(reviewer)
        response = self.client.post(
            f"/api/v1/finance/transactions/{transaction.id}/actions/collateral/",
            {"institutionId": str(institution.organisation_id), "asset": "Plant", "owner": "Borrower", "valuation": "90000", "valuationDate": date.today().isoformat()},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(FinanceCollateral.objects.exists())

    def test_collateral_and_cover_are_per_institution_and_cover_starts_pending(self):
        first = self.make_institution("First co-financier")
        second = self.make_institution("Second co-financier")
        transaction = FinanceTransaction.objects.create(reference="TX-SHARED", mineral="Lithium", country="Nigeria", total_execution_cost=Decimal("50000"))
        applications = []
        for index, institution in enumerate((first, second), start=1):
            _app_tx, application, _relationship, _analyst = self.make_transaction_application(institution, f"co{index}")
            # Both institutions assess the same shared opportunity.
            application.transaction = transaction
            application.save(update_fields=["transaction", "updated_at"])
            applications.append(application)
            risk, _ = self.make_member(institution, FinanceInstitutionRole.RISK, f"co{index}-risk@example.com")
            self.client.force_authenticate(risk)
            url = f"/api/v1/finance/transactions/{transaction.id}/actions/"
            collateral = self.client.post(url + "collateral/", {
                "institutionId": str(institution.organisation_id), "asset": f"Plant {index}", "owner": "Borrower",
                "valuation": str(Decimal("60000") + index), "valuationDate": date.today().isoformat(),
            }, format="json")
            self.assertEqual(collateral.status_code, 200)
            cover = self.client.post(url + "insurance/", {
                "institutionId": str(institution.organisation_id), "insurer": f"Insurer {index}",
                "policy": f"POL-{index}", "coverage": "70000", "expiry": (date.today() + timedelta(days=90)).isoformat(),
                "beneficiary": f"Bank {index}", "status": "Verified",
            }, format="json")
            self.assertEqual(cover.status_code, 200)
            self.assertEqual(cover.data["status"], "Pending")
        self.assertEqual(FinanceCollateral.objects.filter(application__in=applications).count(), 2)
        self.assertEqual(FinanceInsuranceCover.objects.filter(application__in=applications, status="Pending").count(), 2)
        self.assertEqual(FinanceCollateral.objects.filter(application__in=applications).values("application_id").distinct().count(), 2)

    def test_disbursement_checker_only_changes_pending_items_and_failed_mfa_persists(self):
        institution = self.make_institution("Disbursement control bank")
        transaction, application, relationship, _analyst = self.make_transaction_application(institution, "disbursement")
        offer = FinanceOffer.objects.create(
            application=application, version=1, amount=Decimal("50000"), tenor_days=180,
            annual_pricing_percent=Decimal("8"), fee_percent=Decimal("1"), valid_until=date.today() + timedelta(days=30),
            created_by=relationship,
        )
        facility = FinanceFacility.objects.create(application=application, offer=offer, amount=Decimal("50000"), maturity_date=date.today() + timedelta(days=180), reserved_amount=Decimal("50000"))
        checker, member = self.make_member(institution, FinanceInstitutionRole.DISBURSEMENT, "disbursement-checker@example.com")
        member.authority_limit = Decimal("50000")
        member.authority_expires_at = timezone.now() + timedelta(days=30)
        member.save(update_fields=["authority_limit", "authority_expires_at", "updated_at"])
        maker = relationship
        closed = FinanceDisbursement.objects.create(facility=facility, sector="Processing", amount=Decimal("5000"), beneficiary="Plant", evidence_reference="E-1", maker=maker, status=FinanceDisbursement.Status.PAID)
        self.client.force_authenticate(checker)
        url = f"/api/v1/finance/transactions/{transaction.id}/actions/disbursement_check/"
        refused = self.client.post(url, {"institutionId": str(institution.organisation_id), "disbursementId": str(closed.id), "decision": "reject"}, format="json")
        self.assertEqual(refused.status_code, 400)
        closed.refresh_from_db()
        self.assertEqual(closed.status, FinanceDisbursement.Status.PAID)

        pending = FinanceDisbursement.objects.create(facility=facility, sector="Processing", amount=Decimal("5000"), beneficiary="Plant", evidence_reference="E-2", maker=maker)
        secret = totp.generate_secret()
        device = AuthenticatorDevice.objects.create(user=checker, secret=secret, confirmed_at=timezone.now())
        for _ in range(5):
            failed = self.client.post(url, {"institutionId": str(institution.organisation_id), "disbursementId": str(pending.id), "decision": "pay", "mfaCode": "000000"}, format="json")
            self.assertEqual(failed.status_code, 403)
        device.refresh_from_db()
        self.assertIsNotNone(device.locked_until)
        pending.refresh_from_db()
        self.assertEqual(pending.status, FinanceDisbursement.Status.PENDING)

    def test_pending_disbursement_check_can_pay_after_a_valid_second_factor(self):
        institution = self.make_institution("Valid checker bank")
        transaction, application, relationship, _analyst = self.make_transaction_application(institution, "valid-check")
        offer = FinanceOffer.objects.create(
            application=application, version=1, amount=Decimal("50000"), tenor_days=180,
            annual_pricing_percent=Decimal("8"), fee_percent=Decimal("1"), valid_until=date.today() + timedelta(days=30),
            created_by=relationship,
        )
        facility = FinanceFacility.objects.create(application=application, offer=offer, amount=Decimal("50000"), maturity_date=date.today() + timedelta(days=180))
        checker, member = self.make_member(institution, FinanceInstitutionRole.DISBURSEMENT, "valid-checker@example.com")
        member.authority_limit = Decimal("50000")
        member.authority_expires_at = timezone.now() + timedelta(days=30)
        member.save(update_fields=["authority_limit", "authority_expires_at", "updated_at"])
        item = FinanceDisbursement.objects.create(facility=facility, sector="Processing", amount=Decimal("5000"), beneficiary="Plant", evidence_reference="E-VALID", maker=relationship)
        secret = totp.generate_secret()
        device = AuthenticatorDevice.objects.create(user=checker, secret=secret, confirmed_at=timezone.now())
        code = totp.code_at_step(secret, totp.current_step())
        self.client.force_authenticate(checker)
        response = self.client.post(
            f"/api/v1/finance/transactions/{transaction.id}/actions/disbursement_check/",
            {"institutionId": str(institution.organisation_id), "disbursementId": str(item.id), "decision": "pay", "mfaCode": code},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, FinanceDisbursement.Status.PAID)
        device.refresh_from_db()
        self.assertEqual(device.failed_attempts, 0)

    def test_smaller_approved_and_returned_disbursements_can_be_rechecked(self):
        institution = self.make_institution("Returned and partial payout bank")
        transaction, application, maker, _analyst = self.make_transaction_application(institution, "partial-return")
        offer = FinanceOffer.objects.create(
            application=application, version=1, amount=Decimal("50000"), tenor_days=180,
            annual_pricing_percent=Decimal("8"), fee_percent=Decimal("1"), valid_until=date.today() + timedelta(days=30),
            created_by=maker,
        )
        facility = FinanceFacility.objects.create(
            application=application, offer=offer, amount=Decimal("50000"), maturity_date=date.today() + timedelta(days=180),
        )
        first_checker, first_member = self.make_member(institution, FinanceInstitutionRole.DISBURSEMENT, "partial-checker@example.com")
        first_member.authority_limit = Decimal("3000")
        first_member.authority_expires_at = timezone.now() + timedelta(days=30)
        first_member.save(update_fields=["authority_limit", "authority_expires_at", "updated_at"])
        partial = FinanceDisbursement.objects.create(
            facility=facility, sector="Processing", amount=Decimal("5000"), approved_amount=Decimal("3000"),
            beneficiary="Plant", evidence_reference="E-PARTIAL", maker=maker, checker=first_checker,
            status=FinanceDisbursement.Status.APPROVED,
        )
        first_secret = totp.generate_secret()
        AuthenticatorDevice.objects.create(user=first_checker, secret=first_secret, confirmed_at=timezone.now())
        self.client.force_authenticate(first_checker)
        paid = self.client.post(
            f"/api/v1/finance/transactions/{transaction.id}/actions/disbursement_check/",
            {"institutionId": str(institution.organisation_id), "disbursementId": str(partial.id), "decision": "pay", "mfaCode": totp.code_at_step(first_secret, totp.current_step())},
            format="json",
        )
        self.assertEqual(paid.status_code, 200, paid.data)
        partial.refresh_from_db()
        self.assertEqual(partial.status, FinanceDisbursement.Status.PAID)
        self.assertEqual(partial.approved_amount, Decimal("3000"))

        second_checker, second_member = self.make_member(institution, FinanceInstitutionRole.DISBURSEMENT, "returned-checker@example.com")
        second_member.authority_limit = Decimal("5000")
        second_member.authority_expires_at = timezone.now() + timedelta(days=30)
        second_member.save(update_fields=["authority_limit", "authority_expires_at", "updated_at"])
        returned = FinanceDisbursement.objects.create(
            facility=facility, sector="Processing", amount=Decimal("5000"), beneficiary="Plant",
            evidence_reference="E-RETURNED", maker=maker, status=FinanceDisbursement.Status.RETURNED,
        )
        second_secret = totp.generate_secret()
        AuthenticatorDevice.objects.create(user=second_checker, secret=second_secret, confirmed_at=timezone.now())
        self.client.force_authenticate(second_checker)
        rechecked = self.client.post(
            f"/api/v1/finance/transactions/{transaction.id}/actions/disbursement_check/",
            {"institutionId": str(institution.organisation_id), "disbursementId": str(returned.id), "decision": "pay", "mfaCode": totp.code_at_step(second_secret, totp.current_step())},
            format="json",
        )
        self.assertEqual(rechecked.status_code, 200, rechecked.data)
        returned.refresh_from_db()
        self.assertEqual(returned.status, FinanceDisbursement.Status.PAID)

    def test_collateral_shortfall_blocks_new_disbursement_requests(self):
        institution = self.make_institution("Collateral shortfall bank")
        transaction, application, maker, _analyst = self.make_transaction_application(institution, "shortfall")
        offer = FinanceOffer.objects.create(
            application=application, version=1, amount=Decimal("50000"), tenor_days=180,
            annual_pricing_percent=Decimal("8"), fee_percent=Decimal("1"), valid_until=date.today() + timedelta(days=30),
            created_by=maker,
        )
        facility = FinanceFacility.objects.create(
            application=application, offer=offer, amount=Decimal("50000"), maturity_date=date.today() + timedelta(days=180),
            reserved_amount=Decimal("50000"), status=FinanceFacility.Status.ACTIVE,
        )
        FinanceInsuranceCover.objects.create(
            transaction=transaction, application=application, insurer="Verified Insurer", policy="POL-SHORTFALL",
            coverage=Decimal("50000"), expiry=date.today() + timedelta(days=90), beneficiary="Bank", status="Verified",
        )
        application.security_status = "Shortfall"
        application.save(update_fields=["security_status", "updated_at"])
        requester, _member = self.make_member(institution, FinanceInstitutionRole.DISBURSEMENT, "shortfall-requester@example.com")
        self.client.force_authenticate(requester)
        response = self.client.post(
            f"/api/v1/finance/transactions/{transaction.id}/actions/disbursement_request/",
            {"institutionId": str(institution.organisation_id), "sector": "Processing", "amount": "1000"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(facility.disbursements.count(), 0)
