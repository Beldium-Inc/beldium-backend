import uuid

from django.db import models


class TimeStampedModel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class SmsStatus(models.TextChoices):
    SKIPPED = "skipped", "Skipped (sending is switched off)"
    SENT = "sent", "Sent to the provider"
    FAILED = "failed", "Failed"


class SmsDelivery(models.Model):
    """One row per SMS the platform tried to send. The message body is not
    kept, because it often holds a one time code; only its purpose is."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    to_last_digits = models.CharField(max_length=4)
    purpose = models.CharField(max_length=60, db_index=True)
    provider = models.CharField(max_length=30, default="termii")
    status = models.CharField(max_length=10, choices=SmsStatus.choices)
    provider_message_id = models.CharField(max_length=120, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]


class LifecycleEvent(models.TextChoices):
    SUBMITTED = "submitted", "Application submitted"
    PICKED_UP = "picked_up", "Picked up for review"
    VERIFIED = "verified", "Fully verified"


class LifecycleEmailStatus(models.TextChoices):
    PENDING = "pending", "Waiting to send"
    SENT = "sent", "Sent"
    FAILED = "failed", "Failed"


class LifecycleEmail(models.Model):
    """The delivery log for the three application milestone emails (LC-02).

    One row per application, milestone and submission round, enforced by the
    database, so a refresh, a repeated review action or a retry can never send
    a milestone twice. A failed row is retried in place until it is sent.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    sector = models.CharField(max_length=20, db_index=True)
    brand = models.CharField(max_length=120, default="Beldium")
    # Which application table, e.g. "logistics.application", and the row id.
    application_type = models.CharField(max_length=60)
    application_id = models.CharField(max_length=64, db_index=True)
    reference = models.CharField(max_length=64, blank=True)
    organisation = models.ForeignKey(
        "organisations.Organisation", on_delete=models.SET_NULL, null=True, blank=True, related_name="lifecycle_emails"
    )
    event = models.CharField(max_length=20, choices=LifecycleEvent.choices)
    # Separates a resubmission from the first submission; blank for a
    # milestone that can only happen once (full verification).
    cycle = models.CharField(max_length=64, blank=True)
    recipient = models.EmailField(blank=True)
    subject = models.CharField(max_length=255)
    body = models.TextField()
    link = models.URLField(max_length=500, blank=True)
    status = models.CharField(max_length=10, choices=LifecycleEmailStatus.choices, default=LifecycleEmailStatus.PENDING, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.TextField(blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["application_type", "application_id", "event", "cycle"], name="unique_lifecycle_email",
            ),
        ]

    def __str__(self):
        return f"{self.reference or self.application_id}: {self.event} ({self.status})"
