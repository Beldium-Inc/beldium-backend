"""CTO issue 04: account emails name the sector they belong to."""
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from accounts.tasks import (
    send_email_verification, send_organisation_invitation_email, send_welcome_email,
    send_join_request_received_email, send_join_request_submitted_email, send_join_request_decided_email,
)
from compliance.models import ComplianceApplication
from organisations.models import Organisation, OrganisationInvitation, OrganisationMembership


def quality_partner(name="Amina Bello Compliance"):
    org = Organisation.objects.create(name=name, organisation_type="compliance_partner")
    ComplianceApplication.objects.create(organisation=org, sector="quality")
    return org


def run_now(name, *args):
    """Run the email task in the test thread instead of a background one."""
    from accounts import tasks

    getattr(tasks, name).run(*args)


@override_settings(DEFAULT_FROM_EMAIL="noreply@contact.beldium.com", QUALITY_PORTAL_URL="https://qualitycontrol.example",
                   FRONTEND_URL="https://compliance.example")
class InvitationEmailTests(APITestCase):
    def invite(self, org, email="new@example.com"):
        admin = User.objects.create_user(f"admin-{org.pk}@example.com", "Password-2026!", first_name="Amina")
        OrganisationMembership.objects.create(organisation=org, user=admin, role="owner")
        self.client.force_authenticate(admin)
        mail.outbox.clear()
        with mock.patch("organisations.views.enqueue_account_email", side_effect=run_now):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"/api/v1/organisations/{org.id}/invitations/",
                    {"email": email, "role": "compliance_manager",
                     "expires_at": (timezone.now() + timedelta(days=7)).isoformat()},
                    format="json",
                )
        self.assertEqual(response.status_code, 201, response.content)
        return OrganisationInvitation.objects.get(email=email)

    def test_quality_invitation_says_quality_and_control_throughout(self):
        self.invite(quality_partner())
        message = mail.outbox[-1]
        self.assertIn("Quality & Control", message.subject)
        self.assertNotIn("Mining", message.subject + message.body)
        self.assertIn("BELDIUM QUALITY &amp; CONTROL", message.alternatives[0][0])
        self.assertIn("Beldium Quality & Control", message.from_email)
        self.assertIn("noreply@contact.beldium.com", message.from_email)
        self.assertIn("https://qualitycontrol.example/onboarding?invitation=", message.alternatives[0][0])

    def test_mining_invitation_still_says_mining(self):
        org = Organisation.objects.create(name="Gold Co", organisation_type="mining_company")
        self.invite(org)
        message = mail.outbox[-1]
        self.assertIn("Beldium Mining", message.subject)
        self.assertIn("https://compliance.example/onboarding?invitation=", message.alternatives[0][0])

    @override_settings(EXPORT_PORTAL_URL="https://export.example", PROCESSING_PORTAL_URL="https://processing.example",
                       WAREHOUSING_PORTAL_URL="https://warehousing.example")
    def test_operator_invitations_open_their_own_sector_sites(self):
        for organisation_type, sector, host in [
            ("exporter", "export", "https://export.example"),
            ("processing_company", "processing", "https://processing.example"),
            ("warehouse_operator", "warehousing", "https://warehousing.example"),
        ]:
            org = Organisation.objects.create(name=f"{sector.title()} Ltd", organisation_type=organisation_type)
            self.invite(org, email=f"{sector}@example.com")
            message = mail.outbox[-1]
            self.assertIn(f"{host}/onboarding?invitation=", message.alternatives[0][0])
            self.assertNotIn("Compliance", message.subject)


class InvitationAcceptanceRulesTests(APITestCase):
    """The server, not the email, decides who gets in."""

    def setUp(self):
        self.org = quality_partner()
        self.inviter = User.objects.create_user("owner@example.com", "Password-2026!")
        self.invitee = User.objects.create_user("new@example.com", "Password-2026!")
        self.other = User.objects.create_user("other@example.com", "Password-2026!")

    def make(self, **extra):
        defaults = dict(organisation=self.org, email="new@example.com", role="compliance_manager",
                        invited_by=self.inviter, expires_at=timezone.now() + timedelta(days=7))
        defaults.update(extra)
        return OrganisationInvitation.objects.create(**defaults)

    def accept(self, user, invitation, sector="quality"):
        self.client.force_authenticate(user)
        return self.client.post("/api/v1/invitations/accept/",
                                {"token": invitation.token, "sector": sector}, format="json")

    def test_intended_recipient_joins_once_with_the_invited_role(self):
        invitation = self.make()
        self.assertEqual(self.accept(self.invitee, invitation).status_code, 200)
        membership = OrganisationMembership.objects.get(user=self.invitee, organisation=self.org)
        self.assertEqual(membership.role, "compliance_manager")
        self.assertEqual(self.accept(self.invitee, invitation).status_code, 409)

    def test_expired_revoked_and_mismatched_invitations_grant_nothing(self):
        expired = self.make(expires_at=timezone.now() - timedelta(minutes=1))
        revoked = self.make(revoked_at=timezone.now())
        valid = self.make()
        self.assertEqual(self.accept(self.invitee, expired).status_code, 409)
        self.assertEqual(self.accept(self.invitee, revoked).status_code, 409)
        self.assertEqual(self.accept(self.other, valid).status_code, 403)
        self.assertEqual(self.accept(self.invitee, valid, sector="mining").status_code, 409)
        self.assertFalse(OrganisationMembership.objects.filter(organisation=self.org, user__in=[self.invitee, self.other]).exists())


class OtherAccountEmailTests(TestCase):
    @override_settings(LOGISTICS_PORTAL_URL="https://logistics.example.test")
    def test_logistics_join_emails_use_operator_brand_and_links(self):
        org = Organisation.objects.create(name="Haulage Ltd", organisation_type="logistics_company")
        send_join_request_received_email("owner@example.com", org.name, "Bola", "bola@example.com", "Member", org.pk)
        send_join_request_submitted_email("bola@example.com", "Bola", org.name, "Member", org.pk)
        send_join_request_decided_email("bola@example.com", "Bola", org.name, True, "Member", "", org.pk)
        self.assertEqual(len(mail.outbox), 3)
        for message in mail.outbox:
            self.assertIn("BELDIUM LOGISTICS", message.alternatives[0][0])
            self.assertNotIn("BELDIUM COMPLIANCE", message.alternatives[0][0])
            self.assertIn("Beldium Logistics", message.from_email)
        self.assertIn("https://logistics.example.test/portal/team", mail.outbox[0].alternatives[0][0])
        self.assertIn("https://logistics.example.test/portal", mail.outbox[1].alternatives[0][0])
        self.assertIn("Sign in to Beldium Logistics", mail.outbox[2].body)
        self.assertIn("https://logistics.example.test/auth", mail.outbox[2].alternatives[0][0])

    @override_settings(LOGISTICS_PORTAL_URL="https://logistics.example.test")
    def test_logistics_welcome_uses_registration_path(self):
        user = User.objects.create_user("welcome@example.com", "Password-2026!", portal="logistics", registration_path="independent")
        send_welcome_email.run(str(user.pk))
        self.assertIn("https://logistics.example.test/independent/onboarding", mail.outbox[-1].alternatives[0][0])
    def test_welcome_and_verification_follow_the_account_sector(self):
        org = quality_partner()
        user = User.objects.create_user("q@example.com", "Password-2026!", first_name="Q")
        OrganisationMembership.objects.create(organisation=org, user=user, role="owner")
        mail.outbox.clear()
        send_welcome_email.run(str(user.id))
        self.assertEqual(mail.outbox[-1].subject, "Welcome to Beldium Quality & Control")
        send_email_verification.run(str(user.id), "123456")
        self.assertNotIn("Mining", mail.outbox[-1].alternatives[0][0])
        self.assertIn("QUALITY &amp; CONTROL", mail.outbox[-1].alternatives[0][0])

    def test_unknown_sector_is_neutral_never_mining(self):
        user = User.objects.create_user("n@example.com", "Password-2026!")
        mail.outbox.clear()
        send_email_verification.run(str(user.id), "123456")
        html = mail.outbox[-1].alternatives[0][0]
        self.assertNotIn("MINING", html)
        self.assertIn("BELDIUM", html)

    def test_miner_portal_account_without_org_is_mining(self):
        user = User.objects.create_user("m@example.com", "Password-2026!", portal="miner")
        mail.outbox.clear()
        send_welcome_email.run(str(user.id))
        self.assertEqual(mail.outbox[-1].subject, "Welcome to Beldium Mining")
