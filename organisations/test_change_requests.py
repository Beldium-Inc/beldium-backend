"""CTO issue 03: an organisation corrects its record without overwriting what Beldium verified."""
from rest_framework.test import APITestCase

from accounts.models import AccountAuditEvent, User
from organisations.models import Organisation, OrganisationChangeRequest, OrganisationMembership


class ChangeRequestTests(APITestCase):
    def setUp(self):
        self.org = Organisation.objects.create(
            name="Lab One", organisation_type="laboratory", registration_number="RC-1",
            address="1 Old Road", verification_status="verified",
        )
        self.other = Organisation.objects.create(name="Lab Two", organisation_type="laboratory")
        self.admin = User.objects.create_user("admin@lab.test", "Password-2026!")
        self.member = User.objects.create_user("member@lab.test", "Password-2026!")
        self.outsider = User.objects.create_user("out@lab.test", "Password-2026!")
        self.staff = User.objects.create_user("staff@beldium.test", "Password-2026!", is_staff=True)
        OrganisationMembership.objects.create(organisation=self.org, user=self.admin, role="admin")
        OrganisationMembership.objects.create(organisation=self.org, user=self.member, role="member")
        OrganisationMembership.objects.create(organisation=self.other, user=self.outsider, role="admin")
        self.url = f"/api/v1/organisations/{self.org.id}/change-requests/"

    def ask(self, user, changes=None, reason="Moved office"):
        changes = {"address": "2 New Road"} if changes is None else changes
        self.client.force_authenticate(user)
        return self.client.post(self.url, {"changes": changes, "reason": reason}, format="json")

    def test_admin_request_leaves_the_verified_record_alone_and_is_audited(self):
        response = self.ask(self.admin)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["status"], "pending")
        self.assertEqual(response.json()["previous_values"], {"address": "1 Old Road"})
        self.org.refresh_from_db()
        self.assertEqual(self.org.address, "1 Old Road")
        self.assertTrue(AccountAuditEvent.objects.filter(event_type="organisation.change_requested").exists())

    def test_members_and_other_organisations_are_refused(self):
        self.assertEqual(self.ask(self.member).status_code, 403)
        self.assertEqual(self.ask(self.outsider).status_code, 404)
        self.client.force_authenticate(self.outsider)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(OrganisationChangeRequest.objects.count(), 0)

    def test_unknown_fields_empty_and_unchanged_requests_are_refused(self):
        self.assertEqual(self.ask(self.admin, {"verification_status": "draft"}).status_code, 400)
        self.assertEqual(self.ask(self.admin, {}).status_code, 400)
        self.assertEqual(self.ask(self.admin, {"address": "1 Old Road"}).status_code, 409)

    def test_direct_edit_of_verified_identity_fields_needs_a_request(self):
        self.client.force_authenticate(self.admin)
        detail = f"/api/v1/organisations/{self.org.id}/"
        blocked = self.client.patch(detail, {"address": "9 Elsewhere"}, format="json")
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()["error"]["code"], "change_request_required")
        self.assertEqual(self.client.patch(detail, {"phone_number": "+2348000000"}, format="json").status_code, 200)

    def test_staff_approval_applies_values_and_keeps_history_once(self):
        change_id = self.ask(self.admin).json()["id"]
        decide = f"{self.url}{change_id}/decide/"
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post(decide, {"decision": "approved"}, format="json").status_code, 403)
        self.client.force_authenticate(self.staff)
        done = self.client.post(decide, {"decision": "approved", "note": "Checked"}, format="json")
        self.assertEqual(done.status_code, 200, done.content)
        self.org.refresh_from_db()
        self.assertEqual(self.org.address, "2 New Road")
        change = OrganisationChangeRequest.objects.get()
        self.assertEqual(change.previous_values, {"address": "1 Old Road"})
        self.assertEqual(change.decided_by, self.staff)
        self.assertEqual(self.client.post(decide, {"decision": "rejected"}, format="json").status_code, 409)

    def test_rejection_changes_nothing(self):
        change_id = self.ask(self.admin).json()["id"]
        self.client.force_authenticate(self.staff)
        self.client.post(f"{self.url}{change_id}/decide/", {"decision": "rejected", "note": "No proof"}, format="json")
        self.org.refresh_from_db()
        self.assertEqual(self.org.address, "1 Old Road")
        self.assertEqual(OrganisationChangeRequest.objects.get().status, "rejected")
