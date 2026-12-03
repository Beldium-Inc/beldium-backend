"""LC-02: the shared milestone emails on compliance partner (and quality) applications."""
from django.urls import reverse
from rest_framework.test import APITestCase

from common.test_lifecycle import LifecycleAssertions, inline
from compliance import test_review_workflow as base


@inline
class CompliancePartnerLifecycleEmailTests(LifecycleAssertions, APITestCase):
    setUp = base.ReviewWorkflowTests.setUp
    upload = base.ReviewWorkflowTests.upload
    url = base.ReviewWorkflowTests.url

    def post(self, user, action, *args, data=None, format="json"):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url(action, *args), data or {}, format=format)

    def test_submitted_first_review_and_verification_each_sent_once(self):
        self.app.status, self.app.submitted_at = "draft", None
        self.app.organisation.name = "Review Org"
        self.app.save()
        response = self.post(self.owner, "submit")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.milestones(self.app), ["submitted"])

        documents = list(self.app.documents.all()[:2])
        self.app.documents.filter(pk__in=[d.pk for d in documents]).update(status="submitted")
        for document in documents:
            response = self.post(self.staff, "review-document", document.id, data={"status": "verified"})
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.milestones(self.app), ["submitted", "picked_up"])

        response = self.post(self.staff, "decide", data={"status": "verified"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.milestones(self.app), ["submitted", "picked_up", "verified"])
        sent = self.sent_to("owner@review.test")
        self.assertEqual(len(sent), 3)
        self.assertIn("compliance partner application", sent[0].body)

    def test_conditional_approval_is_not_full_verification(self):
        response = self.post(self.staff, "decide", data={"status": "conditionally_approved", "conditions": [
            {"title": "Insurance", "description": "Renew insurance", "due_date": self.deadline}]})
        self.assertEqual(response.status_code, 200, response.data)
        # The decision itself is the pick-up for an application nobody reviewed before.
        self.assertEqual(self.milestones(self.app), ["picked_up"])

    def test_applicant_cannot_trigger_a_review_milestone(self):
        response = self.post(self.owner, "decide", data={"status": "verified"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.milestones(self.app), [])
