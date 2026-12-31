from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlparse

from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from accounts import totp
from accounts.models import AuthenticatorDevice, User
from manufacturing.models import (
    ComplianceAuditEvent, ManufacturingAppeal, ManufacturingApplication,
    ManufacturingEligibilityRecord, MonitoringRecord, ProfessionalAccessRequest, ProfessionalApplication,
    ProfessionalEligibilityRecord, ProfessionalInvitation, RegisterRecord,
)
from manufacturing.permissions import APPEALS, APPROVER, HEAD, INTAKE, MONITORING, current_role
from manufacturing_hub.models import InstitutionApplication, ManufacturingInstitution
from organisations.models import MembershipRole, Organisation, OrganisationMembership, OrganisationType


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

    def test_evidence_request_is_delivered_to_the_linked_hub_application(self):
        self.enable_mfa(self.staff)
        self.grant_role(self.staff, HEAD)
        organisation = Organisation.objects.create(
            name="Linked Hub Manufacturer", organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        institution = ManufacturingInstitution.objects.create(organisation=organisation)
        hub_application = InstitutionApplication.objects.create(
            institution=institution, applicant=self.applicant, path="new", status="Pending independent assessment",
        )
        self.application.organisation = organisation
        self.application.source_hub_application = hub_application.id
        self.application.save(update_fields=["organisation", "source_hub_application", "updated_at"])

        self.client.force_authenticate(self.staff)

        def deliver(request, timeout):
            response = APIClient().generic(
                "POST", urlparse(request.full_url).path, data=request.data,
                content_type="application/json",
                HTTP_X_BELDIUM_SIGNATURE=request.get_header("X-beldium-signature"),
            )
            self.assertEqual(response.status_code, 200, response.data)

            class Result:
                status = 200

                def read(self):
                    return response.content

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

            return Result()

        with patch("manufacturing.services.urlopen", side_effect=deliver):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"/api/v1/manufacturing/compliance/applications/{self.application.id}/evidence-requests/",
                    {"reason": "Please clarify the facility evidence.", "required_evidence": ["Facility evidence"],
                     "deadline": (timezone.localdate() + timedelta(days=14)).isoformat()}, format="json",
                )
        self.assertEqual(response.status_code, 201, response.data)
        hub_application.refresh_from_db()
        self.assertEqual(hub_application.status, "Additional information required")

    def test_declined_compliance_decision_updates_hub_and_allows_a_new_application(self):
        approver = User.objects.create_user("senior-decline@example.com", "Password-2026!")
        device = self.enable_mfa(approver)
        self.grant_role(approver, APPROVER)
        organisation = Organisation.objects.create(
            name="Reapplying Hub Manufacturer", organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        institution = ManufacturingInstitution.objects.create(organisation=organisation)
        hub_application = InstitutionApplication.objects.create(
            institution=institution, applicant=self.applicant, path="new",
            status="Pending independent assessment",
        )
        self.application.organisation = organisation
        self.application.source_hub_application = hub_application.id
        self.application.save(update_fields=["organisation", "source_hub_application", "updated_at"])
        for area in ("Corporate verification", "Ownership and governance", "Regulatory compliance"):
            RegisterRecord.objects.create(
                application=self.application, kind=RegisterRecord.Kind.ASSESSMENT,
                name=area, area=area, status="Verified",
            )
        RegisterRecord.objects.create(
            application=self.application, kind=RegisterRecord.Kind.FACILITY,
            name="Forge One", status="Verified",
        )
        self.client.force_authenticate(approver)

        def deliver(request, timeout):
            response = APIClient().generic(
                "POST", urlparse(request.full_url).path, data=request.data,
                content_type="application/json",
                HTTP_X_BELDIUM_SIGNATURE=request.get_header("X-beldium-signature"),
            )
            self.assertEqual(response.status_code, 200, response.data)

            class Result:
                status = 200

                def read(self):
                    return response.content

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

            return Result()

        with patch("manufacturing.services.urlopen", side_effect=deliver):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"/api/v1/manufacturing/compliance/applications/{self.application.id}/eligibility/",
                    {"outcome": "Declined", "reason": "Required evidence is incomplete.",
                     "authority_confirmed": True, "mfa_code": totp.code_at_step(device.secret, totp.current_step())}, format="json",
                )
        self.assertEqual(response.status_code, 201, response.data)
        hub_application.refresh_from_db()
        self.assertEqual(hub_application.status, "Declined")
        replacement = InstitutionApplication.objects.create(
            institution=institution, applicant=self.applicant, path="existing",
        )
        self.assertEqual(replacement.status, "Draft")

    def test_senior_approver_can_open_application_eligibility(self):
        senior = User.objects.create_user("senior-mfg@example.com", "Password-2026!")
        self.enable_mfa(senior)
        self.grant_role(senior, APPROVER)
        assessment = RegisterRecord.objects.create(
            application=self.application, kind=RegisterRecord.Kind.ASSESSMENT,
            name="Corporate review", area="Corporate verification", owning_role="Corporate Verification Officer",
        )
        self.client.force_authenticate(senior)
        response = self.client.get(f"/api/v1/manufacturing/compliance/applications/{self.application.id}/eligibility/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, [])
        assessments = self.client.get(
            f"/api/v1/manufacturing/compliance/registers/assessments/?application={self.application.id}"
        )
        self.assertEqual(assessments.status_code, 200, assessments.data)
        self.assertEqual([row["id"] for row in assessments.data], [str(assessment.id)])

    def test_head_and_intake_cannot_record_senior_eligibility_outcomes_on_application(self):
        for role in (HEAD, INTAKE):
            user = User.objects.create_user(f"{role.lower().replace(' ', '-')}-mfg@example.com", "Password-2026!")
            self.enable_mfa(user)
            self.grant_role(user, role)
            self.client.force_authenticate(user)
            for outcome in ("Conditionally approved", "Restricted", "Deferred", "Declined"):
                response = self.client.post(
                    f"/api/v1/manufacturing/compliance/applications/{self.application.id}/outcome/",
                    {"outcome": outcome, "reason": "Eligibility decision required."}, format="json",
                )
                self.assertEqual(response.status_code, 400, (role, outcome, response.data))

    def test_senior_approver_can_read_but_cannot_change_register_records(self):
        senior = User.objects.create_user("senior-read-only@example.com", "Password-2026!")
        self.enable_mfa(senior)
        self.grant_role(senior, APPROVER)
        assessment = RegisterRecord.objects.create(
            application=self.application, kind=RegisterRecord.Kind.FACILITY,
            name="Forge One", status="Under review",
        )
        self.client.force_authenticate(senior)
        response = self.client.post(
            f"/api/v1/manufacturing/compliance/registers/records/{assessment.id}/outcome/",
            {"outcome": "Verified", "finding": "Looks good", "reason": "Checked."}, format="json",
        )
        self.assertEqual(response.status_code, 403, response.data)
        assessment.refresh_from_db()
        self.assertEqual(assessment.status, "Under review")

    def test_staff_can_bootstrap_first_head_and_senior_but_regular_users_cannot(self):
        head = User.objects.create_user("head-mfg@example.com", "Password-2026!")
        self.enable_mfa(head)
        endpoint = "/api/v1/manufacturing/compliance/professionals/bootstrap/"
        staff_second = User.objects.create_user("second-staff-mfg@example.com", "Password-2026!", is_staff=True)
        second_secret = self.enable_mfa(staff_second).secret
        payload = {"email": head.email, "role": HEAD, "jurisdiction": "Nigeria"}
        self.client.force_authenticate(self.applicant)
        self.assertEqual(self.client.post(endpoint, payload, format="json").status_code, 403)

        self.client.force_authenticate(self.staff)
        self_appointment = self.client.post(endpoint, {"email": self.staff.email, "role": HEAD, "jurisdiction": "Nigeria"}, format="json")
        self.assertEqual(self_appointment.status_code, 403)
        requested = self.client.post(endpoint, payload, format="json")
        self.assertEqual(requested.status_code, 201, requested.data)
        self.assertEqual(requested.data["status"], "Awaiting independent approval")
        self.assertEqual(current_role(head), "")
        self_approval = self.client.post(f"/api/v1/manufacturing/compliance/professionals/{requested.data['id']}/", {
            "action": "bootstrap_approve", "mfa_code": "000000",
        }, format="json")
        self.assertEqual(self_approval.status_code, 403)

        self.client.force_authenticate(staff_second)
        approved = self.client.post(f"/api/v1/manufacturing/compliance/professionals/{requested.data['id']}/", {
            "action": "bootstrap_approve", "mfa_code": totp.code_at_step(second_secret, totp.current_step()),
        }, format="json")
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(current_role(head), HEAD)
        self.client.force_authenticate(self.staff)
        duplicate = self.client.post(endpoint, payload, format="json")
        self.assertEqual(duplicate.status_code, 400)

        senior = User.objects.create_user("senior-bootstrap@example.com", "Password-2026!")
        self.enable_mfa(senior)
        response = self.client.post(endpoint, {"email": senior.email, "role": APPROVER, "jurisdiction": "Nigeria"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        both_roles = self.client.post(endpoint, {"email": head.email, "role": APPROVER, "jurisdiction": "Nigeria"}, format="json")
        self.assertEqual(both_roles.status_code, 400)
        self.client.force_authenticate(staff_second)
        response = self.client.post(f"/api/v1/manufacturing/compliance/professionals/{response.data['id']}/", {
            "action": "bootstrap_approve", "mfa_code": totp.code_at_step(second_secret, totp.current_step() + 1),
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(current_role(senior), APPROVER)

    def test_monitoring_officer_can_open_and_close_linked_corrective_action(self):
        officer = User.objects.create_user("monitor-mfg@example.com", "Password-2026!")
        self.enable_mfa(officer)
        self.grant_role(officer, MONITORING)
        row = MonitoringRecord.objects.create(
            kind="corrective", application=self.application, name="Corrective action",
            scope="Plant one", finding="Control gap", status="Under review", created_by=self.staff,
        )
        self.client.force_authenticate(officer)
        detail = self.client.get(f"/api/v1/manufacturing/compliance/monitoring/{row.id}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        closed = self.client.patch(
            f"/api/v1/manufacturing/compliance/monitoring/{row.id}/",
            {"outcome": "Closed", "reason": "Evidence verified."}, format="json",
        )
        self.assertEqual(closed.status_code, 200, closed.data)
        row.refresh_from_db()
        self.assertEqual(row.status, "Closed")
        self.assertEqual(row.reviewed_by, officer)

    def test_stage_save_uses_open_application_when_user_has_older_application(self):
        old = ProfessionalApplication.objects.create(
            user=self.applicant, role="Corporate Verification Officer",
            classification="Beldium compliance personnel", institution="Beldium", status="Declined",
        )
        current = ProfessionalApplication.objects.create(
            user=self.applicant, role="Corporate Verification Officer",
            classification="Beldium compliance personnel", institution="Beldium", status="Draft",
        )
        self.client.force_authenticate(self.applicant)
        response = self.client.patch(
            "/api/v1/manufacturing/compliance/professionals/me/stages/1/",
            {"fields": {
                "legalName": "Amina User", "nationality": "Nigerian", "residence": "Lagos",
                "contact": "amina@example.com", "identityEvidence": "ID-1",
            }}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        current.refresh_from_db()
        old.refresh_from_db()
        self.assertIn("0", current.stages)
        self.assertEqual(old.stages, {})

    def test_head_who_assessed_register_cannot_decide_its_appeal(self):
        self.enable_mfa(self.staff)
        self.grant_role(self.staff, HEAD)
        decision = ManufacturingEligibilityRecord.objects.create(
            application=self.application, status="Restricted", rationale="Earlier decision", version=1,
            decided_by=self.applicant, decision_participants=[str(self.applicant.id)],
        )
        register = RegisterRecord.objects.create(
            application=self.application, kind=RegisterRecord.Kind.ASSESSMENT, name="Corporate review",
        )
        ComplianceAuditEvent.objects.create(
            actor=self.staff, action="Manufacturing register outcome recorded",
            record_reference=register.reference, new_status="Verified",
        )
        appeal = ManufacturingAppeal.objects.create(
            application=self.application, decision=decision, grounds="Review requested.",
            submitted_by=self.applicant,
        )
        self.client.force_authenticate(self.staff)
        response = self.client.post(
            f"/api/v1/manufacturing/compliance/appeals/{appeal.id}/",
            {"outcome": "Deferred", "reason": "Independent reconsideration."}, format="json",
        )
        self.assertEqual(response.status_code, 403, response.data)

    def test_expired_invitation_can_be_reissued_for_the_same_email(self):
        head = User.objects.create_user("invite-head@example.com", "Password-2026!")
        self.enable_mfa(head)
        self.grant_role(head, HEAD)
        expired = ProfessionalInvitation.objects.create(
            code_hash="a" * 64, email="new-invitee@example.com", name="New Invitee",
            role=HEAD, institution="Beldium", classification="Beldium compliance personnel",
            jurisdiction="Nigeria", competency_scope="Compliance review",
            expires_at=timezone.now() - timedelta(days=1), issuer=head,
        )
        self.client.force_authenticate(head)
        response = self.client.post(
            "/api/v1/manufacturing/compliance/professional-invitations/",
            {"email": expired.email, "name": "New Invitee", "role": HEAD,
             "institution": "Beldium", "classification": "Beldium compliance personnel",
             "jurisdiction": "Nigeria", "competency_scope": "Compliance review",
             "expires_at": (timezone.now() + timedelta(days=10)).isoformat()}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        expired.refresh_from_db()
        self.assertEqual(expired.status, "Expired")

    def test_renewal_uses_the_application_linked_to_latest_expired_entitlement(self):
        old = ProfessionalApplication.objects.create(
            user=self.applicant, role="Corporate Verification Officer",
            classification="Beldium compliance personnel", institution="Beldium", status="Approved",
            stages={"0": {"legalName": "Amina User"}},
        )
        ProfessionalEligibilityRecord.objects.create(
            application=old, user=self.applicant, role=old.role, jurisdiction="Nigeria",
            status="Expired", valid_until=timezone.localdate() - timedelta(days=1),
            approver=self.staff, version=4, rationale="Entitlement expired.",
        )
        self.client.force_authenticate(self.applicant)
        response = self.client.post("/api/v1/manufacturing/compliance/professionals/me/renewal/", {}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        renewal = ProfessionalApplication.objects.get(pk=response.data["id"])
        self.assertEqual(renewal.status, "Additional evidence required")
        self.assertEqual(renewal.stages, old.stages)

    def test_revoked_principal_can_be_replaced_and_requester_can_cancel_mistake(self):
        previous = User.objects.create_user("previous-head@example.com", "Password-2026!")
        self.enable_mfa(previous)
        old_application = ProfessionalApplication.objects.create(
            user=previous, role=HEAD, classification="Beldium compliance personnel",
            institution="Beldium", jurisdiction="Nigeria", status="Revoked",
        )
        ProfessionalEligibilityRecord.objects.create(
            application=old_application, user=previous, role=HEAD, jurisdiction="Nigeria",
            status="Revoked", valid_until=timezone.localdate() + timedelta(days=30),
            approver=self.staff, version=2, rationale="Revoked appointment.",
        )
        self.client.force_authenticate(self.staff)
        endpoint = "/api/v1/manufacturing/compliance/professionals/bootstrap/"
        requested = self.client.post(endpoint, {
            "email": previous.email, "role": HEAD, "jurisdiction": "Nigeria",
        }, format="json")
        self.assertEqual(requested.status_code, 201, requested.data)
        cancelled = self.client.post(
            f"{endpoint}{requested.data['id']}/cancel/", format="json",
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        self.assertEqual(cancelled.data["status"], "Declined")
        requested_again = self.client.post(endpoint, {
            "email": previous.email, "role": HEAD, "jurisdiction": "Nigeria",
        }, format="json")
        self.assertEqual(requested_again.status_code, 201, requested_again.data)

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

    def access_request(self, email):
        return ProfessionalAccessRequest.objects.create(
            name="Returning Person", email=email, institution="Beldium",
            classification="Beldium compliance personnel", role=INTAKE, discipline="Intake",
            manufacturing_years=3, assessment_years=2, jurisdiction="Nigeria",
            evidence_reference="EV-1", reason="Wants to join the desk.",
        )

    def test_access_request_can_be_approved_after_an_earlier_invitation_expired(self):
        head = User.objects.create_user("access-head@example.com", "Password-2026!")
        self.enable_mfa(head)
        self.grant_role(head, HEAD)
        expired = ProfessionalInvitation.objects.create(
            code_hash="b" * 64, email="returning@example.com", name="Returning Person",
            role=INTAKE, institution="Beldium", classification="Beldium compliance personnel",
            jurisdiction="Nigeria", competency_scope="Intake",
            expires_at=timezone.now() - timedelta(days=1), issuer=head,
        )
        row = self.access_request("Returning@example.com")
        url = f"/api/v1/manufacturing/compliance/professional-access-requests/{row.id}/review/"
        payload = {"outcome": "Approved for onboarding", "reason": "Experience confirmed."}

        self.client.force_authenticate(self.applicant)
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 403)

        self.client.force_authenticate(head)
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["invitation_code"])
        expired.refresh_from_db()
        self.assertEqual(expired.status, "Expired")

    def test_access_request_approval_is_refused_clearly_while_an_invitation_is_active(self):
        head = User.objects.create_user("access-head-two@example.com", "Password-2026!")
        self.enable_mfa(head)
        self.grant_role(head, HEAD)
        ProfessionalInvitation.objects.create(
            code_hash="c" * 64, email="invited@example.com", name="Invited Person",
            role=INTAKE, institution="Beldium", classification="Beldium compliance personnel",
            jurisdiction="Nigeria", competency_scope="Intake", issuer=head,
        )
        row = self.access_request("invited@example.com")
        self.client.force_authenticate(head)
        response = self.client.post(
            f"/api/v1/manufacturing/compliance/professional-access-requests/{row.id}/review/",
            {"outcome": "Approved for onboarding", "reason": "Experience confirmed."}, format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        row.refresh_from_db()
        self.assertEqual(row.status, "Pending preliminary review")

    def test_appeal_without_a_named_decision_is_kept_from_people_who_took_part(self):
        decider = User.objects.create_user("appeal-decider@example.com", "Password-2026!")
        assessor = User.objects.create_user("appeal-assessor@example.com", "Password-2026!")
        other = User.objects.create_user("appeal-other@example.com", "Password-2026!")
        for user in (decider, assessor, other):
            self.enable_mfa(user)
            self.grant_role(user, APPEALS)
        ManufacturingEligibilityRecord.objects.create(
            application=self.application, status="Declined", rationale="Earlier decision", version=1,
            decided_by=decider,
        )
        register = RegisterRecord.objects.create(
            application=self.application, kind=RegisterRecord.Kind.ASSESSMENT, name="Corporate review",
        )
        ComplianceAuditEvent.objects.create(
            actor=assessor, action="Manufacturing register outcome recorded",
            record_reference=register.reference, new_status="Verified",
        )
        appeal = ManufacturingAppeal.objects.create(
            application=self.application, grounds="Review requested.", submitted_by=self.applicant,
        )
        url = f"/api/v1/manufacturing/compliance/appeals/{appeal.id}/"
        payload = {"outcome": "Deferred", "reason": "Independent reconsideration."}
        for user in (decider, assessor):
            self.client.force_authenticate(user)
            response = self.client.post(url, payload, format="json")
            self.assertEqual(response.status_code, 403, response.data)
        self.client.force_authenticate(other)
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def test_professional_whose_approval_has_run_out_can_ask_for_renewal(self):
        record = self.grant_role(self.applicant, "Corporate Verification Officer")
        self.client.force_authenticate(self.applicant)
        url = "/api/v1/manufacturing/compliance/professionals/me/renewal/"
        still_valid = self.client.post(url, {}, format="json")
        self.assertEqual(still_valid.status_code, 400, still_valid.data)

        record.valid_until = timezone.localdate() - timedelta(days=1)
        record.save(update_fields=["valid_until", "updated_at"])
        response = self.client.post(url, {}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        audit = ComplianceAuditEvent.objects.get(action="Professional renewal requested")
        self.assertEqual(audit.previous_status, "Expired")

    def suspend(self, record):
        """Add the newer record that a protective action leaves behind."""
        return ProfessionalEligibilityRecord.objects.create(
            application=record.application, user=record.user, role=record.role,
            jurisdiction=record.jurisdiction, status="Suspended", valid_until=record.valid_until,
            approver=self.staff, version=record.version + 1, rationale="Suspended for review.",
        )

    def test_suspended_person_cannot_be_chosen_as_supervisor(self):
        senior = User.objects.create_user("supervisor-senior@example.com", "Password-2026!")
        device = self.enable_mfa(senior)
        self.grant_role(senior, APPROVER)
        supervisor = User.objects.create_user("supervisor-mfg@example.com", "Password-2026!")
        record = self.grant_role(supervisor, "Corporate Verification Officer")
        suspended = self.suspend(record)
        application = ProfessionalApplication.objects.create(
            user=self.applicant, role="Corporate Verification Officer",
            classification="Beldium compliance personnel", institution="Beldium", jurisdiction="Nigeria",
            status="Awaiting independent approval", recommendation="Recommend conditional approval",
            reviewer=self.staff,
        )
        url = f"/api/v1/manufacturing/compliance/professionals/{application.id}/"
        payload = {
            "action": "approve", "outcome": "Conditionally approved", "reason": "Supervised start.",
            "authority": ["Corporate verification"], "jurisdiction": "Nigeria",
            "valid_until": (timezone.localdate() + timedelta(days=30)).isoformat(),
            "supervisor_id": str(supervisor.id),
        }
        self.client.force_authenticate(senior)
        refused = self.client.post(url, {
            **payload, "mfa_code": totp.code_at_step(device.secret, totp.current_step()),
        }, format="json")
        self.assertEqual(refused.status_code, 400, refused.data)
        self.assertIn("supervisor", str(refused.data).lower())

        suspended.delete()
        accepted = self.client.post(url, {
            **payload, "mfa_code": totp.code_at_step(device.secret, totp.current_step() + 1),
        }, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.data)

    def test_suspended_person_cannot_be_given_an_assignment(self):
        head = User.objects.create_user("assignment-head@example.com", "Password-2026!")
        self.enable_mfa(head)
        self.grant_role(head, HEAD)
        inspector = User.objects.create_user("assignment-inspector@example.com", "Password-2026!")
        record = self.grant_role(inspector, "Industrial Facility Inspector")
        professional = record.application
        professional.process_scope, professional.material_scope = "Assembly", "Lithium"
        professional.save(update_fields=["process_scope", "material_scope", "updated_at"])
        facility = RegisterRecord.objects.create(
            application=self.application, kind=RegisterRecord.Kind.FACILITY, name="Forge One",
        )
        suspended = self.suspend(record)
        url = "/api/v1/manufacturing/compliance/assignments/"
        payload = {
            "professional_application": str(professional.id), "application": str(self.application.id),
            "facility_reference": facility.reference, "jurisdiction": "Nigeria",
            "process_scope": "Assembly", "material_scope": "Lithium", "conflict_checked": True,
        }
        self.client.force_authenticate(head)
        refused = self.client.post(url, payload, format="json")
        self.assertEqual(refused.status_code, 400, refused.data)

        suspended.delete()
        accepted = self.client.post(url, payload, format="json")
        self.assertEqual(accepted.status_code, 201, accepted.data)

    def test_conditionally_approved_officer_cannot_record_a_monitoring_outcome(self):
        officer = User.objects.create_user("supervised-monitor@example.com", "Password-2026!")
        self.enable_mfa(officer)
        record = self.grant_role(officer, MONITORING)
        record.status = "Conditionally approved"
        record.save(update_fields=["status", "updated_at"])
        row = MonitoringRecord.objects.create(
            kind="monitoring", application=self.application, name="Site check",
            scope="Plant one", finding="Control gap", status="Under review", created_by=self.staff,
        )
        self.client.force_authenticate(officer)
        url = f"/api/v1/manufacturing/compliance/monitoring/{row.id}/"
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.patch(url, {"outcome": "Restricted", "reason": "Gap found."}, format="json")
        self.assertEqual(response.status_code, 403, response.data)
        row.refresh_from_db()
        self.assertEqual(row.status, "Under review")

    def test_institution_is_told_when_the_desk_withdraws_its_application(self):
        intake = User.objects.create_user("withdraw-intake@example.com", "Password-2026!")
        self.enable_mfa(intake)
        self.grant_role(intake, INTAKE)
        organisation = Organisation.objects.create(
            name="Withdrawn Hub Manufacturer", organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        OrganisationMembership.objects.create(
            organisation=organisation, user=self.applicant, role=MembershipRole.OWNER, is_active=True,
        )
        self.applicant.portal = "manufacturing"
        self.applicant.save(update_fields=["portal"])
        institution = ManufacturingInstitution.objects.create(organisation=organisation)
        hub_application = InstitutionApplication.objects.create(
            institution=institution, applicant=self.applicant, path="new", status="Pending independent assessment",
        )
        self.application.organisation = organisation
        self.application.source_hub_application = hub_application.id
        self.application.save(update_fields=["organisation", "source_hub_application", "updated_at"])

        def deliver(request, timeout):
            response = APIClient().generic(
                "POST", urlparse(request.full_url).path, data=request.data,
                content_type="application/json",
                HTTP_X_BELDIUM_SIGNATURE=request.get_header("X-beldium-signature"),
            )
            self.assertEqual(response.status_code, 200, response.data)

            class Result:
                status = 200

                def read(self):
                    return response.content

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

            return Result()

        url = f"/api/v1/manufacturing/compliance/applications/{self.application.id}/outcome/"
        payload = {"outcome": "Withdrawn", "reason": "The institution asked us to close it."}
        self.client.force_authenticate(self.applicant)
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 403)
        self.client.force_authenticate(intake)
        with patch("manufacturing.services.urlopen", side_effect=deliver):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        hub_application.refresh_from_db()
        self.assertEqual(hub_application.status, "Withdrawn")

        self.client.force_authenticate(self.applicant)
        started = self.client.post(
            "/api/v1/manufacturing/hub/applications/institution/",
            {"path": "existing", "organisation_id": str(organisation.id)}, format="json",
        )
        self.assertEqual(started.status_code, 201, started.data)
        self.assertNotEqual(started.data["application"]["id"], str(hub_application.id))
