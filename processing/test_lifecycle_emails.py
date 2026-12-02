"""LC-02: the shared milestone emails on the processing application workflow."""
from tempfile import TemporaryDirectory

from django.test import override_settings
from django.urls import reverse

from common.test_lifecycle import LifecycleAssertions, inline
from processing.models import ApplicationDecision, ReviewState, SectionKey
from processing.tests import ProcessingTestCase


@inline
@override_settings(MEDIA_ROOT=TemporaryDirectory().name)
class ProcessingLifecycleEmailTests(LifecycleAssertions, ProcessingTestCase):
    def post(self, user, name, application, data=None, *args):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse(f"processing-application-{name}", args=[application.id, *args]),
                                    data or {}, format="json")

    def test_submitted_first_review_and_approval_each_sent_once(self):
        application = self.complete(self.application())
        self.assertEqual(self.post(self.applicant, "submit", application).status_code, 200)
        self.assertEqual(self.milestones(application), ["submitted"])

        # Processing has no claim; the first formal verdict is the pick-up.
        for key in (SectionKey.CORPORATE, SectionKey.QUALITY):
            response = self.post(self.operator, "review-section", application,
                                 {"review_state": ReviewState.VERIFIED}, key)
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.milestones(application), ["submitted", "picked_up"])

        application.sections.update(review_state=ReviewState.VERIFIED)
        response = self.post(self.operator, "decide", application, {"decision": ApplicationDecision.APPROVED})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.milestones(application), ["submitted", "picked_up", "verified"])
        self.assertEqual(len(self.sent_to("applicant@ilesa.test")), 3)

    def test_conditional_approval_is_not_full_verification(self):
        application = self.complete(self.application())
        self.post(self.applicant, "submit", application)
        response = self.post(self.operator, "decide", application, {"decision": ApplicationDecision.CONDITIONAL})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.milestones(application), ["submitted", "picked_up"])

    def test_reviewing_an_unsubmitted_application_is_not_a_pick_up(self):
        application = self.complete(self.application())
        self.post(self.operator, "review-section", application, {"review_state": ReviewState.VERIFIED},
                  SectionKey.CORPORATE)
        self.assertEqual(self.milestones(application), [])
