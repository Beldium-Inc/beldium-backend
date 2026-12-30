from datetime import timedelta
import json
from unittest.mock import patch
from urllib.parse import urlparse

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from django.conf import settings

from accounts.models import User
from manufacturing.models import ManufacturingApplication, ManufacturingIntegrationEvent, ManufacturingNotification
from manufacturing.services import audit_action, publish_hub_event
from manufacturing.tasks import retry_integration_events
from manufacturing_hub.models import HubDecision, ManufacturingInstitution
from organisations.models import Organisation, OrganisationType


class ManufacturingHubComplianceEventTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user("approver-event@example.com", "Password-2026!", is_staff=True)
        self.organisation = Organisation.objects.create(
            name="Event Test Manufacturer", organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
        )
        self.institution = ManufacturingInstitution.objects.create(organisation=self.organisation)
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
        self.assertEqual(HubDecision.objects.filter(institution=self.institution, kind="eligibility", event_id=event.event_id).count(), 1)
        self.assertEqual(ManufacturingIntegrationEvent.objects.filter(event_id=event.event_id).count(), 1)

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

    def test_newer_eligibility_decision_supersedes_failed_older_decision(self):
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

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

            return Response()

        with patch("manufacturing.services.urlopen", side_effect=send_to_hub):
            with self.captureOnCommitCallbacks(execute=True):
                newer = publish_hub_event(
                    "eligibility", self.application, self.actor,
                    {"value": "Restricted", "record": "MER-NEW"},
                )
        self.institution.refresh_from_db()
        self.assertEqual(self.institution.eligibility, "Restricted")

        # Bypass the compliance outbox's stale-event guard to verify that the
        # Hub itself also refuses an older delivery in a worker race.
        response = client.generic(
            "POST", urlparse(settings.MANUFACTURING_HUB_INTEGRATION_URL).path + "/eligibility/",
            data=json.dumps(older.payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(),
            content_type="application/json",
            HTTP_X_BELDIUM_SIGNATURE=older.signature,
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["superseded"])
        self.institution.refresh_from_db()
        self.assertEqual(self.institution.eligibility, "Restricted")
        result = retry_integration_events.run()
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual(older.delivery_status, "superseded")
        self.assertEqual(newer.delivery_status, "delivered")
        self.assertEqual(result["attempted"], 0)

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
