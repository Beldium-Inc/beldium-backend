from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from logistics.models import InformationRequest, LogisticsCompany, Notification
from logistics.tests import LogisticsTestCase, make_user
from organisations.models import MembershipRole, Organisation, OrganisationMembership, OrganisationType


class LogisticsNotificationTests(LogisticsTestCase):
    """In-app notifications reach the people who have to act, and say what to do."""

    def make_desk_user(self, email, *, verified=True):
        user = make_user(email)
        desk = Organisation.objects.create(
            name=f"Desk of {email}",
            organisation_type=OrganisationType.COMPLIANCE_PARTNER,
            verification_status="verified" if verified else "under_review",
        )
        OrganisationMembership.objects.create(organisation=desk, user=user, role=MembershipRole.REVIEWER)
        return user

    def titles_for(self, user):
        return list(Notification.objects.filter(recipient=user).values_list("title", flat=True))

    def test_submission_reaches_the_unclaimed_desk_but_not_an_unverified_partner(self):
        desk = self.make_desk_user("desk@partner.test")
        pending = self.make_desk_user("pending@partner.test", verified=False)
        application = self.complete_application(self.make_application())

        self.client.force_authenticate(self.owner)
        response = self.client.post(reverse("logistics-application-submit", args=[application.id]))
        self.assertEqual(response.status_code, 200)

        self.assertIn("New application to review", self.titles_for(desk))
        self.assertEqual(self.titles_for(pending), [])
        # The company hears its own confirmation, not the desk's alert.
        self.assertIn("Application submitted", self.titles_for(self.owner))
        self.assertNotIn("New application to review", self.titles_for(self.owner))

    def test_new_company_registration_reaches_the_desk(self):
        desk = self.make_desk_user("desk@partner.test")
        founder = make_user("founder@new-haulage.test")
        org = Organisation.objects.create(
            name="New Haulage", organisation_type=OrganisationType.LOGISTICS_COMPANY,
        )
        OrganisationMembership.objects.create(organisation=org, user=founder, role=MembershipRole.OWNER)

        self.client.force_authenticate(founder)
        response = self.client.post(reverse("logistics-company-list"), {
            "organisation": str(org.id),
            "contact_name": "Founder",
            "contact_email": "founder@new-haulage.test",
            "contact_phone": "+2348000000001",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)

        self.assertIn("New logistics company registered", self.titles_for(desk))
        self.assertEqual(self.titles_for(founder), [])
        # The desk can open the company the notification points at.
        self.client.force_authenticate(desk)
        listed = self.client.get(reverse("logistics-notification-list")).data["results"]
        self.assertEqual(str(listed[0]["company"]), str(LogisticsCompany.objects.get(organisation=org).id))

    def test_information_request_names_the_documents_and_due_date(self):
        application = self.complete_application(self.make_application(status="under_review", reviewer=self.reviewer))
        due = timezone.localdate() + timedelta(days=7)

        self.client.force_authenticate(self.reviewer)
        response = self.client.post(reverse("logistics-application-requests", args=[application.id]), {
            "reason": "Missing insurance",
            "message": "Please send the current cover.",
            "items": ["Goods-in-transit certificate", "Motor insurance schedule"],
            "due_date": str(due),
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)

        notice = Notification.objects.get(recipient=self.owner)
        self.assertEqual(notice.title, "Information requested: Missing insurance")
        self.assertIn("Goods-in-transit certificate; Motor insurance schedule", notice.body)
        self.assertIn(due.strftime("%d %b %Y"), notice.body)
        # The reviewer who asked is not told about their own request.
        self.assertFalse(Notification.objects.filter(recipient=self.reviewer).exists())

    def test_upload_after_submission_tells_the_reviewer_and_says_it_is_a_new_version(self):
        application = self.make_application(status="awaiting_information", reviewer=self.reviewer)
        first = self.add_document(application, "insurance", document_type="logistics_vehicle_insurance", status="rejected")

        self.client.force_authenticate(self.owner)
        response = self.client.post(reverse("logistics-application-documents", args=[application.id]), {
            "domain": "insurance",
            "document_type": first.document_type,
            "title": "Goods in transit cover",
            "file": SimpleUploadedFile("cover.pdf", b"%PDF-1.4", content_type="application/pdf"),
        }, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)

        notice = Notification.objects.get(recipient=self.reviewer, title="Document uploaded: Goods in transit cover")
        self.assertIn("new version (v2)", notice.body)
        self.assertFalse(Notification.objects.filter(recipient=self.owner, title__startswith="Document uploaded").exists())

    def test_draft_uploads_do_not_notify(self):
        application = self.make_application()
        self.client.force_authenticate(self.owner)
        response = self.client.post(reverse("logistics-application-documents", args=[application.id]), {
            "domain": "insurance",
            "document_type": "logistics_vehicle_insurance",
            "title": "Goods in transit cover",
            "file": SimpleUploadedFile("cover.pdf", b"%PDF-1.4", content_type="application/pdf"),
        }, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertFalse(Notification.objects.exists())

    def test_approval_marks_a_logistics_company_organisation_verified(self):
        self.org.organisation_type = OrganisationType.LOGISTICS_COMPANY
        self.org.verification_status = "under_review"
        self.org.save(update_fields=["organisation_type", "verification_status"])
        application = self.complete_application(self.make_application(status="under_review", reviewer=self.reviewer))

        self.client.force_authenticate(self.reviewer)
        response = self.client.post(reverse("logistics-application-decide", args=[application.id]),
                                    {"status": "approved", "rationale": "All domains passed."}, format="json")
        self.assertEqual(response.status_code, 200, response.data)

        self.org.refresh_from_db()
        self.assertEqual(self.org.verification_status, "verified")
        self.assertEqual(self.org.verified_by, self.reviewer)
        notice = Notification.objects.get(recipient=self.owner)
        self.assertEqual(notice.title, "Application decision: Approved")
        self.assertEqual(notice.body, "All domains passed.")

    def test_rejection_leaves_an_unverified_organisation_alone(self):
        self.org.organisation_type = OrganisationType.LOGISTICS_COMPANY
        self.org.verification_status = "under_review"
        self.org.save(update_fields=["organisation_type", "verification_status"])
        application = self.make_application(status="under_review", reviewer=self.reviewer)

        self.client.force_authenticate(self.reviewer)
        response = self.client.post(reverse("logistics-application-decide", args=[application.id]),
                                    {"status": "rejected", "rationale": "Licence not valid."}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.org.refresh_from_db()
        self.assertEqual(self.org.verification_status, "under_review")

    def test_approval_does_not_touch_a_non_logistics_organisation(self):
        # The base fixture's organisation is a mining company: never verified from here.
        self.org.verification_status = "under_review"
        self.org.save(update_fields=["verification_status"])
        application = self.complete_application(self.make_application(status="under_review", reviewer=self.reviewer))
        self.client.force_authenticate(self.reviewer)
        self.client.post(reverse("logistics-application-decide", args=[application.id]),
                         {"status": "approved", "rationale": "Fine."}, format="json")
        self.org.refresh_from_db()
        self.assertEqual(self.org.verification_status, "under_review")

    def test_outsider_cannot_read_another_companys_notifications(self):
        application = self.complete_application(self.make_application())
        self.client.force_authenticate(self.owner)
        self.client.post(reverse("logistics-application-submit", args=[application.id]))
        self.client.force_authenticate(self.outsider)
        self.assertEqual(self.client.get(reverse("logistics-notification-list")).data["count"], 0)
        self.assertEqual(InformationRequest.objects.count(), 0)
