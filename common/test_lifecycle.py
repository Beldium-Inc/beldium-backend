"""LC-02: the shared application milestone emails and their delivery log."""
from unittest import mock

from django.core import mail
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from common import lifecycle
from common.models import LifecycleEmail, LifecycleEmailStatus
from organisations.models import Organisation


def inline(test_class):
    """Send milestone emails in the test thread instead of the background."""
    return override_settings(
        LIFECYCLE_EMAILS_INLINE=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        FRONTEND_URL="https://compliance.example.test",
        LOGISTICS_PORTAL_URL="https://logistics.example.test", MINER_PORTAL_URL="https://miner.example.test",
    )(test_class)


class LifecycleAssertions:
    def milestones(self, application):
        return list(lifecycle.log_for(application).order_by("created_at").values_list("event", flat=True))

    def sent_to(self, address):
        return [message for message in mail.outbox if address in message.to]


@inline
class LifecycleServiceTests(TestCase):
    def setUp(self):
        # Any saved model works as the "application"; the service only needs a pk and its table.
        self.application = Organisation.objects.create(name="Sample Haulage", organisation_type="logistics_company")

    def record(self, event=lifecycle.SUBMITTED, cycle="round-1", recipient="ops@sample.test"):
        with self.captureOnCommitCallbacks(execute=True):
            return lifecycle.record(
                event, sector="logistics", application=self.application, reference="BLD-LOG-1",
                recipient=recipient, link="https://logistics.example.test/portal", cycle=cycle,
            )

    def test_sends_once_and_logs_the_delivery(self):
        row = self.record()
        row.refresh_from_db()
        self.assertEqual(row.status, LifecycleEmailStatus.SENT)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["ops@sample.test"])
        self.assertIn("BLD-LOG-1", message.subject)
        self.assertIn("https://logistics.example.test/portal", message.body)
        self.assertIn("Sector: Logistics", message.body)
        self.assertEqual(message.attachments, [])
        html = message.alternatives[0][0]
        self.assertIn('<a href="https://logistics.example.test/portal">View your application</a>', html)

    def test_operator_brand_is_saved_for_retry(self):
        row = self.record()
        row.refresh_from_db()
        self.assertEqual(row.brand, "Beldium Logistics Compliance")
        with self.captureOnCommitCallbacks(execute=True):
            branded = lifecycle.record(
                lifecycle.PICKED_UP, sector="logistics", application=self.application,
                organisation=self.application, reference="BLD-LOG-1", recipient="ops@sample.test",
                link="https://logistics.example.test/portal", cycle="round-1",
            )
        branded.refresh_from_db()
        self.assertEqual(branded.brand, "Beldium Logistics")
        self.assertIn("Beldium Logistics", mail.outbox[-1].subject)
        self.assertIn("Beldium Logistics", mail.outbox[-1].from_email)

    def test_repeating_the_same_milestone_sends_nothing(self):
        self.record()
        self.assertIsNone(self.record())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(LifecycleEmail.objects.count(), 1)

    def test_a_resubmission_is_a_new_round(self):
        self.record(cycle="round-1")
        self.record(cycle="round-2")
        self.assertEqual(len(mail.outbox), 2)

    def test_verification_is_sent_once_whatever_the_round(self):
        self.record(lifecycle.VERIFIED, cycle="round-1")
        self.assertIsNone(self.record(lifecycle.VERIFIED, cycle="round-2"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("fully verified", mail.outbox[0].subject)
        self.assertIn("not a government licence", mail.outbox[0].body)

    def test_nothing_is_sent_when_the_action_rolls_back(self):
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    lifecycle.record(lifecycle.SUBMITTED, sector="logistics", application=self.application,
                                     reference="BLD-LOG-1", recipient="ops@sample.test", link="https://x.test")
                    raise RuntimeError("the action failed")
            except RuntimeError:
                pass
        self.assertEqual(mail.outbox, [])
        self.assertFalse(LifecycleEmail.objects.exists())

    def test_failure_is_logged_and_a_retry_sends_without_duplicating(self):
        with mock.patch("common.lifecycle.EmailMultiAlternatives.send", side_effect=OSError("SMTP down")):
            row = self.record()
        row.refresh_from_db()
        self.assertEqual(row.status, LifecycleEmailStatus.FAILED)
        self.assertIn("SMTP down", row.last_error)
        self.assertEqual(mail.outbox, [])

        self.assertEqual(lifecycle.retry_failed(), 1)
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts, row.last_error), (LifecycleEmailStatus.SENT, 2, ""))
        self.assertEqual(lifecycle.retry_failed(), 0)
        lifecycle.deliver(row.pk)
        self.assertEqual(len(mail.outbox), 1)

    def test_missing_recipient_is_recorded_as_a_failure(self):
        row = self.record(recipient="")
        row.refresh_from_db()
        self.assertEqual(row.status, LifecycleEmailStatus.FAILED)
        self.assertEqual(row.last_error, lifecycle.NO_RECIPIENT)
        self.assertEqual(lifecycle.retry_failed(), 0)

    def test_retry_gives_up_after_the_attempt_limit(self):
        with mock.patch("common.lifecycle.EmailMultiAlternatives.send", side_effect=OSError("down")):
            row = self.record()
            for _ in range(lifecycle.MAX_ATTEMPTS + 2):
                lifecycle.retry_failed()
        row.refresh_from_db()
        self.assertEqual(row.attempts, lifecycle.MAX_ATTEMPTS)

    def test_applicant_email_prefers_the_contact_then_a_verified_user(self):
        user = mock.Mock(email="Person@Sample.test", email_verified_at=timezone.now())
        unverified = mock.Mock(email="person@sample.test", email_verified_at=None)
        self.assertEqual(lifecycle.applicant_email(contact=" Contact@Sample.test ", user=user), "contact@sample.test")
        self.assertEqual(lifecycle.applicant_email(user=user), "person@sample.test")
        self.assertEqual(lifecycle.applicant_email(user=unverified), "")
