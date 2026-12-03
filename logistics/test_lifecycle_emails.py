"""LC-02: the three milestone emails for logistics organisations and independent operators."""
from datetime import timedelta

from django.core import mail
from django.urls import reverse
from django.utils import timezone

from common import lifecycle
from common.models import LifecycleEmailStatus
from common.test_lifecycle import LifecycleAssertions, inline
from logistics.tests import LogisticsTestCase


@inline
class LogisticsLifecycleEmailTests(LifecycleAssertions, LogisticsTestCase):
    def post(self, user, name, application, data=None):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse(f"logistics-application-{name}", args=[application.id]), data or {},
                                    format="json")

    def ready(self, **overrides):
        return self.complete_application(self.make_application(**overrides))

    def test_organisation_gets_each_milestone_once(self):
        application = self.ready()
        self.assertEqual(self.post(self.owner, "submit", application).status_code, 200)
        self.assertEqual(self.milestones(application), ["submitted"])
        submitted = self.sent_to("ops@ilesa.example")[0]
        application.refresh_from_db()
        self.assertIn(self.company.reference, submitted.subject)
        self.assertIn("waiting for a Beldium compliance officer", submitted.body)
        self.assertIn("https://compliance.example.test/logistics/partner/application", submitted.body)

        # Opening or claiming is not a pick-up; the formal start of review is.
        application.reviewer = self.reviewer
        application.save(update_fields=["reviewer"])
        self.client.force_authenticate(self.reviewer)
        self.client.get(reverse("logistics-application-detail", args=[application.id]))
        self.assertEqual(self.milestones(application), ["submitted"])
        self.assertEqual(self.post(self.reviewer, "start-review", application).status_code, 200)
        # A repeated click is refused by the state check and sends nothing.
        self.assertEqual(self.post(self.reviewer, "start-review", application).status_code, 409)
        self.assertEqual(self.milestones(application), ["submitted", "picked_up"])
        self.assertIn("under review", self.sent_to("ops@ilesa.example")[1].subject)

        self.assertEqual(self.post(self.reviewer, "decide", application,
                                   {"status": "approved", "rationale": "All checks passed"}).status_code, 200)
        self.assertEqual(self.milestones(application), ["submitted", "picked_up", "verified"])
        verified = self.sent_to("ops@ilesa.example")[2]
        self.assertIn("fully verified", verified.subject)
        self.assertIn("Status: Verified", verified.body)
        self.assertEqual(len(mail.outbox), 3)
        self.assertTrue(all(row.status == LifecycleEmailStatus.SENT for row in lifecycle.log_for(application)))

    def test_conditional_approval_is_not_full_verification(self):
        application = self.ready(status="under_review", reviewer=self.reviewer)
        response = self.post(self.reviewer, "decide", application, {
            "status": "conditionally_approved", "rationale": "One follow-up",
            "conditions": [{"title": "Fleet register", "description": "Upload it.",
                            "due_date": str(timezone.localdate() + timedelta(days=14))}],
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn("verified", self.milestones(application))
        self.assertFalse(any("fully verified" in message.subject for message in mail.outbox))

    def test_refused_submission_sends_nothing(self):
        application = self.make_application()
        self.assertEqual(self.post(self.owner, "submit", application).status_code, 409)
        self.assertEqual(self.milestones(application), [])
        self.assertEqual(mail.outbox, [])

    def test_wrong_role_cannot_trigger_a_milestone(self):
        application = self.ready(status="submitted", reviewer=self.reviewer)
        self.assertEqual(self.post(self.owner, "start-review", application).status_code, 403)
        self.assertEqual(self.post(self.outsider, "decide", application,
                                   {"status": "approved", "rationale": "x"}).status_code, 404)
        self.assertEqual(self.milestones(application), [])

    def test_independent_operator_is_addressed_as_one_with_its_portal_link(self):
        self.owner.portal = "logistics"
        self.owner.save(update_fields=["portal"])
        self.company.representative = {"name": "Danladi Yusuf", "relationship": "Owner-driver"}
        self.company.contact_email = "danladi@owner.example"
        self.company.save(update_fields=["representative", "contact_email"])
        application = self.ready()
        self.post(self.owner, "submit", application)
        message = self.sent_to("danladi@owner.example")[0]
        self.assertIn("independent logistics operator application", message.body)
        self.assertIn("https://logistics.example.test/independent/compliance", message.body)

    def test_resubmission_after_an_information_request_is_acknowledged_again(self):
        application = self.ready()
        self.post(self.owner, "submit", application)
        application.refresh_from_db()
        application.status = "awaiting_information"
        application.save(update_fields=["status"])
        self.assertEqual(self.post(self.owner, "submit", application).status_code, 200)
        self.assertEqual(self.milestones(application), ["submitted", "submitted"])

    def test_reviewer_sees_the_delivery_log_on_the_application(self):
        application = self.ready()
        self.post(self.owner, "submit", application)
        self.client.force_authenticate(self.reviewer)
        rows = self.client.get(reverse("logistics-application-detail", args=[application.id])).data["milestone_emails"]
        self.assertEqual([(r["event"], r["status"], r["recipient"]) for r in rows],
                         [("submitted", "sent", "ops@ilesa.example")])
        self.assertNotIn("body", rows[0])
