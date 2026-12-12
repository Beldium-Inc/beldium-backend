"""The laboratory does not see supplier or buyer names (decision 10)."""
from unittest import mock

from django.urls import reverse
from django.utils import timezone

from quality import rules
from quality.models import QualitySetting
from quality.test_access import QualityAccessBase
from quality.views import HIDDEN_ACTOR


class LaboratoryPrivacyTests(QualityAccessBase):
    def setUp(self):
        super().setUp()
        self.spec.buyer_organisation = self.mine_b  # any organisation stands in for the buyer
        self.spec.save()
        self.as_user(self.miner_a)
        response = self.client.post(self.url("quality-sample-custody", self.sample.pk), {"action": "Collected"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.request_test(laboratory=self.lab_one)
        self.as_user(self.lab1)
        response = self.client.post(self.url("quality-sample-custody", self.sample.pk), {"action": "Received at lab"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)

    def show_names(self):
        rules.change(
            QualitySetting.objects.get(pk="laboratory_sees_party_names"), value=True,
            effective_from=timezone.now(), reason="David agreed", user=self.operator,
        )

    def sample_as(self, user):
        self.as_user(user)
        return self.client.get(self.url("quality-sample-detail", self.sample.pk)).data

    def test_supplier_people_are_hidden_in_custody_and_history(self):
        data = self.sample_as(self.lab1)
        custody = {event["action"]: event for event in data["custody"]}
        self.assertEqual(custody["Collected"]["actor"], HIDDEN_ACTOR)
        self.assertEqual(custody["Received at lab"]["actor"], self.lab1.email)
        self.assertNotIn(self.miner_a.email, str(data))
        self.assertNotIn("Mine A", str(data))

    def test_quality_desk_and_supplier_still_see_names(self):
        for user in (self.operator, self.miner_a):
            data = self.sample_as(user)
            custody = {event["action"]: event for event in data["custody"]}
            self.assertEqual(custody["Collected"]["actor"], self.miner_a.email, user.email)
            self.assertEqual(data["miner_org"], "Mine A", user.email)

    def test_laboratory_does_not_see_whose_buyer_spec_it_is(self):
        self.as_user(self.lab1)
        listing = self.client.get(reverse("quality-buyer-spec-list"))
        self.assertEqual(listing.status_code, 200)
        rows = listing.data["results"] if isinstance(listing.data, dict) else listing.data
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["buyer_org"], "")
            self.assertIsNone(row["buyer_organisation"])
        detail = self.client.get(reverse("quality-buyer-spec-detail", args=[self.spec.pk])).data
        self.assertEqual(detail["buyer_org"], "")
        self.assertEqual(detail["limits"], self.spec.limits)

    def test_laboratory_cannot_find_a_spec_by_buyer_name(self):
        def count(user):
            self.as_user(user)
            data = self.client.get(reverse("quality-buyer-spec-list"), {"search": "Buyer Co"}).data
            return data["count"] if isinstance(data, dict) else len(data)

        self.assertEqual(count(self.operator), 1)
        self.assertEqual(count(self.lab1), 0)

    def test_switch_on_shows_names(self):
        self.show_names()
        data = self.sample_as(self.lab1)
        custody = {event["action"]: event for event in data["custody"]}
        self.assertEqual(custody["Collected"]["actor"], self.miner_a.email)
        self.as_user(self.lab1)
        detail = self.client.get(reverse("quality-buyer-spec-detail", args=[self.spec.pk])).data
        self.assertEqual(detail["buyer_org"], "Buyer Co")
        self.assertEqual(self.client.get(reverse("quality-buyer-spec-list"), {"search": "Buyer Co"}).data["count"], 1)

    def test_names_stay_hidden_if_the_setting_cannot_be_read(self):
        self.show_names()
        with mock.patch("quality.views.rules.get", side_effect=KeyError("laboratory_sees_party_names")):
            data = self.sample_as(self.lab1)
        self.assertEqual(data["miner_org"], "")

    def test_wrong_owner_laboratory_is_refused(self):
        self.as_user(self.lab2)
        response = self.client.get(self.url("quality-sample-detail", self.sample.pk))
        self.assertEqual(response.status_code, 404)

    def test_wrong_role_cannot_turn_the_switch(self):
        for user in (self.lab1, self.miner_a):
            self.as_user(user)
            response = self.client.post(
                reverse("quality-setting-changes", args=["laboratory_sees_party_names"]),
                {"value": True, "effective_from": timezone.now().isoformat(), "reason": "Please"}, format="json",
            )
            self.assertEqual(response.status_code, 403, user.email)
        self.assertIs(rules.get("laboratory_sees_party_names"), False)
