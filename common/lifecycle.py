"""Application milestone emails, shared by every sector (LC-02).

Each sector calls ``record`` from the view that persists the status change:
when an application is submitted, when a compliance officer formally picks it
up, and when the final verification decision is saved. ``record`` writes one
row of the delivery log inside the caller's transaction and the email goes out
only after that transaction commits, so a refused or rolled back action never
emails anyone.

The log row is unique per application, milestone and submission round. A page
refresh, a repeated review action or a retry finds the existing row and sends
nothing; a failed row is retried in place (``retry_failed``) and stops once it
is sent. Emails carry the reference, sector, date and a link, never evidence
or attachments.
"""
import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.html import escape

from accounts.branding import brand_for_organisation, sender_for
from common.models import LifecycleEmail, LifecycleEmailStatus, LifecycleEvent

logger = logging.getLogger(__name__)

SUBMITTED, PICKED_UP, VERIFIED = LifecycleEvent.SUBMITTED, LifecycleEvent.PICKED_UP, LifecycleEvent.VERIFIED

SECTOR_LABELS = {
    "mining": "mining",
    "processing": "processing",
    "export": "export",
    "quality": "quality and control",
    "warehousing": "warehousing",
    "logistics": "logistics",
    "marketplace": "marketplace",
}

MAX_ATTEMPTS = 5
NO_RECIPIENT = "No applicant email or application contact is on file."


def _date(when):
    return timezone.localtime(when).strftime("%d %b %Y") if when else timezone.localdate().strftime("%d %b %Y")


def compose(event, *, label, reference, when=None, brand="Beldium"):
    """Subject, body lines and link label for one milestone."""
    day = _date(when)
    ref = reference or "not yet assigned"
    if event == SUBMITTED:
        return (
            f"{brand}: we received your {label} application ({ref})",
            [
                f"We received your {label} application on {day}.",
                f"Reference: {ref}",
                f"Sector: {label.capitalize()}",
                "It is now waiting for a Beldium compliance officer to pick it up for review. "
                "We will email you again when the review starts.",
            ],
            "View your application",
        )
    if event == PICKED_UP:
        return (
            f"{brand}: your {label} application is under review ({ref})",
            [
                f"A Beldium compliance officer started reviewing your {label} application on {day}.",
                f"Reference: {ref}",
                "If the officer needs anything else, they will ask through the platform and you will be notified there.",
            ],
            "View your application",
        )
    return (
        f"{brand}: your {label} application is fully verified ({ref})",
        [
            f"Your {label} application was fully verified on {day}.",
            "Status: Verified",
            f"Reference: {ref}",
            "Beldium verification is an independent compliance record. "
            "It is not a government licence or permit.",
        ],
        "Open your verified workspace",
    )


def applicant_email(*, contact="", user=None, organisation=None):
    """The designated application contact, else the applicant's verified
    address, else the organisation's own address."""
    if contact and contact.strip():
        return contact.strip().lower()
    if user is not None and getattr(user, "email", "") and getattr(user, "email_verified_at", None):
        return user.email.strip().lower()
    if organisation is not None and getattr(organisation, "email", ""):
        return organisation.email.strip().lower()
    return ""


def portal_link(user, path, *, logistics_path=None, miner_path=None):
    """A link on the portal the applicant actually uses."""
    from accounts.models import User

    portal = getattr(user, "portal", None)
    base, chosen = settings.FRONTEND_URL, path
    if portal == User.Portal.LOGISTICS and settings.LOGISTICS_PORTAL_URL:
        base, chosen = settings.LOGISTICS_PORTAL_URL, logistics_path or path
    elif portal == User.Portal.MINER and settings.MINER_PORTAL_URL:
        base, chosen = settings.MINER_PORTAL_URL, miner_path or path
    return f"{base.rstrip('/')}{chosen}"


def cycle_of(submitted_at):
    """The submission round a milestone belongs to."""
    return submitted_at.isoformat() if submitted_at else ""


def record(event, *, sector, application, reference, recipient, link, organisation=None,
           cycle="", when=None, label=None):
    """Log one milestone and send it after the caller's transaction commits.

    Returns the log row, or None when this milestone was already recorded for
    this submission round (nothing is sent again).
    """
    if event == VERIFIED:
        cycle = ""
    label = label or SECTOR_LABELS.get(sector, sector)
    brand = brand_for_organisation(organisation, sector)
    subject, lines, link_label = compose(event, label=label, reference=reference, when=when, brand=brand)
    application_type = f"{application._meta.app_label}.{application._meta.model_name}"
    try:
        with transaction.atomic():
            row, created = LifecycleEmail.objects.get_or_create(
                application_type=application_type, application_id=str(application.pk), event=event, cycle=cycle,
                defaults={
                    "sector": sector, "brand": brand, "reference": reference or "", "organisation": organisation,
                    "recipient": recipient or "", "subject": subject, "link": link,
                    "body": "\n".join([*lines, f"{link_label}: {link}"]),
                },
            )
    except IntegrityError:
        # Two requests raced; the other one holds the row and sends it.
        return None
    if not created:
        return None
    transaction.on_commit(lambda: dispatch(row.pk))
    return row


def dispatch(row_id):
    """Send off the request thread, unless settings ask for an inline send."""
    if getattr(settings, "LIFECYCLE_EMAILS_INLINE", False):
        deliver(row_id)
        return None

    def run():
        from django.db import close_old_connections

        try:
            deliver(row_id)
        except Exception:
            logger.exception("Lifecycle email delivery crashed", extra={"lifecycle_email_id": str(row_id)})
        finally:
            close_old_connections()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _html(body, link, brand="Beldium"):
    lines = body.split("\n")
    text = [line for line in lines if not line.endswith(link)] if link else lines
    label = next((line.split(": ", 1)[0] for line in lines if link and line.endswith(link)), "Open Beldium")
    return f"<p><strong>{escape(brand)}</strong></p>" + "".join(f"<p>{escape(line)}</p>" for line in text) + (
        f'<p><a href="{escape(link)}">{escape(label)}</a></p>' if link else ""
    )


def deliver(row_id):
    """Send one logged email unless it was already sent. Safe to call twice."""
    with transaction.atomic():
        row = LifecycleEmail.objects.select_for_update().get(pk=row_id)
        if row.status == LifecycleEmailStatus.SENT:
            return row
        now = timezone.now()
        row.attempts += 1
        row.last_attempt_at = now
        if not row.recipient:
            row.status, row.last_error = LifecycleEmailStatus.FAILED, NO_RECIPIENT
        else:
            try:
                message = EmailMultiAlternatives(
                    subject=row.subject, body=row.body, from_email=sender_for(row.brand), to=[row.recipient],
                )
                message.attach_alternative(_html(row.body, row.link, row.brand), "text/html")
                message.send(fail_silently=False)
            except Exception as error:  # the provider's reason is what the log needs
                logger.exception("Lifecycle email failed", extra={"lifecycle_email_id": str(row.pk)})
                row.status, row.last_error = LifecycleEmailStatus.FAILED, f"{type(error).__name__}: {error}"[:2000]
            else:
                row.status, row.sent_at, row.last_error = LifecycleEmailStatus.SENT, now, ""
        row.save(update_fields=["attempts", "last_attempt_at", "status", "sent_at", "last_error", "updated_at"])
        return row


def retry_failed(*, max_attempts=MAX_ATTEMPTS, stale_after=timedelta(minutes=10)):
    """Resend failed rows, and pending rows whose first send never ran.

    A row with no recipient is skipped until one is set, since resending it
    cannot succeed. Returns how many were sent.
    """
    cutoff = timezone.now() - stale_after
    due = LifecycleEmail.objects.filter(attempts__lt=max_attempts).exclude(recipient="").filter(
        status=LifecycleEmailStatus.FAILED,
    ) | LifecycleEmail.objects.filter(status=LifecycleEmailStatus.PENDING, created_at__lt=cutoff)
    sent = 0
    for row_id in due.values_list("pk", flat=True):
        if deliver(row_id).status == LifecycleEmailStatus.SENT:
            sent += 1
    return sent


def log_for(application):
    """Every milestone row for one application, newest first."""
    return LifecycleEmail.objects.filter(
        application_type=f"{application._meta.app_label}.{application._meta.model_name}",
        application_id=str(application.pk),
    )
