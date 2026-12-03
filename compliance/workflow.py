"""Application state rules shared by submission and staff review."""
from django.utils import timezone

from compliance.models import ApplicationStatus as S
from common.exceptions import ConflictError


REVIEW_STATES = {S.UNDER_REVIEW, S.ACTION_REQUIRED, S.CONDITIONALLY_APPROVED}
TRANSITIONS = {
    S.DRAFT: {S.UNDER_REVIEW},
    S.UNDER_REVIEW: {S.ACTION_REQUIRED, S.CONDITIONALLY_APPROVED, S.VERIFIED, S.REJECTED},
    # A requested or rejected document is replaced through the documents
    # endpoint, which leaves the application here. Once the desk has verified
    # the replacement it can approve directly, rather than wait on a resubmit
    # the applicant has no reason to know is needed; decide() still demands
    # full progress and every document verified.
    S.ACTION_REQUIRED: {S.UNDER_REVIEW, S.CONDITIONALLY_APPROVED, S.VERIFIED, S.REJECTED},
    S.CONDITIONALLY_APPROVED: {S.ACTION_REQUIRED, S.VERIFIED, S.REJECTED},
    S.REJECTED: {S.UNDER_REVIEW},
    S.VERIFIED: set(),
}


def lifecycle_email(application, event):
    """Log and send one milestone email to a compliance partner applicant (LC-02)."""
    from common import lifecycle

    representative = application.representative or {}
    contact = representative.get("official_email") or (representative.get("data") or {}).get("official_email") or ""
    sector = application.sector or "compliance"
    label = f"{lifecycle.SECTOR_LABELS.get(sector, sector)} compliance partner" if application.sector else "compliance partner"
    return lifecycle.record(
        event, sector=sector, application=application, reference=application.reference,
        organisation=application.organisation,
        recipient=lifecycle.applicant_email(contact=contact, user=application.created_by,
                                            organisation=application.organisation),
        link=lifecycle.portal_link(application.created_by, "/onboarding/dashboard"),
        cycle=lifecycle.cycle_of(application.submitted_at),
        when=application.reviewed_at if event == lifecycle.VERIFIED else None,
        label=label,
    )


def picked_up(application):
    """The first staff review action on a submitted application is the pick-up."""
    if application.submitted_at:
        lifecycle_email(application, "picked_up")


def require_review(application):
    if application.status not in REVIEW_STATES:
        raise ConflictError("The application is not open for review.", code="application_not_under_review")


def transition(application, target, *, reviewer=None):
    if target not in TRANSITIONS[application.status]:
        raise ConflictError(f"Cannot move from {application.status} to {target}.", code="invalid_application_transition")
    application.status = target
    application.save()
    organisation = application.organisation
    organisation.verification_status = {
        S.VERIFIED: "verified", S.REJECTED: "rejected",
    }.get(target, "under_review")
    organisation.verified_at = timezone.now() if target == S.VERIFIED else None
    organisation.verified_by = reviewer
    organisation.rejection_reason = application.review_notes if target == S.REJECTED else ""
    organisation.submitted_at = application.submitted_at
    organisation.save(update_fields=["verification_status", "verified_at", "verified_by", "rejection_reason", "submitted_at", "updated_at"])
    if target == S.UNDER_REVIEW and application.submitted_at:
        lifecycle_email(application, "submitted")
    if target in {S.ACTION_REQUIRED, S.CONDITIONALLY_APPROVED, S.VERIFIED, S.REJECTED}:
        picked_up(application)
    if target == S.VERIFIED:
        # Every route to full verification passes here, including a decision
        # carried back from the quality desk. Conditional approval does not.
        lifecycle_email(application, "verified")
