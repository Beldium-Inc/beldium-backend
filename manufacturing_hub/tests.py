from datetime import timedelta
import json
from unittest.mock import patch
from urllib.parse import urlparse

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from django.conf import settings

from accounts import totp
from accounts.models import AuthenticatorDevice, User
from manufacturing.models import (
    ComplianceAuditEvent, ManufacturingApplication, ManufacturingIntegrationEvent, ManufacturingNotification,
    ProfessionalEligibilityRecord as ComplianceEligibilityRecord,
    ProfessionalApplication as ComplianceProfessionalApplication,
)
from manufacturing.services import audit_action, publish_hub_event
from manufacturing.tasks import retry_integration_events
from manufacturing_hub.models import (
    HubAppointment, HubAuditEvent, HubContext, HubDecision, HubFacility, HubJourney,
    ManufacturingInstitution, InstitutionApplication, ProfessionalApplication,
)
from manufacturing_hub.services import INSTITUTION_DOCUMENTS, integration_signature
from manufacturing_hub.views import current_institution_application
from organisations.models import (
    JoinRequest, MembershipRole, Organisation, OrganisationMembership, OrganisationType,
)


class ManufacturingHubComplianceEventTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user("approver-event@example.com", "Password-2026!", is_staff=True)
        self.organisation = Organisation.objects.create(
            name="Event Test Manufacturer", organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        self.institution = ManufacturingInstitution.objects.create(organisation=self.organisation)
        self.institution.requested_model = "Dual participation"
        self.institution.save(update_fields=["requested_model", "updated_at"])
        self.application = ManufacturingApplication.objects.create(
            organisation=self.organisation, institution_name=self.organisation.name,
            location="Lagos", classification="Manufacturer", status="Approved", version=2,
        )

    def test_compliance_event_is_sent_and_updates_hub_eligibility(self):
        client = APIClient()

        def send_to_hub(request, timeout):
            response = client.generic(
                "POST", urlparse(request.full_url).path, data=request.data,
                content_type="application/json",
                HTTP_X_BELDIUM_SIGNATURE=request.get_header("X-beldium-signature"),
            )
            self.assertEqual(response.status_code, 200, response.data)

            class Response:
                status = 200

                def read(self):
                    return response.content

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

            return Response()

        with patch("manufacturing.services.urlopen", side_effect=send_to_hub):
            with self.captureOnCommitCallbacks(execute=True):
                event = publish_hub_event(
                    "eligibility", self.application, self.actor,
                    {"value": "Approved", "record": "MER-EVENT-1"},
                    correlation_reference="MER-EVENT-1",
                )

        event.refresh_from_db()
        self.institution.refresh_from_db()
        self.assertEqual(event.delivery_status, "delivered")
        self.assertEqual(self.institution.eligibility, "Verified")
        self.assertEqual(self.institution.confirmed_model, "Dual participation")
        self.assertEqual(HubDecision.objects.filter(institution=self.institution, kind="eligibility", event_id=event.event_id).count(), 1)
        self.assertEqual(ManufacturingIntegrationEvent.objects.filter(event_id=event.event_id).count(), 1)

    def test_returned_compliance_application_updates_hub_application_status(self):
        hub_application = InstitutionApplication.objects.create(
            institution=self.institution, applicant=self.actor, path="new", status="Pending independent assessment",
        )
        self.application.source_hub_application = hub_application.id
        self.application.save(update_fields=["source_hub_application"])
        envelope = {
            "eventId": "f1109000-4d2c-4dc2-8abf-000000000001", "schemaVersion": 1,
            "source": "manufacturing-compliance", "record": self.application.reference,
            "recordVersion": 3, "institution": str(self.organisation.id),
            "actor": str(self.actor.id), "time": timezone.now().isoformat(),
            "idempotencyKey": "returned-application-1",
            "payload": {"value": "Additional information required", "reason": "Clarify facility evidence."},
        }
        body = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        response = APIClient().generic(
            "POST", urlparse(settings.MANUFACTURING_HUB_INTEGRATION_URL).path + "/eligibility/",
            data=body, content_type="application/json",
            HTTP_X_BELDIUM_SIGNATURE=integration_signature(envelope),
        )
        self.assertEqual(response.status_code, 200, response.data)
        hub_application.refresh_from_db()
        self.assertEqual(hub_application.status, "Additional information required")
        declined = dict(envelope)
        declined.update({
            "eventId": "f1109000-4d2c-4dc2-8abf-000000000002",
            "recordVersion": 4,
            "idempotencyKey": "declined-application-1",
            "time": timezone.now().isoformat(),
            "payload": {"value": "Declined", "reason": "Evidence did not satisfy the requirement."},
        })
        body = json.dumps(declined, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        response = APIClient().generic(
            "POST", urlparse(settings.MANUFACTURING_HUB_INTEGRATION_URL).path + "/eligibility/",
            data=body, content_type="application/json",
            HTTP_X_BELDIUM_SIGNATURE=integration_signature(declined),
        )
        self.assertEqual(response.status_code, 200, response.data)
        hub_application.refresh_from_db()
        self.assertEqual(hub_application.status, "Declined")
        self.assertIsNone(current_institution_application(self.institution))
        retry_application = InstitutionApplication.objects.create(
            institution=self.institution, applicant=self.actor, path="existing",
        )
        self.assertEqual(current_institution_application(self.institution), retry_application)


    def test_failed_event_delivery_is_recorded_without_discarding_the_event(self):
        with patch("manufacturing.services.urlopen", side_effect=OSError("Hub unavailable")):
            with self.captureOnCommitCallbacks(execute=True):
                event = publish_hub_event(
                    "eligibility", self.application, self.actor,
                    {"value": "Approved", "record": "MER-EVENT-2"},
                )
        event.refresh_from_db()
        self.assertEqual(event.delivery_status, "failed")
        self.assertEqual(event.payload["payload"]["value"], "Approved")

    def test_failed_event_is_retried_and_marked_delivered(self):
        with patch("manufacturing.services.urlopen", side_effect=OSError("Hub unavailable")):
            with self.captureOnCommitCallbacks(execute=True):
                event = publish_hub_event(
                    "eligibility", self.application, self.actor,
                    {"value": "Approved", "record": "MER-EVENT-3"},
                )
        event.refresh_from_db()
        event.last_delivery_attempt_at = timezone.now() - timedelta(minutes=2)
        event.save(update_fields=["last_delivery_attempt_at", "updated_at"])

        class Response:
            status = 200

            def read(self):
                return b'{"accepted": true}'

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch("manufacturing.services.urlopen", return_value=Response()):
            result = retry_integration_events.run()
        event.refresh_from_db()
        self.assertEqual(result, {"attempted": 1, "delivered": 1, "failed": 0})
        self.assertEqual(event.delivery_status, "delivered")
        self.assertEqual(event.delivery_attempts, 2)

    def test_retry_ignores_unsigned_audit_events_and_other_event_types(self):
        audit_action(self.actor, "Professional application submitted", "MPA-UNSIGNED")
        ManufacturingIntegrationEvent.objects.create(
            event_type="professional_application_submitted", record_reference="MPA-UNSIGNED",
            payload={"record": "MPA-UNSIGNED"}, delivery_status="pending",
        )
        result = retry_integration_events.run()
        self.assertEqual(result, {"attempted": 0, "delivered": 0, "failed": 0})
        self.assertEqual(ManufacturingIntegrationEvent.objects.filter(delivery_status="pending").count(), 1)

    def test_failed_eligibility_decision_is_delivered_before_followup_information(self):
        with patch("manufacturing.services.urlopen", side_effect=OSError("Hub unavailable")):
            with self.captureOnCommitCallbacks(execute=True):
                older = publish_hub_event(
                    "eligibility", self.application, self.actor,
                    {"value": "Conditionally approved", "record": "MER-OLD"},
                )
        older.refresh_from_db()
        older.last_delivery_attempt_at = timezone.now() - timedelta(minutes=2)
        older.save(update_fields=["last_delivery_attempt_at", "updated_at"])

        self.application.version = 3
        self.application.save(update_fields=["version", "updated_at"])
        client = APIClient()

        def send_to_hub(request, timeout):
            response = client.generic(
                "POST", urlparse(request.full_url).path, data=request.data,
                content_type="application/json",
                HTTP_X_BELDIUM_SIGNATURE=request.get_header("X-beldium-signature"),
            )
            self.assertEqual(response.status_code, 200, response.data)

            class Response:
                status = 200

                def read(self):
                    return response.content

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

            return Response()

        with patch("manufacturing.services.urlopen", side_effect=send_to_hub):
            with self.captureOnCommitCallbacks(execute=True):
                newer = publish_hub_event(
                    "eligibility", self.application, self.actor,
                    {"value": "Additional information required", "record": "MER-NEW"},
                )
        self.institution.refresh_from_db()
        self.assertEqual(newer.delivery_status, "pending")

        # The older failed decision remains valid and can be delivered first.
        response = client.generic(
            "POST", urlparse(settings.MANUFACTURING_HUB_INTEGRATION_URL).path + "/eligibility/",
            data=json.dumps(older.payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(),
            content_type="application/json",
            HTTP_X_BELDIUM_SIGNATURE=older.signature,
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data.get("superseded", False))
        self.institution.refresh_from_db()
        self.assertEqual(self.institution.eligibility, "Conditional")
        with patch("manufacturing.services.urlopen", side_effect=send_to_hub):
            result = retry_integration_events.run()
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual(older.delivery_status, "delivered")
        self.assertEqual(newer.delivery_status, "delivered")
        self.assertEqual(result["attempted"], 2)
        self.assertEqual(result["delivered"], 2)

    def test_exhausted_delivery_notifies_active_staff(self):
        with patch("manufacturing.services.urlopen", side_effect=OSError("Hub unavailable")):
            with self.captureOnCommitCallbacks(execute=True):
                event = publish_hub_event(
                    "eligibility", self.application, self.actor,
                    {"value": "Restricted", "record": "MER-EXHAUSTED"},
                )
        event.refresh_from_db()
        event.delivery_attempts = 4
        event.last_delivery_attempt_at = timezone.now() - timedelta(hours=2)
        event.save(update_fields=["delivery_attempts", "last_delivery_attempt_at", "updated_at"])
        with patch("manufacturing.services.urlopen", side_effect=OSError("Hub unavailable")):
            result = retry_integration_events.run()
        event.refresh_from_db()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(event.delivery_attempts, 5)
        self.assertEqual(event.delivery_status, "failed")
        self.assertTrue(ManufacturingNotification.objects.filter(user=self.actor, title="Manufacturing Hub delivery failed").exists())

    def test_head_can_retry_exhausted_event_and_newer_event_is_not_blocked(self):
        AuthenticatorDevice.objects.create(
            user=self.actor, secret=totp.generate_secret(), confirmed_at=timezone.now(),
        )
        compliance_application = ComplianceProfessionalApplication.objects.create(
            user=self.actor, role="Head of Manufacturing Compliance",
            classification="Beldium compliance personnel", institution="Beldium",
            jurisdiction="Nigeria", status="Approved",
        )
        ComplianceEligibilityRecord.objects.create(
            application=compliance_application, user=self.actor,
            role="Head of Manufacturing Compliance", jurisdiction="Nigeria",
            status="Approved", valid_until=timezone.localdate() + timedelta(days=30),
            approver=self.actor, version=1, rationale="Test authority.",
        )
        with patch("manufacturing.services.urlopen", side_effect=OSError("Hub unavailable")):
            with self.captureOnCommitCallbacks(execute=True):
                older = publish_hub_event(
                    "eligibility", self.application, self.actor,
                    {"value": "Conditionally approved", "record": "MER-RETRY-OLD"},
                )
        older.refresh_from_db()
        older.delivery_attempts = 5
        older.delivery_status = "failed"
        older.save(update_fields=["delivery_attempts", "delivery_status", "updated_at"])

        class Response:
            status = 200

            def read(self):
                return b'{"accepted": true}'

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        self.application.version = 3
        self.application.save(update_fields=["version", "updated_at"])
        with patch("manufacturing.services.urlopen", return_value=Response()):
            with self.captureOnCommitCallbacks(execute=True):
                newer = publish_hub_event(
                    "eligibility", self.application, self.actor,
                    {"value": "Additional information required", "record": "MER-RETRY-NEW"},
                )
            client = APIClient()
            client.force_authenticate(self.actor)
            response = client.post(
                f"/api/v1/manufacturing/compliance/events/{older.event_id}/retry/", {}, format="json",
            )
        newer.refresh_from_db()
        older.refresh_from_db()
        self.assertEqual(newer.delivery_status, "delivered")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(older.delivery_status, "delivered")
        self.assertEqual(older.delivery_attempts, 6)

    def deliver_to_hub(self, request, timeout):
        """Stand in for the network only: the real hub view answers the request."""
        response = APIClient().generic(
            "POST", urlparse(request.full_url).path, data=request.data,
            content_type="application/json",
            HTTP_X_BELDIUM_SIGNATURE=request.get_header("X-beldium-signature"),
        )
        self.assertEqual(response.status_code, 200, response.data)

        class Response:
            status = 200

            def read(self):
                return response.content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        return Response()

    def make_actor_head(self):
        AuthenticatorDevice.objects.create(
            user=self.actor, secret=totp.generate_secret(), confirmed_at=timezone.now(),
        )
        application = ComplianceProfessionalApplication.objects.create(
            user=self.actor, role="Head of Manufacturing Compliance",
            classification="Beldium compliance personnel", institution="Beldium",
            jurisdiction="Nigeria", status="Approved",
        )
        ComplianceEligibilityRecord.objects.create(
            application=application, user=self.actor, role="Head of Manufacturing Compliance",
            jurisdiction="Nigeria", status="Approved", valid_until=timezone.localdate() + timedelta(days=30),
            approver=self.actor, version=1, rationale="Test authority.",
        )
        client = APIClient()
        client.force_authenticate(self.actor)
        return client

    def exhausted_event(self, value):
        """A signed event that used all five attempts while the hub was unavailable."""
        with patch("manufacturing.services.urlopen", side_effect=OSError("Hub unavailable")):
            with self.captureOnCommitCallbacks(execute=True):
                event = publish_hub_event("eligibility", self.application, self.actor, {"value": value})
        event.refresh_from_db()
        event.delivery_attempts, event.delivery_status = 5, "failed"
        event.save(update_fields=["delivery_attempts", "delivery_status", "updated_at"])
        self.application.version += 1
        self.application.save(update_fields=["version", "updated_at"])
        return event

    def send_newer(self, value):
        with patch("manufacturing.services.urlopen", side_effect=self.deliver_to_hub):
            with self.captureOnCommitCallbacks(execute=True):
                event = publish_hub_event("eligibility", self.application, self.actor, {"value": value})
        event.refresh_from_db()
        return event

    def test_decision_sent_again_counts_after_a_newer_information_request(self):
        hub_application = InstitutionApplication.objects.create(
            institution=self.institution, applicant=self.actor, path="new", status="Pending independent assessment",
        )
        self.application.source_hub_application = hub_application.id
        self.application.save(update_fields=["source_hub_application", "updated_at"])
        head = self.make_actor_head()
        restriction = self.exhausted_event("Restricted")
        self.assertEqual(self.send_newer("Additional information required").delivery_status, "delivered")

        with patch("manufacturing.services.urlopen", side_effect=self.deliver_to_hub):
            response = head.post(
                f"/api/v1/manufacturing/compliance/events/{restriction.event_id}/retry/", {}, format="json",
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "delivered")
        audit = ComplianceAuditEvent.objects.get(action="Manufacturing Hub event sent again")
        self.assertEqual((audit.actor, audit.previous_status, audit.new_status), (self.actor, "failed", "delivered"))
        self.institution.refresh_from_db()
        hub_application.refresh_from_db()
        self.assertEqual(self.institution.eligibility, "Restricted")
        self.assertEqual(hub_application.status, "Additional information required")

    def test_decision_the_hub_ignored_is_not_recorded_as_delivered(self):
        head = self.make_actor_head()
        older = self.exhausted_event("Restricted")
        self.assertEqual(self.send_newer("Conditionally approved").delivery_status, "delivered")
        url = f"/api/v1/manufacturing/compliance/events/{older.event_id}/retry/"

        with patch("manufacturing.services.urlopen", side_effect=self.deliver_to_hub):
            response = head.post(url, {}, format="json")
            self.assertEqual(response.data["status"], "superseded", response.data)
            # The same event sent once more, as when the first answer never arrived.
            ManufacturingIntegrationEvent.objects.filter(pk=older.pk).update(delivery_status="failed")
            response = head.post(url, {}, format="json")
            self.assertEqual(response.data["status"], "superseded", response.data)
        self.institution.refresh_from_db()
        self.assertEqual(self.institution.eligibility, "Conditional")

    def test_answer_that_does_not_confirm_the_event_counts_as_failed(self):
        class Response:
            status = 200

            def read(self):
                return b"<html>Maintenance</html>"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch("manufacturing.services.urlopen", return_value=Response()):
            with self.captureOnCommitCallbacks(execute=True):
                event = publish_hub_event("eligibility", self.application, self.actor, {"value": "Approved"})
        event.refresh_from_db()
        self.assertEqual(event.delivery_status, "failed")


class ManufacturingHubSectionFourTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("journey-owner@example.com", "Password-2026!")
        self.organisation = Organisation.objects.create(
            name="Journey Test Manufacturer", organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        self.institution = ManufacturingInstitution.objects.create(
            organisation=self.organisation, confirmed_model="Dual participation",
        )
        OrganisationMembership.objects.create(
            organisation=self.organisation, user=self.user, role=MembershipRole.MEMBER, is_active=True,
        )
        self.appointment = HubAppointment.objects.create(
            institution=self.institution, user=self.user, role="Managing Director", status="Approved",
        )
        HubContext.objects.create(user=self.user, appointment=self.appointment)
        self.journey = HubJourney.objects.create(
            institution=self.institution, demand="10", dispatched="10",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_partial_receipts_accumulate_until_the_commitment_is_received(self):
        self.appointment.role = "Warehouse Coordinator"
        self.appointment.save(update_fields=["role", "updated_at"])
        self.journey.commitment_status = "Accepted"
        self.journey.save(update_fields=["commitment_status", "updated_at"])
        url = f"/api/v1/manufacturing/hub/journeys/{self.journey.reference}/steps/"

        first = self.client.post(url, {"step": "receive", "received": "4"}, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(str(first.data["received"]), "4.000")
        second = self.client.post(url, {"step": "receive", "received": "6"}, format="json")
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(str(second.data["received"]), "10.000")
        excess = self.client.post(url, {"step": "receive", "received": "1"}, format="json")
        self.assertEqual(excess.status_code, 400)

    def test_withdrawn_returned_application_can_be_replaced_and_submitted(self):
        from manufacturing.models import ManufacturingApplication

        admin = User.objects.create_user("resubmit-admin@example.com", "Password-2026!", portal="manufacturing")
        OrganisationMembership.objects.create(
            organisation=self.organisation, user=admin, role=MembershipRole.OWNER, is_active=True,
        )
        appointment = HubAppointment.objects.create(
            institution=self.institution, user=admin, role="Institutional Administrator", status="Approved",
        )
        HubContext.objects.create(user=admin, appointment=appointment)
        hub_application = InstitutionApplication.objects.create(
            institution=self.institution, applicant=admin, path="existing",
            status="Additional information required", stage=16,
        )
        desk_application = ManufacturingApplication.objects.create(
            organisation=self.organisation, institution_name=self.organisation.name,
            location="Lagos", classification="Manufacturer", status="Additional information required",
            source_hub_application=hub_application.id,
        )
        client = APIClient()
        client.force_authenticate(admin)

        reopened = client.post("/api/v1/manufacturing/hub/applications/institution/reopen/", {}, format="json")
        self.assertEqual(reopened.status_code, 200, reopened.data)
        withdrawn = client.post("/api/v1/manufacturing/hub/applications/institution/withdraw/", {}, format="json")
        self.assertEqual(withdrawn.status_code, 200, withdrawn.data)
        desk_application.refresh_from_db()
        self.assertEqual(desk_application.status, "Withdrawn")

        created = client.post(
            "/api/v1/manufacturing/hub/applications/institution/",
            {"path": "existing", "organisation_id": str(self.organisation.id)}, format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        replacement_id = created.data["application"]["id"]
        self.assertNotEqual(replacement_id, str(hub_application.id))
        replacement = InstitutionApplication.objects.get(pk=replacement_id)
        replacement.answers = {str(i): {"completed": True} for i in range(17)}
        replacement.documents = [
            {"category": category, "reference": f"DOC-{i}", "issuer": "Test issuer",
             "issued": "2026-01-01", "expiry": "2027-01-01", "version": 1}
            for i, category in enumerate((
                "Corporate registration", "Representative authority", "Facility evidence",
                "Regulatory evidence", "Quality evidence", "Finance / insurance evidence",
            ))
        ]
        replacement.stage, replacement.declared = 17, True
        replacement.save(update_fields=["answers", "documents", "stage", "declared", "updated_at"])
        submitted = client.post(
            "/api/v1/manufacturing/hub/applications/institution/submit/",
            {"declared": True}, format="json",
        )
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(ManufacturingApplication.objects.filter(organisation=self.organisation).count(), 2)

    def test_partial_deliveries_can_be_recorded_until_full_dispatch_is_accepted(self):
        url = f"/api/v1/manufacturing/hub/journeys/{self.journey.reference}/steps/"
        first = self.client.post(url, {"step": "delivery", "quantity": "4"}, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(str(first.data["delivered_quantity"]), "4.000")
        self.assertFalse(first.data["delivered"])

        second = self.client.post(url, {"step": "delivery", "quantity": "6"}, format="json")
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(str(second.data["delivered_quantity"]), "10.000")
        self.assertTrue(second.data["delivered"])

        repeated = self.client.post(url, {"step": "delivery", "quantity": "1"}, format="json")
        self.assertEqual(repeated.status_code, 400)

    def test_delivery_without_a_quantity_accepts_all_that_remains(self):
        url = f"/api/v1/manufacturing/hub/journeys/{self.journey.reference}/steps/"
        first = self.client.post(url, {"step": "delivery", "quantity": "4"}, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        rest = self.client.post(url, {"step": "delivery"}, format="json")
        self.assertEqual(rest.status_code, 200, rest.data)
        self.assertEqual(str(rest.data["delivered_quantity"]), "10.000")
        self.assertTrue(rest.data["delivered"])

    def test_manufacturing_join_must_complete_professional_application_before_role_access(self):
        institution_org = Organisation.objects.create(
            name="Joinable Manufacturer", organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        institution = ManufacturingInstitution.objects.create(organisation=institution_org)
        admin = User.objects.create_user("institution-admin@example.com", "Password-2026!")
        OrganisationMembership.objects.create(
            organisation=institution_org, user=admin, role=MembershipRole.OWNER,
            is_active=True, approved_by=admin, approved_at=timezone.now(),
        )
        joiner = User.objects.create_user("new-operator@example.com", "Password-2026!", portal="manufacturing")
        join_client = APIClient()
        join_client.force_authenticate(joiner)
        requested = join_client.post(
            "/api/v1/manufacturing/hub/applications/institution/",
            {"path": "join", "join_code": institution_org.join_code, "hub_role": "Production Manager"},
            format="json",
        )
        self.assertEqual(requested.status_code, 201, requested.data)
        join_request = JoinRequest.objects.get(pk=requested.data["join_request_id"])
        self.assertEqual(join_request.job_title, "Production Manager")

        admin_client = APIClient()
        admin_client.force_authenticate(admin)
        decided = admin_client.post(
            f"/api/v1/join-requests/{join_request.id}/decide/",
            {"decision": "approved", "role": MembershipRole.MEMBER}, format="json",
        )
        self.assertEqual(decided.status_code, 200, decided.data)
        self.assertFalse(HubAppointment.objects.filter(institution=institution, user=joiner, status="Approved").exists())
        self.assertFalse(OrganisationMembership.objects.filter(organisation=institution_org, user=joiner, is_active=True).exists())
        professional = ProfessionalApplication.objects.get(institution=institution, user=joiner)
        self.assertEqual(professional.role, "Production Manager")
        self.assertEqual(professional.status, "Draft")

        facility = HubFacility.objects.create(institution=institution, name="Main Plant", location="Lagos")
        stages = [
            {"name": "New Operator", "contact": "new-operator@example.com", "identity": "ID-1"},
            {"appointment": "Offer", "department": "Production", "designation": "Manager", "employment": "Full time", "date": "2026-12-01"},
            {"role": "Production Manager", "responsibilities": "Production oversight"},
            {"school": "Example University", "qualification": "BEng", "date": "2020-01-01"},
            {"body": "Engineering Council", "ref": "REG-1", "status": "Active"},
            {"years": "3", "experience": "Production"},
            {"process": "Assembly", "material": "Lithium", "evidence": "EXP-1"},
            {"facility": facility.reference, "line": "LINE-1"},
            {"activities": "Production planning", "limits": "Plant"},
        ]
        for number_, fields in enumerate(stages, 1):
            response = join_client.patch(
                f"/api/v1/manufacturing/hub/professionals/stages/{number_}/",
                {"application": str(professional.id), "fields": fields}, format="json",
            )
            self.assertEqual(response.status_code, 200, response.data)
        for category in ("Appointment", "Identity", "Technical qualification", "Competency evidence"):
            response = join_client.post(
                "/api/v1/manufacturing/hub/professionals/documents/",
                {"application": str(professional.id), "category": category, "reference": f"DOC-{category}",
                 "issuer": "Example issuer", "issued": "2026-01-01", "expiry": "2027-01-01"},
                format="json",
            )
            self.assertEqual(response.status_code, 201, response.data)
        response = join_client.patch(
            "/api/v1/manufacturing/hub/professionals/stages/10/",
            {"application": str(professional.id), "fields": {}}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        response = join_client.patch(
            "/api/v1/manufacturing/hub/professionals/stages/11/",
            {"application": str(professional.id), "declared": True}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        submitted = join_client.post(
            "/api/v1/manufacturing/hub/professionals/submit/",
            {"application": str(professional.id), "declared": True}, format="json",
        )
        self.assertEqual(submitted.status_code, 200, submitted.data)

        admin_appointment = HubAppointment.objects.create(
            institution=institution, user=admin, role="Institutional Administrator", status="Approved",
        )
        HubContext.objects.update_or_create(user=admin, defaults={"appointment": admin_appointment})
        approved = admin_client.post(
            f"/api/v1/manufacturing/hub/professionals/{professional.id}/decision/",
            {"outcome": "Approved", "reason": "Application complete."}, format="json",
        )
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertTrue(HubAppointment.objects.filter(institution=institution, user=joiner, role="Production Manager", status="Approved").exists())
        self.assertTrue(OrganisationMembership.objects.filter(organisation=institution_org, user=joiner, is_active=True).exists())

    def test_duplicate_institution_name_returns_clear_validation_error(self):
        duplicate = Organisation.objects.create(
            name="Already Registered Manufacturer",
            organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        user = User.objects.create_user("new-founder@example.com", "Password-2026!", portal="manufacturing")
        client = APIClient()
        client.force_authenticate(user)
        response = client.post(
            "/api/v1/manufacturing/hub/applications/institution/",
            {"path": "new", "name": duplicate.name.lower(), "registration_number": "RC-901"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("name", response.data["error"]["details"])

    def test_approving_professional_application_preserves_owner_membership(self):
        admin = User.objects.create_user("hub-owner-approver@example.com", "Password-2026!")
        OrganisationMembership.objects.create(
            organisation=self.organisation, user=admin, role=MembershipRole.ADMIN, is_active=True,
        )
        applicant = User.objects.create_user("existing-owner@example.com", "Password-2026!")
        OrganisationMembership.objects.create(
            organisation=self.organisation, user=applicant, role=MembershipRole.OWNER,
            is_active=True,
        )
        application = ProfessionalApplication.objects.create(
            institution=self.institution, user=applicant, role="Production Manager",
            status="Pending administrator approval", answers={"8": {"activities": "Production planning"}},
        )
        admin_appointment = HubAppointment.objects.create(
            institution=self.institution, user=admin, role="Institutional Administrator", status="Approved",
        )
        HubContext.objects.create(user=admin, appointment=admin_appointment)
        client = APIClient()
        client.force_authenticate(admin)
        response = client.post(
            f"/api/v1/manufacturing/hub/professionals/{application.id}/decision/",
            {"outcome": "Approved", "reason": "Role application reviewed."}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        membership = OrganisationMembership.objects.get(organisation=self.organisation, user=applicant)
        self.assertEqual(membership.role, MembershipRole.OWNER)


class ManufacturingHubMembershipTests(TestCase):
    """Hub access follows the person's membership of the institution."""

    def setUp(self):
        self.organisation, self.institution = self.make_institution("Membership Test Manufacturer")
        self.admin, self.admin_appointment = self.appoint(
            "membership-admin@example.com", "Institutional Administrator", MembershipRole.ADMIN,
        )
        self.member, self.member_appointment = self.appoint(
            "membership-member@example.com", "Managing Director", MembershipRole.MEMBER,
        )
        self.context_url = "/api/v1/manufacturing/hub/context/"

    def make_institution(self, name):
        organisation = Organisation.objects.create(
            name=name, organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        institution = ManufacturingInstitution.objects.create(
            organisation=organisation, confirmed_model="Dual participation",
        )
        return organisation, institution

    def appoint(self, email, role, membership_role, institution=None):
        institution = institution or self.institution
        user = User.objects.create_user(email, "Password-2026!")
        OrganisationMembership.objects.create(
            organisation=institution.organisation, user=user, role=membership_role, is_active=True,
        )
        appointment = HubAppointment.objects.create(
            institution=institution, user=user, role=role, status="Approved",
        )
        HubContext.objects.create(user=user, appointment=appointment)
        return user, appointment

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def end(self, user, appointment, reason="Left the institution."):
        return self.client_for(user).post(
            f"/api/v1/manufacturing/hub/appointments/{appointment.id}/end/", {"reason": reason}, format="json",
        )

    def test_suspended_member_loses_hub_access_until_activated(self):
        client = self.client_for(self.member)
        self.assertEqual(client.get(self.context_url).status_code, 200)
        journey = HubJourney.objects.create(institution=self.institution, demand="10", dispatched="10")

        membership = OrganisationMembership.objects.get(user=self.member)
        membership.is_active = False
        membership.save(update_fields=["is_active", "updated_at"])
        self.assertEqual(client.get(self.context_url).status_code, 403)
        chosen = client.post(self.context_url, {"appointment_id": str(self.member_appointment.id)}, format="json")
        self.assertEqual(chosen.status_code, 404, chosen.data)
        delivery = client.post(
            f"/api/v1/manufacturing/hub/journeys/{journey.reference}/steps/",
            {"step": "delivery", "quantity": "10"}, format="json",
        )
        self.assertEqual(delivery.status_code, 403, delivery.data)
        journey.refresh_from_db()
        self.assertFalse(journey.delivered)

        membership.is_active = True
        membership.save(update_fields=["is_active", "updated_at"])
        self.assertEqual(client.get(self.context_url).status_code, 200)

    def test_removed_administrator_cannot_read_the_institutions_applications(self):
        ProfessionalApplication.objects.create(
            institution=self.institution, user=self.member, role="Production Manager", status="Draft",
        )
        url = "/api/v1/manufacturing/hub/professionals/"
        client = self.client_for(self.admin)
        self.assertEqual(len(client.get(url).data), 1)
        OrganisationMembership.objects.filter(user=self.admin).delete()
        self.assertEqual(client.get(url).data, [])
        self.assertEqual(client.get(self.context_url).status_code, 403)

    def test_another_institution_is_still_open_after_leaving_one(self):
        _, second = self.make_institution("Second Membership Manufacturer")
        OrganisationMembership.objects.create(
            organisation=second.organisation, user=self.member, role=MembershipRole.MEMBER, is_active=True,
        )
        kept = HubAppointment.objects.create(
            institution=second, user=self.member, role="Plant Manager", status="Approved",
        )
        OrganisationMembership.objects.filter(user=self.member, organisation=self.organisation).delete()
        response = self.client_for(self.member).get(self.context_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["appointment_id"], str(kept.id))
        self.assertEqual([row["id"] for row in response.data["appointments"]], [str(kept.id)])

    def test_administrator_can_end_an_appointment(self):
        listed = self.client_for(self.admin).get("/api/v1/manufacturing/hub/appointments/")
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(len(listed.data), 2)

        self.assertEqual(self.end(self.admin, self.member_appointment, reason="").status_code, 400)
        response = self.end(self.admin, self.member_appointment)
        self.assertEqual(response.status_code, 200, response.data)
        self.member_appointment.refresh_from_db()
        self.assertEqual(self.member_appointment.status, "Ended")
        self.assertEqual(self.client_for(self.member).get(self.context_url).status_code, 403)
        audit = HubAuditEvent.objects.get(action="Manufacturing Hub appointment ended")
        self.assertEqual(audit.actor, self.admin)
        self.assertEqual(audit.details["reason"], "Left the institution.")
        self.assertEqual(self.end(self.admin, self.member_appointment).status_code, 400)

    def test_only_an_administrator_of_the_same_institution_can_end_an_appointment(self):
        self.assertEqual(self.end(self.member, self.admin_appointment).status_code, 403)
        self.assertEqual(
            self.client_for(self.member).get("/api/v1/manufacturing/hub/appointments/").status_code, 403,
        )
        _, other = self.make_institution("Other Membership Manufacturer")
        outsider, _ = self.appoint(
            "membership-outsider@example.com", "Institutional Administrator", MembershipRole.OWNER, other,
        )
        self.assertEqual(self.end(outsider, self.member_appointment).status_code, 404)
        self.assertEqual(self.end(self.admin, self.admin_appointment).status_code, 403)
        self.member_appointment.refresh_from_db()
        self.assertEqual(self.member_appointment.status, "Approved")

    def test_appointment_of_an_organisation_administrator_ends_only_after_the_membership_changes(self):
        second, appointment = self.appoint(
            "membership-second-admin@example.com", "Institutional Administrator", MembershipRole.ADMIN,
        )
        self.assertEqual(self.end(self.admin, appointment).status_code, 400)
        OrganisationMembership.objects.filter(user=second).update(role=MembershipRole.MEMBER)
        self.assertEqual(self.end(self.admin, appointment).status_code, 200)

    def test_appointment_is_not_approved_for_a_suspended_member(self):
        applicant = User.objects.create_user("membership-suspended@example.com", "Password-2026!")
        OrganisationMembership.objects.create(
            organisation=self.organisation, user=applicant, role=MembershipRole.MEMBER, is_active=False,
        )
        row = ProfessionalApplication.objects.create(
            institution=self.institution, user=applicant, role="Production Manager",
            status="Pending administrator approval",
        )
        response = self.client_for(self.admin).post(
            f"/api/v1/manufacturing/hub/professionals/{row.id}/decision/",
            {"outcome": "Approved", "reason": "Reviewed."}, format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        row.refresh_from_db()
        self.assertEqual(row.status, "Pending administrator approval")
        self.assertFalse(HubAppointment.objects.filter(user=applicant).exists())


class ManufacturingHubApplicationTests(TestCase):
    """How an institution's application and the desk's copy of it stay in step."""

    def setUp(self):
        self.organisation = Organisation.objects.create(
            name="Application Test Manufacturer", organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        self.institution = ManufacturingInstitution.objects.create(organisation=self.organisation)
        self.admin = self.make_admin("application-admin@example.com")
        appointment = HubAppointment.objects.create(
            institution=self.institution, user=self.admin, role="Institutional Administrator", status="Approved",
        )
        HubContext.objects.create(user=self.admin, appointment=appointment)
        self.client = self.client_for(self.admin)
        self.url = "/api/v1/manufacturing/hub/applications/institution/"

    def make_admin(self, email):
        user = User.objects.create_user(email, "Password-2026!", portal="manufacturing")
        OrganisationMembership.objects.create(
            organisation=self.organisation, user=user, role=MembershipRole.ADMIN, is_active=True,
        )
        return user

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def make_application(self, hub_status, desk_status):
        row = InstitutionApplication.objects.create(
            institution=self.institution, applicant=self.admin, path="new", status=hub_status,
            stage=17, answers={str(i): {"completed": True} for i in range(17)},
            documents=[{"category": category} for category in INSTITUTION_DOCUMENTS],
        )
        desk = ManufacturingApplication.objects.create(
            organisation=self.organisation, institution_name=self.organisation.name, location="Lagos",
            classification="Manufacturer", status=desk_status, source_hub_application=row.id,
        )
        return row, desk

    def test_submitting_again_puts_the_application_back_with_the_desk(self):
        row, desk = self.make_application("Additional information required", "Additional information required")
        response = self.client.post(f"{self.url}submit/", {"declared": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["compliance_application_reference"], desk.reference)
        row.refresh_from_db()
        self.assertEqual(row.status, "Pending independent assessment")
        version = desk.version
        desk.refresh_from_db()
        self.assertEqual(desk.status, "Intake review")
        self.assertEqual(desk.version, version + 1)
        audit = ComplianceAuditEvent.objects.get(action="Manufacturing application submitted again")
        self.assertEqual(audit.record_reference, desk.reference)

    def test_submitting_again_leaves_a_status_the_desk_has_since_moved_on(self):
        _, desk = self.make_application("Draft", "Assessment in progress")
        response = self.client.post(f"{self.url}submit/", {"declared": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        desk.refresh_from_db()
        self.assertEqual(desk.status, "Assessment in progress")

    def test_new_application_is_refused_at_the_start_while_the_desk_holds_one(self):
        payload = {"path": "existing", "organisation_id": str(self.organisation.id)}
        row, desk = self.make_application("Conditionally approved", "Conditionally approved")
        for hub_status, desk_status in (
            ("Conditionally approved", "Conditionally approved"), ("Suspended", "Restricted"), ("Deferred", "Deferred"),
        ):
            InstitutionApplication.objects.filter(pk=row.pk).update(status=hub_status)
            ManufacturingApplication.objects.filter(pk=desk.pk).update(status=desk_status)
            response = self.client.post(self.url, payload, format="json")
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn(desk.reference, str(response.data))
        self.assertEqual(InstitutionApplication.objects.count(), 1)

        InstitutionApplication.objects.filter(pk=row.pk).update(status="Declined")
        ManufacturingApplication.objects.filter(pk=desk.pk).update(status="Declined")
        response = self.client.post(self.url, payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(InstitutionApplication.objects.count(), 2)

    def test_second_administrator_can_open_the_hub_while_the_desk_holds_the_application(self):
        row, _ = self.make_application("Conditionally approved", "Conditionally approved")
        second = self.make_admin("application-second-admin@example.com")
        response = self.client_for(second).post(
            self.url, {"path": "existing", "organisation_id": str(self.organisation.id)}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["application"]["id"], str(row.id))
        self.assertEqual(InstitutionApplication.objects.count(), 1)
        self.assertEqual(self.client_for(second).get("/api/v1/manufacturing/hub/context/").status_code, 200)

    def test_new_institution_is_refused_when_the_desk_already_holds_its_name(self):
        desk = ManufacturingApplication.objects.create(
            institution_name="Paper Application Manufacturer", location="Lagos", classification="Manufacturer",
        )
        response = self.client.post(
            self.url,
            {"path": "new", "name": "Paper application manufacturer", "registration_number": "RC-902"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertNotIn(desk.reference, str(response.data))
        self.assertFalse(Organisation.objects.filter(name__iexact="Paper application manufacturer").exists())
