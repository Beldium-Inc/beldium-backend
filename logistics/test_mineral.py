"""LC-03: the mineral haulage declaration and the Mineral transport review."""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from logistics import services
from logistics.models import DomainReview
from logistics.tests import LogisticsTestCase


def yes_declaration(**overrides):
    data = {
        "transports_minerals": True,
        "minerals": ["tin_ore", "columbite"],
        "haulage_services": ["mine_to_warehouse", "facility_to_port"],
        "vehicle_access": ["owned"],
        "payload_tonnes_per_trip": 30,
        "monthly_capacity_tonnes": 900,
        "operating_states": ["Plateau", "Kaduna"],
        "corridors": ["Jos to Kaduna"],
        "authorisation": {
            "status": "held", "reference": "MHA-001", "issuer": "Mines Inspectorate",
            "expires_on": str(timezone.localdate() + timedelta(days=200)),
        },
        "custody": {key: True for key in ("loading", "weighing", "securing", "delivery_evidence", "incident_reporting")},
    }
    data.update(overrides)
    return data


class MineralDeclarationTests(LogisticsTestCase):
    def setUp(self):
        super().setUp()
        # An independent operator whose services do not use the word "mineral".
        self.company.services = ["general freight", "haulage of tin ore"]
        self.company.save(update_fields=["services"])
        self.application = self.make_application()
        self.mineral = self.application.sections.get(key="mineral")

    def save(self, data, user=None):
        self.client.force_authenticate(user or self.owner)
        return self.client.patch(
            reverse("logistics-application-section", args=[self.application.id, "mineral"]),
            {"data": data}, format="json")

    def sign_off(self, applicable, status="passed"):
        self.client.force_authenticate(self.reviewer)
        return self.client.post(
            reverse("logistics-application-review-section", args=[self.application.id, "mineral"]),
            {"status": status, "score": 100, "notes": "Checked", "applicable": applicable}, format="json")

    def test_yes_makes_the_domain_applicable_and_keeps_the_declared_values(self):
        self.assertFalse(self.mineral.applicable)
        response = self.save(yes_declaration())
        self.assertEqual(response.status_code, 200, response.data)
        self.mineral.refresh_from_db()
        self.assertTrue(self.mineral.applicable)
        self.assertEqual(self.mineral.data["monthly_capacity_tonnes"], 900)

    def test_no_is_recorded_and_allows_a_justified_not_applicable_outcome(self):
        self.assertEqual(self.save({"transports_minerals": False}).status_code, 200)
        self.mineral.refresh_from_db()
        self.assertFalse(self.mineral.applicable)
        self.application.status = "under_review"
        self.application.reviewer = self.reviewer
        self.application.save(update_fields=["status", "reviewer"])
        self.assertEqual(self.sign_off(applicable=False).status_code, 200)
        # A "no" cannot be passed as an applicable mineral domain either.
        response = self.sign_off(applicable=True)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"]["code"], "mineral_declared_no")

    def test_incomplete_yes_is_refused_with_the_missing_fields(self):
        response = self.save(yes_declaration(payload_tonnes_per_trip=None, corridors=[], custody={"loading": True}))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"]["code"], "mineral_declaration_incomplete")
        missing = response.data["error"]["details"]["missing"]
        for field in ("payload_tonnes_per_trip", "corridors", "custody"):
            self.assertIn(field, missing)

    def test_answer_must_be_yes_or_no(self):
        response = self.save({"transports_minerals": "maybe"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"]["code"], "mineral_declaration_invalid")

    def test_driver_only_may_declare_capacity_by_assigned_vehicle(self):
        data = yes_declaration(vehicle_access=["driver_only"], capacity_depends_on_assigned_vehicle=True,
                               payload_tonnes_per_trip=None, monthly_capacity_tonnes=None)
        self.assertEqual(self.save(data).status_code, 200)
        data["vehicle_access"] = ["owned"]
        response = self.save(data)
        self.assertEqual(response.status_code, 409)
        self.assertIn("capacity_depends_on_assigned_vehicle", response.data["error"]["details"]["missing"])

    def test_authorisation_may_be_not_applicable_only_with_a_reason(self):
        response = self.save(yes_declaration(authorisation={"status": "not_applicable"}))
        self.assertEqual(response.status_code, 409)
        self.assertIn("authorisation.not_applicable_reason", response.data["error"]["details"]["missing"])
        ok = self.save(yes_declaration(authorisation={"status": "not_applicable",
                                                      "not_applicable_reason": "Aggregate only; no permit applies."}))
        self.assertEqual(ok.status_code, 200, ok.data)

    def test_no_is_refused_when_services_name_mineral_haulage(self):
        self.company.services = ["mineral haulage"]
        self.company.save(update_fields=["services"])
        response = self.save({"transports_minerals": False})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"]["code"], "mineral_declaration_conflict")

    def test_reviewer_cannot_bypass_a_yes_declaration_as_not_applicable(self):
        self.save(yes_declaration())
        self.application.status = "under_review"
        self.application.reviewer = self.reviewer
        self.application.save(update_fields=["status", "reviewer"])
        response = self.sign_off(applicable=False)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"]["code"], "required_domain")

    def test_only_the_company_can_declare(self):
        self.assertEqual(self.save(yes_declaration(), user=self.reviewer).status_code, 403)
        self.assertEqual(self.save(yes_declaration(), user=self.outsider).status_code, 404)

    def test_organisation_free_form_declaration_still_saves(self):
        response = self.save({"declared": True, "category": "Mineral cargo integrity", "items": ["Seals"]})
        self.assertEqual(response.status_code, 200, response.data)


class MineralVerdictConsistencyTests(LogisticsTestCase):
    """The score, the verdict, the warning and approval eligibility must agree."""

    def test_applicability_flip_resets_a_verdict_recorded_without_data(self):
        self.company.services = ["general freight"]
        self.company.save(update_fields=["services"])
        application = self.make_application(status="under_review", reviewer=self.reviewer)
        self.client.force_authenticate(self.reviewer)
        response = self.client.post(
            reverse("logistics-application-review-section", args=[application.id, "mineral"]),
            {"status": "passed", "score": 100, "notes": "n/a", "applicable": False}, format="json")
        self.assertEqual(response.status_code, 200)

        application.status = "awaiting_information"
        application.save(update_fields=["status"])
        self.company.services = ["mineral haulage"]
        self.company.save(update_fields=["services"])
        services.sync_mineral_section(self.company)
        section = application.sections.get(key="mineral")
        self.assertTrue(section.applicable)
        self.assertEqual((section.status, section.score), ("pending", 0))

    def test_full_approval_refuses_a_passed_domain_with_no_data(self):
        application = self.complete_application(self.make_application(status="under_review", reviewer=self.reviewer))
        DomainReview.objects.filter(application=application, key="mineral").update(data={})
        self.client.force_authenticate(self.reviewer)
        response = self.client.post(reverse("logistics-application-decide", args=[application.id]),
                                    {"status": "approved", "rationale": "ok"}, format="json")
        self.assertEqual(response.status_code, 409)
        # require_complete reports the missing section before the passed-without-data guard.
        self.assertIn(response.data["error"]["code"], {"application_incomplete", "domain_data_missing"})

    def test_passed_domain_with_no_data_is_caught_even_when_complete(self):
        application = self.complete_application(self.make_application(status="under_review", reviewer=self.reviewer))
        section = application.sections.get(key="mineral")
        section.data = {}
        section.save(update_fields=["data"])
        with self.assertRaises(Exception) as caught:
            services.require_approval(application)
        self.assertIn(getattr(caught.exception, "code", ""), {"application_incomplete", "domain_data_missing"})


class MineralDeclarationGapsCommandTests(LogisticsTestCase):
    def run_command(self, *args):
        from io import StringIO

        from django.core.management import call_command
        out = StringIO()
        call_command('mineral_declaration_gaps', *args, stdout=out)
        return out.getvalue()

    def test_lists_without_changing_anything_by_default(self):
        application = self.make_application(status='under_review', reviewer=self.reviewer)
        output = self.run_command('--raise-requests')
        self.assertIn(str(application.pk), output)
        self.assertIn('Dry run', output)
        application.refresh_from_db()
        self.assertEqual(application.status, 'under_review')
        self.assertFalse(application.requests.exists())

    def test_answered_applications_are_not_listed(self):
        application = self.make_application(status='under_review', reviewer=self.reviewer)
        application.sections.filter(key='mineral').update(data={'transports_minerals': False})
        self.assertIn('Every submitted application', self.run_command())

    def test_commit_raises_one_request_per_application(self):
        application = self.make_application(status='under_review', reviewer=self.reviewer)
        self.run_command('--raise-requests', '--commit', '--reviewer', self.reviewer.email)
        self.run_command('--raise-requests', '--commit', '--reviewer', self.reviewer.email)
        application.refresh_from_db()
        self.assertEqual(application.status, 'awaiting_information')
        self.assertEqual(application.requests.count(), 1)
