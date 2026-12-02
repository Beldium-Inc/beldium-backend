"""LC-02: the shared milestone emails, regression-tested on the warehousing workflow."""
from tempfile import TemporaryDirectory

from django.test import override_settings
from django.urls import reverse

from common.test_lifecycle import LifecycleAssertions, inline
from warehousing.tests import WarehousingTestCase


@inline
@override_settings(MEDIA_ROOT=TemporaryDirectory().name)
class WarehousingLifecycleEmailTests(LifecycleAssertions, WarehousingTestCase):
    def post(self, user, name, application, data=None):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse(f"warehousing-application-{name}", args=[application.id]), data or {},
                                    format="json")

    def test_submitted_picked_up_and_verified_each_sent_once(self):
        application = self.complete_application(self.make_application())
        self.assertEqual(self.post(self.owner, "submit", application).status_code, 200)
        application.reviewer = self.reviewer
        application.save(update_fields=["reviewer"])
        self.assertEqual(self.post(self.reviewer, "start-review", application).status_code, 200)
        self.assertEqual(self.post(self.reviewer, "start-review", application).status_code, 409)
        response = self.post(self.reviewer, "decide", application, {"status": "approved", "rationale": "Approved"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.milestones(application), ["submitted", "picked_up", "verified"])
        sent = self.sent_to("warehouse@example.test")
        self.assertEqual(len(sent), 3)
        self.assertIn("warehousing application", sent[0].body)

    def test_rejection_sends_no_verification(self):
        application = self.make_application(status="under_review", reviewer=self.reviewer)
        self.post(self.reviewer, "decide", application, {"status": "rejected", "rationale": "Incomplete"})
        self.assertEqual(self.milestones(application), [])
