"""Once the vetting desk has verified a company, its record is fixed.

The regular organisation update already refuses changes to
VERIFIED_LOCKED_FIELDS for anyone but Beldium staff and points them to a
change request. The application forms (compliance sections, the Quality and
Control organisation section, and the participant onboarding company
section) write to the same record, so they apply the same rule through this
helper. Fields outside VERIFIED_LOCKED_FIELDS stay editable.
"""
from common.exceptions import ConflictError
from organisations.models import VERIFIED_LOCKED_FIELDS


def refuse_verified_change(organisation, user, new_values):
    """Raise when ``new_values`` would change a locked field of a verified
    organisation and ``user`` is not staff. ``new_values`` maps Organisation
    field names to the values about to be written; fields left out are not
    being changed."""
    if organisation is None or organisation.verification_status != "verified":
        return
    if user is not None and getattr(user, "is_staff", False):
        return
    touched = [
        field for field in VERIFIED_LOCKED_FIELDS
        if field in new_values
        and str(new_values[field] or "").strip() != str(getattr(organisation, field) or "").strip()
    ]
    if touched:
        raise ConflictError(
            "This organisation is verified. Ask for a change instead; Beldium will review it "
            f"before the verified record changes ({', '.join(touched)}).",
            code="change_request_required",
        )
