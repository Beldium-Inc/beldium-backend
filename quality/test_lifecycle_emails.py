"""LC-02: the shared milestone emails on quality laboratory and professional applications."""
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from compliance.models import ComplianceApplication
from organisations.models import Organisation, OrganisationMembership

from common.test_lifecycle import LifecycleAssertions, inline
from quality import test_onboarding as base
from quality.models import QualityApplication, QualityProfessionalApplication


@inline
class QualityLaboratoryLifecycleEmailTests(LifecycleAssertions, base.MediaTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            "owner@lab.test", first_name="Ngozi", last_name="Eze", email_verified_at=timezone.now())
        self.staff = User.objects.create_user("operator@beldium.test", is_staff=True)
        self.org = Organisation.objects.create(name="Draft Lab", organisation_type="laboratory")
        OrganisationMembership.objects.create(organisation=self.org, user=self.owner, role="owner")
        self.app = ComplianceApplication.objects.create(organisation=self.org, created_by=self.owner, sector="quality")
        self.client.force_authenticate(self.owner)

    url = base.QualityOrganisationOnboardingTests.url
    save = base.QualityOrganisationOnboardingTests.save
    fill = base.QualityOrganisationOnboardingTests.fill

    def post(self, user, url, data=None):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, data or {}, format="json")

    def test_quality_desk_assignment_and_decision_drive_the_milestones(self):
        self.fill()
        self.assertEqual(self.post(self.owner, self.url("submit")).status_code, 200)
        mirror = QualityApplication.objects.get(compliance_application=self.app)
        # The mirror is emailed through the onboarding application, never twice.
        self.assertEqual(self.milestones(self.app), ["submitted"])
        self.assertEqual(self.milestones(mirror), [])

        assign = reverse("quality-application-assign", args=[mirror.id])
        self.assertEqual(self.post(self.staff, assign).status_code, 200)
        self.assertEqual(self.milestones(self.app), ["submitted", "picked_up"])

        decided = self.post(self.staff, reverse("quality-application-decide", args=[mirror.id]),
                            {"status": "approved", "note": "Accredited."})
        self.assertEqual(decided.status_code, 200, decided.data)
        self.assertEqual(self.milestones(self.app), ["submitted", "picked_up", "verified"])
        self.assertEqual(len(mail.outbox), 3)
        self.assertIn("quality and control compliance partner", mail.outbox[0].body)


@inline
class QualityProfessionalLifecycleEmailTests(LifecycleAssertions, base.MediaTestCase):
    def setUp(self):
        super().setUp()
        self.applicant = User.objects.create_user("inspector@field.test", email_verified_at=timezone.now())
        self.staff = User.objects.create_user("operator@beldium.test", is_staff=True)
        self.org = Organisation.objects.create(name="Sahel Inspection", organisation_type="inspection_body",
                                               verification_status="verified")
        self.url = reverse("quality-professional-application-list")

    payload = base.QualityProfessionalApplicationTests.payload

    def test_professional_gets_received_and_verified(self):
        self.client.force_authenticate(self.applicant)
        with self.captureOnCommitCallbacks(execute=True):
            created = self.client.post(self.url, self.payload(), format="multipart")
        self.assertEqual(created.status_code, 201, created.data)
        application = QualityProfessionalApplication.objects.get()
        self.assertEqual(self.milestones(application), ["submitted"])

        self.client.force_authenticate(self.staff)
        decide = reverse("quality-professional-application-decide", args=[application.id])
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(decide, {"status": "approved"}, format="json").status_code, 200)
        self.assertEqual(self.milestones(application), ["submitted", "picked_up", "verified"])
        sent = self.sent_to("inspector@field.test")
        self.assertEqual(len(sent), 3)
        self.assertIn("quality and control professional application", sent[0].body)
