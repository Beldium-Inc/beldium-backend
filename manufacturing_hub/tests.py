from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlparse

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from manufacturing.models import ManufacturingApplication, ManufacturingIntegrationEvent
from manufacturing.services import publish_hub_event
from manufacturing.tasks import retry_integration_events
from manufacturing_hub.models import HubDecision, ManufacturingInstitution
from organisations.models import Organisation, OrganisationType


class ManufacturingHubComplianceEventTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user("approver-event@example.com", "Password-2026!")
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
