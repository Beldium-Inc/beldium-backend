from datetime import timedelta
from tempfile import TemporaryDirectory

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from mining import checklist
from mining.models import (
    Application,
    Inspection,
    LicenceDoc,
    MineSite,
    NonConformity,
    ReviewSection,
    SectionKey,
    SiteStatus,
)
from organisations.models import MembershipRole, Organisation, OrganisationMembership, OrganisationType


# Uploads in these tests go to a throwaway folder, never to the repo media
# folder. The holder is kept at module level so the folder lasts for the whole
# run and is removed when the process exits.
_MEDIA_HOLDER = TemporaryDirectory()
MEDIA_TEMP_ROOT = _MEDIA_HOLDER.name


def make_user(email, **extra):
    return User.objects.create_user(email=email, password="Str0ng-Passw0rd!", email_verified_at=timezone.now(), **extra)


def make_org(name, org_type):
    return Organisation.objects.create(name=name, organisation_type=org_type, verification_status="verified")


class MiningTestCase(APITestCase):
    """Three audiences over one register, which is what every test needs."""

    def setUp(self):
        self.desk_org = make_org("Beldium Compliance Desk", OrganisationType.COMPLIANCE_PARTNER)
        self.regulator_org = make_org("Minerals Oversight Directorate", OrganisationType.REGULATOR)
        self.miner_org = make_org("Jos Tin Mining Ltd", OrganisationType.MINING_COMPANY)
        self.other_org = make_org("Kaduna Gold Mining Enterprises", OrganisationType.MINING_COMPANY)

        self.operator = make_user("operator@beldium.test")
        OrganisationMembership.objects.create(organisation=self.desk_org, user=self.operator, role=MembershipRole.REVIEWER)

        self.regulator = make_user("regulator@beldium.test")
        OrganisationMembership.objects.create(organisation=self.regulator_org, user=self.regulator, role=MembershipRole.READ_ONLY)

        self.miner = make_user("miner@jos.test")
        OrganisationMembership.objects.create(organisation=self.miner_org, user=self.miner, role=MembershipRole.OWNER)

        self.outsider = make_user("outsider@kaduna.test")
        OrganisationMembership.objects.create(organisation=self.other_org, user=self.outsider, role=MembershipRole.OWNER)

        self.site = MineSite.objects.create(
            organisation=self.miner_org,
            name="Jos Tin Site A",
            mineral="Tin",
            state="Plateau",
            status=SiteStatus.UNDER_REVIEW,
            compliance_score=58,
        )
        ReviewSection.objects.bulk_create(
            [ReviewSection(site=self.site, key=key) for key, _ in SectionKey.choices]
        )

    def complete(self, site):
        """Answer every required prompt on every section."""
        for section in site.sections.all():
            section.fields = [
                {"label": prompt, "value": "Declared"} for prompt in checklist.required_prompts(section.key)
            ]
            section.save()
        return site


class AudienceTests(MiningTestCase):
    def test_capabilities_reflect_membership_not_a_client_claim(self):
        self.client.force_authenticate(self.operator)
        response = self.client.get(reverse("mining-capabilities"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["audience"], "operator")
        self.assertTrue(response.data["can_decide"])

        self.client.force_authenticate(self.regulator)
        response = self.client.get(reverse("mining-capabilities"))
        self.assertEqual(response.data["audience"], "regulator")
        self.assertFalse(response.data["can_decide"])

        self.client.force_authenticate(self.miner)
        response = self.client.get(reverse("mining-capabilities"))
        self.assertEqual(response.data["audience"], "miner")
        self.assertFalse(response.data["can_decide"])

    def test_user_without_any_membership_is_refused(self):
        self.client.force_authenticate(make_user("nobody@example.test"))
        self.assertEqual(self.client.get(reverse("mining-site-list")).status_code, 403)

    def test_anonymous_is_refused(self):
        self.assertEqual(self.client.get(reverse("mining-site-list")).status_code, 401)


class MineSiteScopingTests(MiningTestCase):
    def test_operator_sees_whole_register(self):
        MineSite.objects.create(organisation=self.other_org, name="Kaduna Gold Site A", mineral="Gold", state="Kaduna")
        self.client.force_authenticate(self.operator)
        response = self.client.get(reverse("mining-site-list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 2)

    def test_regulator_sees_whole_register_read_only(self):
        self.client.force_authenticate(self.regulator)
        response = self.client.get(reverse("mining-site-list"))
        self.assertEqual(response.data["count"], 1)
        response = self.client.patch(reverse("mining-site-detail", args=[self.site.id]), {"name": "Renamed"})
        self.assertEqual(response.status_code, 403)

    def test_miner_sees_only_own_sites(self):
        MineSite.objects.create(organisation=self.other_org, name="Kaduna Gold Site A", mineral="Gold", state="Kaduna")
        self.client.force_authenticate(self.miner)
        response = self.client.get(reverse("mining-site-list"))
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], str(self.site.id))

    def test_outsider_cannot_read_or_write_another_orgs_site(self):
        self.client.force_authenticate(self.outsider)
        response = self.client.get(reverse("mining-site-detail", args=[self.site.id]))
        self.assertEqual(response.status_code, 404)
        response = self.client.patch(reverse("mining-site-detail", args=[self.site.id]), {"name": "Hijacked"})
        self.assertEqual(response.status_code, 404)

    def test_site_creation_seeds_ten_sections(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(reverse("mining-site-list"), {
            "organisation": str(self.miner_org.id), "name": "Jos Tin Site B", "mineral": "Tin", "state": "Plateau",
        })
        self.assertEqual(response.status_code, 201, response.data)
        site = MineSite.objects.get(id=response.data["id"])
        self.assertEqual(site.sections.count(), len(SectionKey.choices))

    def test_miner_cannot_register_site_for_another_organisation(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(reverse("mining-site-list"), {
            "organisation": str(self.other_org.id), "name": "Hijack Site", "mineral": "Tin", "state": "Plateau",
        })
        self.assertEqual(response.status_code, 403)


class ReviewSectionTests(MiningTestCase):
    def test_miner_can_save_own_section(self):
        self.client.force_authenticate(self.miner)
        url = reverse("mining-site-section", args=[self.site.id, SectionKey.CORPORATE])
        response = self.client.patch(url, {"fields": [{"label": "Registered name", "value": "Jos Tin Mining Ltd"}]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def test_outsider_cannot_save_section(self):
        self.client.force_authenticate(self.outsider)
        url = reverse("mining-site-section", args=[self.site.id, SectionKey.CORPORATE])
        response = self.client.patch(url, {"fields": []}, format="json")
        # The site itself is outside the outsider's queryset scope, so the
        # lookup fails before the ownership check is ever reached.
        self.assertEqual(response.status_code, 404)

    def test_only_operator_can_review_a_section(self):
        self.client.force_authenticate(self.miner)
        url = reverse("mining-site-review-section", args=[self.site.id, SectionKey.CORPORATE])
        response = self.client.post(url, {"status": "verified"})
        self.assertEqual(response.status_code, 403)

        self.client.force_authenticate(self.operator)
        response = self.client.post(url, {"status": "verified", "score": 90})
        self.assertEqual(response.status_code, 200, response.data)
        section = self.site.sections.get(key=SectionKey.CORPORATE)
        self.assertEqual(section.status, "verified")
        self.assertEqual(section.score, 90)

    def test_reviewer_at_an_unverified_compliance_partner_cannot_review_a_section(self):
        """A compliance-partner org only grants desk power once Beldium has
        verified it. Signing up as a compliance partner and adding a
        reviewer does not itself unlock review actions; that self-declared
        organisation_type is worth nothing until an admin verifies the org,
        exactly like a mining company's own verification gate.
        """
        pending_desk_org = Organisation.objects.create(
            name="New Compliance Partner Ltd",
            organisation_type=OrganisationType.COMPLIANCE_PARTNER,
            verification_status="under_review",
        )
        pending_reviewer = make_user("reviewer@new-partner.test")
        OrganisationMembership.objects.create(
            organisation=pending_desk_org, user=pending_reviewer, role=MembershipRole.REVIEWER
        )

        self.client.force_authenticate(pending_reviewer)
        url = reverse("mining-site-review-section", args=[self.site.id, SectionKey.CORPORATE])
        response = self.client.post(url, {"status": "verified", "score": 90})
        self.assertEqual(response.status_code, 403, response.data)


class SiteVerificationOutcomeTests(MiningTestCase):
    def verify(self, key):
        url = reverse("mining-site-review-section", args=[self.site.id, key])
        return self.client.post(url, {"status": "verified"})

    def test_verifying_every_section_makes_the_site_operational(self):
        self.client.force_authenticate(self.operator)
        keys = [key for key, _ in SectionKey.choices]
        for key in keys[:-1]:
            self.assertEqual(self.verify(key).status_code, 200)
        self.site.refresh_from_db()
        self.assertEqual(self.site.status, SiteStatus.UNDER_REVIEW)
        self.assertEqual(self.site.compliance_score, 90)
        self.assertEqual(self.site.risk, "low")

        self.verify(keys[-1])
        self.site.refresh_from_db()
        self.assertEqual(self.site.status, SiteStatus.OPERATIONAL)
        self.assertEqual(self.site.compliance_score, 100)

    def test_full_verification_approves_the_miners_application_and_timeline(self):
        from mining.models import Application

        application = Application.objects.create(organisation=self.miner_org, site=self.site, site_name="Jos Tin Site A")
        self.client.force_authenticate(self.operator)
        for key, _ in SectionKey.choices:
            self.verify(key)
        application.refresh_from_db()
        self.assertEqual(application.status, "approved")

        self.client.force_authenticate(self.miner)
        data = self.client.get(reverse("organisation-timeline", args=[self.miner_org.id])).data
        stages = {s["key"]: s for s in data["stages"]}
        self.assertEqual(stages["site_verification"]["state"], "complete")
        self.assertEqual(data["sites"], {"verified": 1, "total": 1})

    def test_rejecting_a_section_takes_the_site_back_under_review(self):
        self.client.force_authenticate(self.operator)
        for key, _ in SectionKey.choices:
            self.verify(key)
        url = reverse("mining-site-review-section", args=[self.site.id, SectionKey.CORPORATE])
        self.client.post(url, {"status": "rejected", "note": "Certificate expired"})
        self.site.refresh_from_db()
        self.assertEqual(self.site.status, SiteStatus.UNDER_REVIEW)
        self.assertEqual(self.site.compliance_score, 90)


class NonConformityTests(MiningTestCase):
    def test_only_operator_can_raise_a_finding(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(reverse("mining-non-conformity-list"), {
            "site": str(self.site.id), "title": "Missing PPE register", "severity": "major",
            "deadline": (timezone.localdate() + timedelta(days=14)).isoformat(),
        })
        self.assertEqual(response.status_code, 403)

        self.client.force_authenticate(self.operator)
        response = self.client.post(reverse("mining-non-conformity-list"), {
            "site": str(self.site.id), "title": "Missing PPE register", "severity": "major",
            "deadline": (timezone.localdate() + timedelta(days=14)).isoformat(),
        })
        self.assertEqual(response.status_code, 201, response.data)

    def test_miner_can_submit_corrective_action_and_operator_can_close(self):
        finding = NonConformity.objects.create(
            site=self.site, title="Missing PPE register", severity="major",
            deadline=timezone.localdate() + timedelta(days=14),
        )
        self.client.force_authenticate(self.outsider)
        response = self.client.post(reverse("mining-non-conformity-submissions", args=[finding.id]), {"message": "Fixed"})
        # The finding is outside the outsider's queryset scope, so the lookup
        # fails before the ownership check is ever reached.
        self.assertEqual(response.status_code, 404)

        self.client.force_authenticate(self.miner)
        response = self.client.post(reverse("mining-non-conformity-submissions", args=[finding.id]), {"message": "PPE register restored"})
        self.assertEqual(response.status_code, 201, response.data)

        self.client.force_authenticate(self.operator)
        response = self.client.post(reverse("mining-non-conformity-close", args=[finding.id]), {"accept": True})
        self.assertEqual(response.status_code, 200, response.data)
        finding.refresh_from_db()
        self.assertEqual(finding.status, NonConformity.Status.CLOSED)

    def test_closing_without_evidence_is_refused(self):
        finding = NonConformity.objects.create(
            site=self.site, title="Missing PPE register", severity="major",
            deadline=timezone.localdate() + timedelta(days=14),
        )
        self.client.force_authenticate(self.operator)
        response = self.client.post(reverse("mining-non-conformity-close", args=[finding.id]), {"accept": True})
        self.assertEqual(response.status_code, 409)


class InspectionTests(MiningTestCase):
    def test_only_operator_can_schedule(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(reverse("mining-inspection-list"), {"site": str(self.site.id), "type": "routine"})
        self.assertEqual(response.status_code, 403)

        self.client.force_authenticate(self.operator)
        response = self.client.post(reverse("mining-inspection-list"), {"site": str(self.site.id), "type": "routine"})
        self.assertEqual(response.status_code, 201, response.data)


class DashboardTests(MiningTestCase):
    def test_dashboard_returns_totals(self):
        self.client.force_authenticate(self.operator)
        response = self.client.get(reverse("mining-dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("totals", response.data)
        self.assertEqual(response.data["totals"]["sites"], 1)

    def test_dashboard_scopes_to_miner_org(self):
        MineSite.objects.create(organisation=self.other_org, name="Kaduna Gold Site A", mineral="Gold", state="Kaduna")
        self.client.force_authenticate(self.miner)
        response = self.client.get(reverse("mining-dashboard"))
        self.assertEqual(response.data["totals"]["sites"], 1)


class ChecklistTests(MiningTestCase):
    def test_checklist_has_ten_sections(self):
        self.client.force_authenticate(self.miner)
        response = self.client.get(reverse("mining-checklist"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["sections"]), len(SectionKey.choices))


@override_settings(MEDIA_ROOT=MEDIA_TEMP_ROOT)
class UploadDownloadTests(MiningTestCase):
    def _file(self, name="doc.pdf"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, b"%PDF-1.4 test content", content_type="application/pdf")

    def test_evidence_upload_and_download_round_trip(self):
        self.client.force_authenticate(self.miner)
        section = self.site.sections.get(key=SectionKey.CORPORATE)
        url = reverse("mining-site-section-evidence", args=[self.site.id, SectionKey.CORPORATE])
        response = self.client.post(url, {"name": "CAC Certificate", "file": self._file()}, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        evidence_id = response.data["id"]

        download_url = reverse("mining-site-download-evidence", args=[self.site.id, evidence_id])
        response = self.client.get(download_url)
        self.assertEqual(response.status_code, 200)

        self.client.force_authenticate(self.outsider)
        response = self.client.get(download_url)
        self.assertEqual(response.status_code, 404)

    def test_photo_evidence_upload_with_pillow_13(self):
        from io import BytesIO

        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image

        from mining.models import Evidence

        photo = BytesIO()
        Image.new("RGB", (8, 8), color=(20, 80, 120)).save(photo, format="JPEG")
        self.client.force_authenticate(self.miner)
        url = reverse("mining-site-section-evidence", args=[self.site.id, SectionKey.CORPORATE])
        response = self.client.post(url, {
            "name": "Site photo", "kind": "image",
            "file": SimpleUploadedFile("site-photo.jpg", photo.getvalue(), content_type="image/jpeg"),
        }, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        evidence = Evidence.objects.get(pk=response.data["id"])
        with evidence.file.open("rb") as saved_photo:
            with Image.open(saved_photo) as image:
                image.verify()
        self.assertEqual(self.client.get(reverse(
            "mining-site-download-evidence", args=[self.site.id, evidence.id]
        )).status_code, 200)

    def test_licence_upload_and_download_round_trip(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(reverse("mining-licence-list"), {
            "site": str(self.site.id), "number": "ML-001", "type": "Mining Lease", "file": self._file("licence.pdf"),
        }, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        licence_id = response.data["id"]

        download_url = reverse("mining-licence-download", args=[licence_id])
        response = self.client.get(download_url)
        self.assertEqual(response.status_code, 200)

    def test_document_upload_review_and_download(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(reverse("mining-document-list"), {
            "site": str(self.site.id), "name": "Fire Safety Certificate", "file": self._file("fire.pdf"),
        }, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        document_id = response.data["id"]

        self.client.force_authenticate(self.operator)
        response = self.client.post(reverse("mining-document-review", args=[document_id]), {"status": "verified"})
        self.assertEqual(response.status_code, 200, response.data)

        download_url = reverse("mining-document-download", args=[document_id])
        response = self.client.get(download_url)
        self.assertEqual(response.status_code, 200)


class ApplicationTests(MiningTestCase):
    def test_miner_can_file_application_for_own_org(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(reverse("mining-application-list"), {
            "organisation": str(self.miner_org.id), "site_name": "New Site", "mineral": "Tin",
        })
        self.assertEqual(response.status_code, 201, response.data)

    def test_miner_cannot_file_for_another_org(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(reverse("mining-application-list"), {
            "organisation": str(self.other_org.id), "site_name": "New Site", "mineral": "Tin",
        })
        self.assertEqual(response.status_code, 403)


class ApplicationClaimTests(MiningTestCase):
    """Multiple verified compliance-partner orgs see the same register — one
    claiming an application must lock the rest out, since a plain PATCH to
    assigned_to used to let anyone silently overwrite anyone else's claim."""

    def setUp(self):
        super().setUp()
        self.application = Application.objects.create(
            organisation=self.miner_org, site=self.site, site_name=self.site.name, mineral="Tin",
        )
        second_desk = make_org("Second Compliance Partner", OrganisationType.COMPLIANCE_PARTNER)
        self.second_reviewer = make_user("reviewer2@second-desk.test")
        OrganisationMembership.objects.create(
            organisation=second_desk, user=self.second_reviewer, role=MembershipRole.REVIEWER
        )

    def claim_url(self):
        return reverse("mining-application-claim", args=[self.application.id])

    def release_url(self):
        return reverse("mining-application-release", args=[self.application.id])

    def test_reviewer_can_claim_an_unclaimed_application(self):
        self.client.force_authenticate(self.operator)
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 200, response.data)
        self.application.refresh_from_db()
        self.assertEqual(self.application.assigned_to_id, self.operator.id)

    def test_a_second_reviewer_cannot_claim_an_already_claimed_application(self):
        self.client.force_authenticate(self.operator)
        self.client.post(self.claim_url())

        self.client.force_authenticate(self.second_reviewer)
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"]["code"], "already_claimed")
        self.application.refresh_from_db()
        self.assertEqual(self.application.assigned_to_id, self.operator.id)

    def test_a_plain_patch_cannot_set_assigned_to(self):
        self.client.force_authenticate(self.operator)
        response = self.client.patch(
            reverse("mining-application-detail", args=[self.application.id]),
            {"assigned_to": str(self.second_reviewer.id)},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.assigned_to_id)

    def test_miner_cannot_claim_an_application(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 403)

    def test_claimant_can_release_and_another_reviewer_can_then_claim(self):
        self.client.force_authenticate(self.operator)
        self.client.post(self.claim_url())
        release_response = self.client.post(self.release_url())
        self.assertEqual(release_response.status_code, 200, release_response.data)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.assigned_to_id)

        self.client.force_authenticate(self.second_reviewer)
        response = self.client.post(self.claim_url())
        self.assertEqual(response.status_code, 200, response.data)
        self.application.refresh_from_db()
        self.assertEqual(self.application.assigned_to_id, self.second_reviewer.id)

    def test_a_reviewer_cannot_release_someone_elses_claim(self):
        self.client.force_authenticate(self.operator)
        self.client.post(self.claim_url())

        self.client.force_authenticate(self.second_reviewer)
        response = self.client.post(self.release_url())
        self.assertEqual(response.status_code, 403)


class OrganisationVerificationTests(MiningTestCase):
    def url(self, decision):
        return reverse("mining-organisation-decision", args=[self.miner_org.id, decision])

    def test_desk_cannot_decide_without_claiming_the_application(self):
        self.client.force_authenticate(self.operator)
        self.assertEqual(self.client.post(self.url("verify")).status_code, 403)
        self.assertEqual(self.client.post(self.url("reject"), {"reason": "x"}).status_code, 403)

    def test_miner_cannot_verify_own_organisation(self):
        self.client.force_authenticate(self.miner)
        self.assertEqual(self.client.post(self.url("verify")).status_code, 403)


@override_settings(MEDIA_ROOT=MEDIA_TEMP_ROOT)
class InfoRequestResponseTests(MiningTestCase):
    """A miner answers an information request with files the desk can review."""

    def setUp(self):
        super().setUp()
        from mining.models import InfoRequest

        self.info_request = InfoRequest.objects.create(
            site=self.site, section=SectionKey.ENVIRONMENTAL, subject="Certified turbidity",
            details="The exact turbidity documents", requested_by=self.operator,
        )
        self.site.sections.filter(key=SectionKey.ENVIRONMENTAL).update(status="info_requested")

    def _file(self, name="turbidity.pdf"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, b"%PDF-1.4 test content", content_type="application/pdf")

    def respond_url(self):
        return reverse("mining-info-request-respond", args=[self.info_request.id])

    def test_response_files_become_pending_site_documents(self):
        from mining.models import DocumentRecord

        self.client.force_authenticate(self.miner)
        response = self.client.post(
            self.respond_url(), {"message": "Lab certificate attached", "files": [self._file()]}, format="multipart"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "responded")
        self.assertEqual(len(response.data["response_documents"]), 1)
        document = DocumentRecord.objects.get(id=response.data["response_documents"][0]["id"])
        self.assertEqual(document.site, self.site)
        self.assertEqual(document.status, DocumentRecord.Status.PENDING)
        section = self.site.sections.get(key=SectionKey.ENVIRONMENTAL)
        self.assertEqual(section.status, "under_review")

    def test_a_response_needs_a_message_or_a_file(self):
        self.client.force_authenticate(self.miner)
        response = self.client.post(self.respond_url(), {"message": "  "}, format="multipart")
        self.assertEqual(response.status_code, 400)

    def test_open_request_is_a_miner_notification_and_response_is_a_desk_notification(self):
        self.client.force_authenticate(self.miner)
        titles = [n["title"] for n in self.client.get(reverse("mining-dashboard")).data["notifications"]]
        self.assertIn("Information requested: Certified turbidity", titles)

        self.client.post(self.respond_url(), {"message": "Attached", "files": [self._file()]}, format="multipart")
        self.client.force_authenticate(self.operator)
        titles = [n["title"] for n in self.client.get(reverse("mining-dashboard")).data["notifications"]]
        self.assertIn("Response received: Certified turbidity", titles)

    def test_flagged_section_is_a_miner_notification(self):
        self.client.force_authenticate(self.operator)
        self.client.post(
            reverse("mining-site-review-section", args=[self.site.id, SectionKey.CORPORATE]),
            {"status": "flagged", "note": "Director ID does not match CAC record."},
        )
        self.client.force_authenticate(self.miner)
        bodies = [n["body"] for n in self.client.get(reverse("mining-dashboard")).data["notifications"]]
        self.assertTrue(any("Director ID does not match" in b for b in bodies))


@override_settings(MEDIA_ROOT=MEDIA_TEMP_ROOT)
class ApplicationDecisionTests(MiningTestCase):
    """The claimed reviewer verifies an application once every document is verified."""

    def setUp(self):
        super().setUp()
        from mining.models import DocumentRecord
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.application = Application.objects.create(
            organisation=self.miner_org, site=self.site, site_name=self.site.name, mineral="Tin",
        )
        self.document = DocumentRecord.objects.create(
            site=self.site, name="Certificate of incorporation",
            file=SimpleUploadedFile("cac.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        self.miner_org.verification_status = "under_review"
        self.miner_org.save()
        self.client.force_authenticate(self.operator)

    def approve_url(self):
        return reverse("mining-application-approve", args=[self.application.id])

    def test_approval_requires_a_claim(self):
        response = self.client.post(self.approve_url())
        self.assertEqual(response.status_code, 403)

    def test_approval_is_blocked_until_documents_are_verified(self):
        self.client.post(reverse("mining-application-claim", args=[self.application.id]))
        response = self.client.post(self.approve_url())
        self.assertEqual(response.status_code, 409)
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, Application.Status.PENDING)

    def verify_org_url(self):
        return reverse("mining-application-verify-organisation", args=[self.application.id])

    def test_site_cannot_be_verified_before_the_organisation(self):
        self.client.post(reverse("mining-application-claim", args=[self.application.id]))
        self.document.status = "verified"
        self.document.save()
        response = self.client.post(self.approve_url())
        self.assertEqual(response.status_code, 409)
        self.assertIn("Verify the mining organisation first.", response.data["error"]["details"]["blockers"])

    def test_organisation_needs_its_documents_verified(self):
        self.client.post(reverse("mining-application-claim", args=[self.application.id]))
        self.assertEqual(self.client.post(self.verify_org_url()).status_code, 409)

    def test_staged_verification_organisation_then_site(self):
        from mining.models import DocumentRecord
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.client.post(reverse("mining-application-claim", args=[self.application.id]))
        self.document.status = "verified"
        self.document.save()
        response = self.client.post(self.verify_org_url())
        self.assertEqual(response.status_code, 200, response.data)
        self.miner_org.refresh_from_db()
        self.assertEqual(self.miner_org.verification_status, "verified")

        # Still no site documents: the site stays closed.
        self.assertEqual(self.client.post(self.approve_url()).status_code, 409)
        site_doc = DocumentRecord.objects.create(
            site=self.site, name="Environmental management plan",
            file=SimpleUploadedFile("emp.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        self.assertEqual(self.client.post(self.approve_url()).status_code, 409)
        site_doc.status = "verified"
        site_doc.save()

        response = self.client.post(self.approve_url())
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "approved")
        self.site.refresh_from_db()
        self.assertEqual(self.site.status, SiteStatus.OPERATIONAL)

    def _pdf(self, name="cac-corrected.pdf"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, b"%PDF-1.4 corrected", content_type="application/pdf")

    def review_url(self, document_id):
        return reverse("mining-document-review", args=[document_id])

    def test_rejected_document_stops_blocking_once_its_replacement_is_verified(self):
        from mining.models import DocumentRecord, InfoRequest

        self.client.post(reverse("mining-application-claim", args=[self.application.id]))
        response = self.client.post(self.review_url(self.document.id), {"status": "rejected", "notes": "Scan is unreadable."})
        self.assertEqual(response.status_code, 200, response.data)
        # The rejection reaches the miner as a request tied to that document.
        info_request = InfoRequest.objects.get(document=self.document)
        self.assertEqual(info_request.status, InfoRequest.Status.OPEN)
        self.assertEqual(info_request.details, "Scan is unreadable.")
        self.assertEqual(self.client.post(self.verify_org_url()).status_code, 409)

        self.client.force_authenticate(self.miner)
        response = self.client.post(
            reverse("mining-info-request-respond", args=[info_request.id]),
            {"message": "Clean scan attached", "files": [self._pdf()]}, format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.document.refresh_from_db()
        self.assertEqual(self.document.status, DocumentRecord.Status.SUPERSEDED)
        replacement = DocumentRecord.objects.get(replaces=self.document)
        # Same name, so it is still an organisation paper and reviewed as one.
        self.assertEqual(replacement.name, self.document.name)
        self.assertEqual(replacement.status, DocumentRecord.Status.PENDING)

        self.client.force_authenticate(self.operator)
        # A pending replacement still holds the organisation back...
        self.assertEqual(self.client.post(self.verify_org_url()).status_code, 409)
        # ...the retired original cannot be reviewed again...
        self.assertEqual(self.client.post(self.review_url(self.document.id), {"status": "verified"}).status_code, 409)
        # ...and accepting the replacement is all it takes.
        self.assertEqual(self.client.post(self.review_url(replacement.id), {"status": "verified"}).status_code, 200)
        info_request.refresh_from_db()
        self.assertEqual(info_request.status, InfoRequest.Status.CLOSED)
        response = self.client.post(self.verify_org_url())
        self.assertEqual(response.status_code, 200, response.data)
        self.miner_org.refresh_from_db()
        self.assertEqual(self.miner_org.verification_status, "verified")

    def test_rejecting_a_replacement_reopens_the_same_request(self):
        from mining.models import DocumentRecord, InfoRequest

        self.client.post(reverse("mining-application-claim", args=[self.application.id]))
        self.client.post(self.review_url(self.document.id), {"status": "rejected"})
        info_request = InfoRequest.objects.get(document=self.document)
        self.client.force_authenticate(self.miner)
        self.client.post(
            reverse("mining-info-request-respond", args=[info_request.id]), {"files": [self._pdf()]}, format="multipart",
        )
        replacement = DocumentRecord.objects.get(replaces=self.document)

        self.client.force_authenticate(self.operator)
        self.client.post(self.review_url(replacement.id), {"status": "rejected", "notes": "Wrong company."})
        self.assertEqual(InfoRequest.objects.count(), 1)
        info_request.refresh_from_db()
        self.assertEqual(info_request.status, InfoRequest.Status.OPEN)
        self.assertEqual(info_request.document_id, replacement.id)
        self.assertEqual(info_request.details, "Wrong company.")

    def test_miner_replaces_a_rejected_document_directly(self):
        from mining.models import DocumentRecord, InfoRequest

        self.document.status = "rejected"
        self.document.save()
        info_request = InfoRequest.objects.create(site=self.site, document=self.document, subject="Replace it")
        replace_url = reverse("mining-document-replace", args=[self.document.id])

        # The desk reviews documents; it does not file them.
        self.assertEqual(self.client.post(replace_url, {"file": self._pdf()}, format="multipart").status_code, 403)
        self.client.force_authenticate(self.outsider)
        self.assertEqual(self.client.post(replace_url, {"file": self._pdf()}, format="multipart").status_code, 404)

        self.client.force_authenticate(self.miner)
        response = self.client.post(replace_url, {"file": self._pdf()}, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["replaces"], self.document.id)
        self.document.refresh_from_db()
        self.assertEqual(self.document.status, DocumentRecord.Status.SUPERSEDED)
        info_request.refresh_from_db()
        self.assertEqual(info_request.status, InfoRequest.Status.RESPONDED)
        # Replacing twice would leave two live copies of one paper.
        self.assertEqual(self.client.post(replace_url, {"file": self._pdf()}, format="multipart").status_code, 409)

    def test_filed_document_cannot_be_edited_or_deleted_around_the_review(self):
        from mining.models import DocumentRecord

        self.document.status = "verified"
        self.document.save()
        old_file = self.document.file.name
        detail = reverse("mining-document-detail", args=[self.document.id])

        # Swapping the file on a verified document would leave an unread file
        # counting as verified; deleting a rejected one would lift its block.
        for user in (self.miner, self.operator):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.patch(detail, {"file": self._pdf()}, format="multipart").status_code, 405)
            self.assertEqual(self.client.patch(detail, {"name": "Tax clearance certificate"}, format="json").status_code, 405)
            self.assertEqual(self.client.put(detail, {"site": str(self.site.id), "name": "x"}, format="json").status_code, 405)
            self.assertEqual(self.client.delete(detail).status_code, 405)

        self.document.refresh_from_db()
        self.assertEqual(self.document.file.name, old_file)
        self.assertEqual(self.document.name, "Certificate of incorporation")
        self.assertEqual(self.document.status, DocumentRecord.Status.VERIFIED)
        # Reading and filing are untouched.
        self.client.force_authenticate(self.miner)
        self.assertEqual(self.client.get(detail).status_code, 200)

    def test_new_application_reaches_the_desk_bell_and_inbox(self):
        from django.core import mail
        from organisations.models import Organisation

        Organisation.objects.filter(pk__in=[m.organisation_id for m in self.operator.organisation_memberships.all()]).update(
            email="desk@example.com", verification_status="verified",
        )
        self.client.force_authenticate(self.miner)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("mining-application-list"),
                {"organisation": str(self.miner_org.id), "site": str(self.site.id), "site_name": "Pit A", "mineral": "Gold"},
                format="json",
            )
        self.assertEqual(response.status_code, 201, response.data)
        import threading
        for t in threading.enumerate():
            if t is not threading.current_thread() and t.daemon:
                t.join(timeout=5)
        self.assertTrue(any("desk@example.com" in m.to for m in mail.outbox), [m.to for m in mail.outbox])
        self.client.force_authenticate(self.operator)
        titles = [n["title"] for n in self.client.get(reverse("mining-dashboard")).data["notifications"]]
        self.assertTrue(any(t.startswith("New application") for t in titles), titles)

    def test_rejection_needs_a_reason_and_keeps_it(self):
        self.client.post(reverse("mining-application-claim", args=[self.application.id]))
        url = reverse("mining-application-reject", args=[self.application.id])
        self.assertEqual(self.client.post(url, {"reason": ""}).status_code, 400)
        response = self.client.post(url, {"reason": "Licence belongs to another company."})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "rejected")
        self.assertIn("Licence belongs to another company.", response.data["stage"])
