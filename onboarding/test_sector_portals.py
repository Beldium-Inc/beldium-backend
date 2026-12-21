"""The three operator sites use the shared account API and sector registers."""
import json

from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from accounts.portal import portal_for_origin
from onboarding.models import ParticipantApplication
from onboarding.operator_flow import COMMON, SECTOR_FIELDS, SECOND_EXPORT_DECLARATION
from organisations.models import Organisation, OrganisationMembership, OrganisationType


SITES = {
    "export": ("https://export.beldium.com", OrganisationType.EXPORTER, "exporter", "export-me"),
    "processing": ("https://processing.beldium.com", OrganisationType.PROCESSING_COMPANY, "processor", "processing-capabilities"),
    "warehousing": ("https://warehousing.beldium.com", OrganisationType.WAREHOUSE_OPERATOR, "operator", "warehousing-me"),
}


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SectorPortalTests(APITestCase):
    def setUp(self):
        cache.clear()

    def test_new_origins_register_and_sign_in(self):
        for sector, (origin, _, _, _) in SITES.items():
            with self.subTest(sector=sector):
                self.assertEqual(portal_for_origin(origin), sector)
                self.assertIn(origin, settings.CORS_ALLOWED_ORIGINS)
                self.assertIn(origin, settings.CSRF_TRUSTED_ORIGINS)
                with (settings.BASE_DIR / "deploy/s3/cors-production.json").open() as cors_file:
                    bucket_origins = json.load(cors_file)["CORSRules"][0]["AllowedOrigins"]
                self.assertIn(origin, bucket_origins)
                email = f"{sector}@example.test"
                response = self.client.post(reverse("register"), {
                    "email": email, "password": "SafePassword-2026!", "confirm_password": "SafePassword-2026!",
                    "agreed_terms": True,
                }, HTTP_ORIGIN=origin)
                self.assertEqual(response.status_code, 201, response.data)
                user = User.objects.get(email=email)
                self.assertEqual(user.portal, sector)
                user.email_verified_at = timezone.now()
                user.save(update_fields=["email_verified_at"])
                response = self.client.post(reverse("token"), {"email": email, "password": "SafePassword-2026!"}, HTTP_ORIGIN=origin)
                self.assertEqual(response.status_code, 200, response.data)
                wrong_origin = SITES["processing" if sector == "export" else "export"][0]
                response = self.client.post(reverse("token"), {"email": email, "password": "SafePassword-2026!"}, HTTP_ORIGIN=wrong_origin)
                self.assertEqual(response.status_code, 403, response.data)

    def test_operator_site_options_and_compliance_side_are_separate(self):
        for sector, (origin, _, _, _) in SITES.items():
            options = self.client.get(reverse("onboarding-options"), {"sector": sector}, HTTP_ORIGIN=origin)
            self.assertEqual(options.status_code, 200)
            self.assertEqual([dashboard["key"] for dashboard in options.data["dashboards"]], ["applicant"])
            self.assertEqual([option["key"] for option in options.data["dashboards"][0]["options"]], ["register", "join"])
            partner = self.client.get(reverse("onboarding-options"), {"sector": sector}, HTTP_ORIGIN="https://compliance.beldium.com")
            self.assertEqual([dashboard["key"] for dashboard in partner.data["dashboards"]], ["partner"])

    def test_approval_links_existing_participant_to_sector_register(self):
        staff = User.objects.create_user("staff@example.test", "SafePassword-2026!", is_staff=True)
        for sector, (_, organisation_type, seat, me_url) in SITES.items():
            owner = User.objects.create_user(f"owner-{sector}@example.test", "SafePassword-2026!")
            member = User.objects.create_user(f"member-{sector}@example.test", "SafePassword-2026!")
            organisation = Organisation.objects.create(name=f"{sector} company", organisation_type=organisation_type,
                                                       verification_status="under_review", email=f"{sector}@example.test")
            OrganisationMembership.objects.create(organisation=organisation, user=owner, role="owner")
            OrganisationMembership.objects.create(organisation=organisation, user=member, role="member")
            ParticipantApplication.objects.create(organisation=organisation, sector=sector, status="submitted", created_by=owner)
            self.client.force_authenticate(staff)
            decision = self.client.post(reverse("organisation-decide", args=[organisation.pk]), {"decision": "verified"})
            self.assertEqual(decision.status_code, 200, decision.data)
            self.client.force_authenticate(member)
            identity = self.client.get(reverse("onboarding-me"), {"sector": sector})
            self.assertEqual(identity.data["dashboard"], seat)
            sector_me = self.client.get(reverse(me_url))
            self.assertEqual(sector_me.status_code, 200, sector_me.data)
            if sector == "processing":
                self.assertEqual(sector_me.data["audience"], "processor")
            else:
                self.assertEqual(sector_me.data["audience"], seat)
                key = "exporters" if sector == "export" else "warehouses"
                self.assertEqual(len(sector_me.data[key]), 1)
                self.assertEqual(sector_me.data[key][0]["name"], organisation.name)

    def test_new_operator_draft_saves_steps_and_legacy_form_is_locked(self):
        owner = User.objects.create_user("export-owner@example.test", "SafePassword-2026!", portal="export")
        self.client.force_authenticate(owner)
        created = self.client.post(reverse("participant-application-list"), {
            "sector": "export", "name": "New Exporter Ltd", "registration_number": "RC-2026-001",
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["flow_version"], 2)
        application_id = created.data["id"]
        step_url = reverse("participant-application-step", args=[application_id, 1])
        self.assertEqual(self.client.get(step_url).data["data"]["registeredName"], "New Exporter Ltd")
        saved = self.client.patch(step_url, {"registeredName": "New Exporter Ltd"}, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(self.client.get(step_url).data["data"]["registeredName"], "New Exporter Ltd")
        outsider = User.objects.create_user("outsider@example.test", "SafePassword-2026!", portal="export")
        self.client.force_authenticate(outsider)
        self.assertEqual(self.client.get(step_url).status_code, 404)
        self.assertEqual(self.client.patch(step_url, {"registeredName": "Stolen"}, format="json").status_code, 404)
        self.client.force_authenticate(owner)
        legacy = self.client.patch(reverse("participant-application-save-section", args=[application_id, "company"]), {
            "legalName": "Changed through old form",
        }, format="json")
        self.assertEqual(legacy.status_code, 409, legacy.data)

    def test_compliance_account_cannot_register_an_operator_company(self):
        user = User.objects.create_user("compliance@example.test", "SafePassword-2026!", portal="compliance")
        self.client.force_authenticate(user)
        response = self.client.post(reverse("participant-application-list"), {
            "sector": "export", "name": "Wrong Portal Ltd",
        }, format="json")
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(ParticipantApplication.objects.exists())

    def test_operator_submit_requires_all_steps_and_creates_desk_record(self):
        from export.models import ExportApplication
        from processing.models import ProcessingApplication
        from warehousing.models import WarehousingApplication

        desk_models = {"export": ExportApplication, "processing": ProcessingApplication,
                       "warehousing": WarehousingApplication}
        for sector in SITES:
            with self.subTest(sector=sector):
                owner = User.objects.create_user(f"submit-{sector}@example.test", "SafePassword-2026!", portal=sector)
                self.client.force_authenticate(owner)
                created = self.client.post(reverse("participant-application-list"), {
                    "sector": sector, "name": f"{sector} submit company", "registration_number": f"RC-{sector}",
                }, format="json")
                self.assertEqual(created.status_code, 201, created.data)
                app_id = created.data["id"]
                submit_url = reverse("participant-application-submit-operator", args=[app_id])
                self.assertEqual(self.client.post(submit_url).status_code, 400)
                for number in range(1, 9):
                    fields = COMMON.get(number, ()) + SECTOR_FIELDS[sector].get(number, ())
                    data = {field: True if field in {"authorised", "accurate", "authority", "notApproval"}
                            else [{"name": "example"}] if field in {"facilities", "equipment", "readiness"}
                            else ["example"] if field == "mineralProducts"
                            else "example" for field in fields}
                    if number == 8 and sector == "export":
                        data["secondDeclarationConfirmed"] = True
                    saved = self.client.patch(reverse("participant-application-step", args=[app_id, number]), data, format="json")
                    self.assertEqual(saved.status_code, 200, saved.data)
                if sector == "export":
                    declaration = self.client.get(reverse("participant-application-step", args=[app_id, 8]))
                    self.assertEqual(declaration.data["second_declaration_text"], SECOND_EXPORT_DECLARATION)
                submitted = self.client.post(submit_url)
                self.assertEqual(submitted.status_code, 200, submitted.data)
                self.assertTrue(submitted.data["reference"])
                self.assertEqual(submitted.data["status"], "submitted")
                self.assertEqual(desk_models[sector].objects.count(), 1)
                self.assertEqual(self.client.patch(reverse("participant-application-step", args=[app_id, 1]),
                                                   {"registeredName": "changed"}, format="json").status_code, 409)
