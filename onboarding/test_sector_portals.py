"""The three operator sites use the shared account API and sector registers."""
import json
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from accounts.portal import portal_for_origin
from onboarding.models import ParticipantApplication, ParticipantDocument, ParticipantEquipment
from onboarding.operator_flow import (
    COMMON, LIST_FIELDS, READINESS_CATEGORIES, SECTOR_FIELDS, SECOND_EXPORT_DECLARATION,
    required_readiness_categories, required_readiness_entries,
)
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

    def test_readiness_categories_are_served_by_the_api(self):
        response = self.client.get(reverse("participant-application-readiness-categories"), {"sector": "processing"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["provisional"])
        categories = response.data["categories"]
        by_key = {category["key"]: category for category in categories}
        self.assertIn("tailings_management", by_key)
        self.assertEqual(by_key["tailings_management"]["methods"], ["beneficiation", "flotation", "concentration", "gravity_separation"])
        self.assertEqual(by_key["facility_operating_authorisation"]["scope"], "facility")

    def test_readiness_category_lookup_does_not_change_saved_methods(self):
        owner = User.objects.create_user("methods-owner@example.test", "SafePassword-2026!")
        organisation = Organisation.objects.create(name="Methods Ltd", organisation_type=OrganisationType.PROCESSING_COMPANY)
        application = ParticipantApplication.objects.create(
            organisation=organisation, sector="processing", flow_version=2,
            steps={"3": {"methods": ["flotation"], "primaryMethod": "crushing"}}, created_by=owner,
        )
        saved_methods = list(application.steps["3"]["methods"])

        required_readiness_categories(application)
        required_readiness_categories(application)

        self.assertEqual(application.steps["3"]["methods"], saved_methods)

    def test_legacy_operator_draft_migration_requires_admin_and_same_company(self):
        owner = User.objects.create_user("legacy-admin@example.test", "SafePassword-2026!", portal="processing")
        member = User.objects.create_user("legacy-member@example.test", "SafePassword-2026!", portal="processing")
        organisation = Organisation.objects.create(
            name="Legacy Processor Ltd", organisation_type=OrganisationType.PROCESSING_COMPANY,
        )
        OrganisationMembership.objects.create(organisation=organisation, user=owner, role="owner")
        OrganisationMembership.objects.create(organisation=organisation, user=member, role="member")
        legacy = ParticipantApplication.objects.create(
            organisation=organisation, sector="processing", flow_version=1, created_by=owner,
        )
        self.client.force_authenticate(member)
        denied = self.client.post(reverse("participant-application-list"), {
            "sector": "processing", "name": "Legacy Processor Ltd",
        }, format="json")
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertEqual(denied.data["error"]["code"], "legacy_application_not_migratable")
        different_company = self.client.post(reverse("participant-application-list"), {
            "sector": "processing", "name": "A New Processor Ltd",
        }, format="json")
        self.assertEqual(different_company.status_code, 409, different_company.data)
        self.assertEqual(different_company.data["error"]["code"], "already_in_sector")
        legacy.refresh_from_db()
        self.assertEqual(legacy.flow_version, 1)

        self.client.force_authenticate(owner)
        migrated = self.client.post(reverse("participant-application-list"), {
            "sector": "processing", "name": "Legacy Processor Ltd",
        }, format="json")
        self.assertEqual(migrated.status_code, 201, migrated.data)
        self.assertEqual(migrated.data["flow_version"], 2)

    def test_submitted_legacy_application_is_not_migrated(self):
        owner = User.objects.create_user("submitted-legacy@example.test", "SafePassword-2026!", portal="export")
        organisation = Organisation.objects.create(name="Submitted Export Ltd", organisation_type=OrganisationType.EXPORTER)
        OrganisationMembership.objects.create(organisation=organisation, user=owner, role="owner")
        legacy = ParticipantApplication.objects.create(
            organisation=organisation, sector="export", flow_version=1, status="submitted", created_by=owner,
        )
        self.client.force_authenticate(owner)
        response = self.client.post(reverse("participant-application-list"), {
            "sector": "export", "name": "Submitted Export Ltd",
        }, format="json")
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["error"]["code"], "legacy_application_not_migratable")
        legacy.refresh_from_db()
        self.assertEqual(legacy.flow_version, 1)

    def test_legacy_operator_draft_is_upgraded_in_place(self):
        owner = User.objects.create_user("legacy-export@example.test", "SafePassword-2026!", portal="export")
        organisation = Organisation.objects.create(
            name="Legacy Export Ltd", organisation_type=OrganisationType.EXPORTER,
            registration_number="RC-LEGACY",
        )
        OrganisationMembership.objects.create(organisation=organisation, user=owner, role="owner")
        legacy = ParticipantApplication.objects.create(
            organisation=organisation, sector="export", flow_version=1,
            company={"legalName": "Legacy Export Ltd", "rcNumber": "RC-LEGACY"}, created_by=owner,
        )
        self.client.force_authenticate(owner)
        response = self.client.post(reverse("participant-application-list"), {
            "sector": "export", "name": "Legacy Export Ltd", "registration_number": "RC-LEGACY",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["id"], str(legacy.pk))
        self.assertEqual(response.data["flow_version"], 2)
        self.assertEqual(response.data["steps"]["legacySections"]["company"]["rcNumber"], "RC-LEGACY")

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

    def test_operator_evidence_upload_keeps_previous_versions(self):
        owner = User.objects.create_user("evidence@example.test", "SafePassword-2026!", portal="export")
        outsider = User.objects.create_user("other-evidence@example.test", "SafePassword-2026!", portal="export")
        self.client.force_authenticate(owner)
        created = self.client.post(reverse("participant-application-list"), {
            "sector": "export", "name": "Evidence Exporter Ltd",
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        app_id = created.data["id"]
        category = READINESS_CATEGORIES["export"][0][0]
        self.client.patch(reverse("participant-application-step", args=[app_id, 7]), {
            "readiness": [{"category": category, "ready": True}],
        }, format="json")
        detail_url = reverse("participant-application-detail", args=[app_id])
        self.assertIn("steps.7.readiness.0.file", self.client.get(detail_url).data["missing"])
        url = reverse("participant-application-documents", args=[app_id])
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            for version in (1, 2):
                upload = SimpleUploadedFile(f"evidence-{version}.pdf", b"%PDF-1.4 test", content_type="application/pdf")
                response = self.client.post(url, {"title": category, "file": upload}, format="multipart")
                self.assertEqual(response.status_code, 201, response.data)
            documents = list(ParticipantDocument.objects.filter(application_id=app_id).order_by("version"))
            self.assertEqual([(doc.version, doc.is_current) for doc in documents], [(1, False), (2, True)])
            self.assertEqual(documents[1].previous_version_id, documents[0].pk)
            self.assertNotIn("steps.7.readiness.0.file", self.client.get(detail_url).data["missing"])
            old_url = reverse("participant-application-download-document", args=[app_id, documents[0].pk])
            self.assertEqual(self.client.get(old_url).status_code, 200)
            self.client.force_authenticate(outsider)
            self.assertEqual(self.client.get(old_url).status_code, 404)

    def test_operator_submit_requires_all_steps_and_creates_desk_record(self):
        from export.models import ExportApplication
        from export.models import ExportDocument
        from processing.models import ProcessingApplication, ProcessingDocument
        from warehousing.models import WarehousingApplication, WarehousingDocument

        desk_models = {"export": ExportApplication, "processing": ProcessingApplication,
                       "warehousing": WarehousingApplication}
        evidence_models = {"export": ExportDocument, "processing": ProcessingDocument,
                           "warehousing": WarehousingDocument}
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
                            else [{"category": "corporate_registration", "ready": True}] if field == "readiness"
                            else [{"name": "Facility A", "address": "1 Main Road", "state": "Lagos", "lga": "Ikeja",
                                   "capacity": 100, "capacityUnit": "tonnes", "minerals": ["gold"], "methods": ["crushing"],
                                   "facilityType": "covered_warehouse", "storageCondition": "ambient"}] if field == "facilities"
                            else [{"name": "example"}] if field == "equipment"
                            else ["example"] if field in LIST_FIELDS and field not in {"facilities", "equipment", "readiness", "regulatoryReadiness", "applicability"}
                            else [] if field in {"applicability", "regulatoryReadiness"}
                            else 100 if field == "monthlyCapacityKg"
                            else 2020 if field == "yearEstablished"
                            else "operator@example.test" if field == "businessEmail"
                            else "example" for field in fields}
                    if number == 1:
                        application = ParticipantApplication.objects.get(pk=app_id)
                        data["registeredName"] = application.organisation.name
                        data["cacNumber"] = application.organisation.registration_number
                    if number == 3 and sector == "processing":
                        data["primaryMethod"] = "crushing"
                        data["methods"] = ["crushing"]
                    if number == 5 and sector in {"processing", "warehousing"}:
                        application = ParticipantApplication.objects.get(pk=app_id)
                        equipment_field = "equipment" if sector == "processing" else "handlingEquipment"
                        facility_id = application.steps["4"]["facilities"][0]["id"]
                        data[equipment_field] = [{"name": "Crusher", "equipmentType": "crusher", "facilityId": facility_id, "quantity": 1}]
                    if number == 6 and sector == "export":
                        data["regulatoryReadiness"] = [
                            {"category": category[0], "status": "available"}
                            for category in READINESS_CATEGORIES[sector]
                        ]
                    if number == 6 and sector == "processing":
                        application = ParticipantApplication.objects.get(pk=app_id)
                        data["applicability"] = [
                            {"category": category[0], "status": "applicable"}
                            for category in required_readiness_categories(application)
                            if category[0] == "environmental_assessment" or category[4]
                        ]
                    if number == 8 and sector == "export":
                        data["secondDeclarationConfirmed"] = True
                    if number == 7:
                        application = ParticipantApplication.objects.get(pk=app_id)
                        categories = required_readiness_entries(application)
                        data["readiness"] = [
                            {"category": category, "ready": index == 0,
                             **({"facilityId": facility_id} if facility_id else {}),
                             **({"reference": f"REF-{index}", "status": "available"} if sector == "warehousing" else {})}
                            for index, (category, facility_id) in enumerate(categories)
                        ]
                    saved = self.client.patch(reverse("participant-application-step", args=[app_id, number]), data, format="json")
                    self.assertEqual(saved.status_code, 200, saved.data)
                if sector == "export":
                    declaration = self.client.get(reverse("participant-application-step", args=[app_id, 8]))
                    self.assertEqual(declaration.data["second_declaration_text"], SECOND_EXPORT_DECLARATION)
                readiness_url = reverse("participant-application-step", args=[app_id, 7])
                readiness = self.client.get(readiness_url).data["data"]
                self.client.patch(readiness_url, {"readiness": readiness["readiness"][:-1]}, format="json")
                incomplete = self.client.post(submit_url)
                self.assertEqual(incomplete.status_code, 400, incomplete.data)
                self.assertIn("steps.7.readiness.categories", incomplete.data["error"]["details"]["missing"])
                self.client.patch(readiness_url, readiness, format="json")
                with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
                    for version in (1, 2):
                        upload = SimpleUploadedFile(f"corporate-{version}.pdf", b"%PDF-1.4 test", content_type="application/pdf")
                        evidence = self.client.post(reverse("participant-application-documents", args=[app_id]), {
                            "title": readiness["readiness"][0]["category"], "file": upload,
                        }, format="multipart")
                        self.assertEqual(evidence.status_code, 201, evidence.data)
                    submitted = self.client.post(submit_url)
                self.assertEqual(submitted.status_code, 200, submitted.data)
                self.assertTrue(submitted.data["reference"])
                self.assertEqual(submitted.data["status"], "submitted")
                application = ParticipantApplication.objects.get(pk=app_id)
                self.assertEqual(application.organisation.verification_status, "under_review")
                from common.exceptions import ConflictError
                from onboarding.services import create_operator_desk_record
                with self.assertRaises(ConflictError) as conflict:
                    create_operator_desk_record(application)
                self.assertEqual(conflict.exception.code, "desk_application_not_fresh")
                self.assertEqual(desk_models[sector].objects.count(), 1)
                self.assertEqual(list(evidence_models[sector].objects.order_by("version").values_list("version", "is_current")),
                                 [(1, False), (2, True)])
                if sector == "processing":
                    desk_versions = list(ProcessingDocument.objects.order_by("version"))
                    self.assertEqual(desk_versions[1].previous_version_id, desk_versions[0].pk)
                if sector in {"processing", "warehousing"}:
                    self.assertEqual(ParticipantEquipment.objects.filter(application_id=app_id, is_active=True).count(), 1)
                detail_url = reverse("participant-application-detail", args=[app_id])
                self.assertEqual(self.client.get(detail_url).data["desk_application_id"],
                                 str(desk_models[sector].objects.get().pk))
                field = "stage" if sector == "processing" else "status"
                desk_models[sector].objects.update(**{field: "in_review" if sector == "processing" else "under_review"})
                self.assertEqual(self.client.get(detail_url).data["status"], "under_review")
                self.assertEqual(self.client.patch(reverse("participant-application-step", args=[app_id, 1]),
                                                   {"registeredName": "changed"}, format="json").status_code, 409)
