"""LC-02: the shared milestone emails on the mining application workflow."""
from tempfile import TemporaryDirectory

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from common.test_lifecycle import LifecycleAssertions, inline
from mining.models import Application, DocumentRecord
from mining.tests import MiningTestCase


@inline
@override_settings(MEDIA_ROOT=TemporaryDirectory().name)
class MiningLifecycleEmailTests(LifecycleAssertions, MiningTestCase):
    def post(self, user, url, data=None):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, data or {})

    def test_filed_claimed_and_verified_each_sent_once(self):
        response = self.post(self.miner, reverse("mining-application-list"), {
            "organisation": str(self.miner_org.id), "site": str(self.site.id),
            "site_name": self.site.name, "mineral": "Tin",
        })
        self.assertEqual(response.status_code, 201, response.data)
        application = Application.objects.get(pk=response.data["id"])
        self.assertEqual(self.milestones(application), ["submitted"])

        claim = reverse("mining-application-claim", args=[application.id])
        self.assertEqual(self.post(self.operator, claim).status_code, 200)
        # Releasing and claiming again is not a second pick-up.
        self.post(self.operator, reverse("mining-application-release", args=[application.id]))
        self.post(self.operator, claim)
        self.assertEqual(self.milestones(application), ["submitted", "picked_up"])

        for name in ("Certificate of incorporation", "Environmental management plan"):
            DocumentRecord.objects.create(
                site=self.site, name=name, status="verified",
                file=SimpleUploadedFile("doc.pdf", b"%PDF-1.4", content_type="application/pdf"),
            )
        self.miner_org.verification_status = "under_review"
        self.miner_org.save()
        self.assertEqual(self.post(self.operator, reverse("mining-application-verify-organisation",
                                                          args=[application.id])).status_code, 200)
        # Verifying the organisation is stage one; the site approval is full verification.
        self.assertEqual(self.milestones(application), ["submitted", "picked_up"])
        response = self.post(self.operator, reverse("mining-application-approve", args=[application.id]))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.milestones(application), ["submitted", "picked_up", "verified"])
        sent = self.sent_to("miner@jos.test")
        self.assertEqual(len(sent), 3)
        self.assertIn(application.reference, sent[2].subject)

    def test_a_refused_approval_sends_nothing(self):
        application = Application.objects.create(organisation=self.miner_org, site=self.site,
                                                 site_name=self.site.name, mineral="Tin", created_by=self.miner)
        self.post(self.operator, reverse("mining-application-claim", args=[application.id]))
        self.assertEqual(self.post(self.operator, reverse("mining-application-approve",
                                                          args=[application.id])).status_code, 409)
        self.assertEqual(self.milestones(application), ["picked_up"])
