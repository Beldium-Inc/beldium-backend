from datetime import date
import hashlib
import hmac
import json
import logging
import uuid
from urllib.request import Request, urlopen

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from manufacturing.models import (
    ASSESSMENT_AREAS, COMPLIANCE_ROLES, ComplianceAuditEvent,
    ManufacturingIntegrationEvent, ManufacturingNotification,
    ProfessionalApplication, RegisterRecord,
)
from manufacturing.permissions import (
    APPROVER, CAPACITY, HEAD, INTAKE, MONITORING, NO_WRITE, ROLE_AREAS,
    current_role, professional_record,
)

REVIEW_GATES = {
    "Identity", "Appointment", "Qualifications and licences", "Industrial and inspection experience",
    "Technical, process and material competency", "Jurisdiction", "Independence and confidentiality",
    "Delegated authority",
}
logger = logging.getLogger(__name__)
STAGE_FIELDS = [
    {"legalName", "nationality", "residence", "contact", "identityEvidence"},
    {"institution", "appointmentType", "designation", "appointmentDate", "appointmentEvidence", "appointmentScope"},
    {"role", "classification", "category", "discipline"},
    {"qualification", "academicDiscipline", "awardingInstitution", "qualificationDate", "qualificationEvidence"},
    {"registration", "registrationBody", "registrationJurisdiction", "registrationExpiry", "cpd", "registrationEvidence"},
    {"years", "employment", "manufacturingClass", "industrialExperience", "projectRef"},
    {"assessmentYears", "inspectionCategory", "inspectionExperience", "reportRef"},
    {"engineeringDiscipline", "technicalScope", "equipmentCompetency", "technicalLimitations", "technicalEvidence"},
    {"process", "material", "product", "processLimits", "processEvidence"},
    {"methodology", "verificationMethod", "standards", "methodEvidence"},
    {"jurisdiction", "regulatoryFamiliarity", "crossBorder", "jurisdictionEvidence"},
    {"cv", "qualificationDoc", "specialistDoc", "appointmentDoc"},
    {"conflict", "relationships", "independence"},
    {"confidentiality", "conduct", "conductNotes"},
    {"authority", "authorityScope", "supervision"},
]
ALLOWED_OUTCOMES = {
    "applications": {"Intake review", "Accepted", "Assessment assigned", "Assessment in progress", "Additional information required", "Awaiting independent approval", "Withdrawn"},
    "assessments": {"Under review", "Verified", "Additional information required", "Restricted"},
    "evidence": {"Under review", "Authenticated", "Independently corroborated", "Additional information required", "Rejected", "Expired", "Superseded"},
    "facilities": {"Under review", "Verified", "Restricted"}, "equipment": {"Under review", "Verified", "Restricted"},
    "lines": {"Under review", "Verified", "Restricted"}, "capabilities": {"Under review", "Verified", "Restricted"},
    "personnel": {"Under review", "Verified", "Restricted"}, "monitoring": {"Under review", "Restricted", "Scheduled", "Reassessment required", "Expiring"},
    "corrective": {"Open", "Remediation submitted", "Under review", "Closed"},
    "appeals": {"Under review", "Deferred", "Referred for reassessment"},
}


@transaction.atomic
def audit_action(actor, action, reference, previous="", new="", reason="", details=None):
    role = current_role(actor) if actor else ""
    entry = ComplianceAuditEvent.objects.create(
        actor=actor, role=role, action=action, record_reference=str(reference),
        previous_status=str(previous or ""), new_status=str(new or ""), reason=reason or "",
        details=details or {},
    )
    return entry


def publish_hub_event(event_type, application, actor, payload, *, correlation_reference="", record_version=None):
    """Persist a signed event for the Manufacturing Hub integration outbox."""
    from manufacturing.models import ManufacturingIntegrationEvent

    if not application.organisation_id:
        return None
    if event_type not in {"eligibility", "facility"}:
        raise ValueError("Only eligibility and facility decisions can be sent to the Manufacturing Hub.")
    event_id = uuid.uuid4()
    record_version = record_version or application.version
    record_reference = application.reference if event_type == "eligibility" else str(payload.get("facility", application.reference))
    idempotency_key = f"{event_type}:{record_reference}:{record_version}:{event_id}"
    envelope = {
        "eventId": str(event_id),
        "schemaVersion": 1,
        "source": "manufacturing-compliance",
        "institution": str(application.organisation_id),
        "actor": str(actor.pk) if actor else "manufacturing-compliance",
        "time": timezone.now().isoformat(),
        "idempotencyKey": idempotency_key,
        "record": application.reference,
        "recordVersion": record_version,
        "payload": payload,
    }
    encoded = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()
    secret = getattr(settings, "MANUFACTURING_INTEGRATION_SECRET", settings.SECRET_KEY).encode()
    signature = "sha256=" + hmac.new(secret, encoded, hashlib.sha256).hexdigest()
    event = ManufacturingIntegrationEvent.objects.create(
        event_id=event_id, event_type=event_type, source="manufacturing-compliance",
        record_reference=str(record_reference), record_version=record_version,
        correlation_reference=correlation_reference,
        payload=envelope, signature=signature,
    )
    transaction.on_commit(lambda event_id=event.event_id: deliver_manufacturing_event(event_id))
    return event


def deliver_manufacturing_event(event_id, *, allow_exhausted=False):
    """Send one signed compliance outbox event to the Manufacturing Hub."""
    from manufacturing.models import ManufacturingIntegrationEvent

    event = ManufacturingIntegrationEvent.objects.filter(event_id=event_id).first()
    if event is None:
        return False
    if event.event_type not in {"eligibility", "facility"} or not event.signature:
        event.delivery_status = "ignored"
        event.save(update_fields=["delivery_status", "updated_at"])
        return False
    if event.delivery_attempts >= 5 and not allow_exhausted:
        return False
    older_undelivered = ManufacturingIntegrationEvent.objects.filter(
        event_type=event.event_type, record_reference=event.record_reference,
        signature__gt="", record_version__lt=event.record_version,
        delivery_status__in=["pending", "failed"],
        delivery_attempts__lt=5,
    ).exists()
    if older_undelivered:
        # Preserve application decision order. A later information request must
        # not erase an earlier decision that is still waiting for delivery.
        return False
    event.delivery_attempts += 1
    event.last_delivery_attempt_at = timezone.now()
    event.save(update_fields=["delivery_attempts", "last_delivery_attempt_at", "updated_at"])
    base_url = getattr(settings, "MANUFACTURING_HUB_INTEGRATION_URL", "").rstrip("/")
    if not base_url:
        event.delivery_status = "failed"
        event.save(update_fields=["delivery_status", "updated_at"])
        logger.error("Manufacturing Hub integration URL is not configured for event %s", event.event_id)
        if event.delivery_attempts >= 5:
            notify_delivery_exhausted(event)
        return False
    request = Request(
        f"{base_url}/{event.event_type}/",
        data=json.dumps(event.payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode(),
        headers={"Content-Type": "application/json", "X-Beldium-Signature": event.signature},
        method="POST",
    )
    try:
        with urlopen(request, timeout=5) as response:
            if not 200 <= response.status < 300:
                raise RuntimeError(f"Manufacturing Hub returned HTTP {response.status}.")
            answer = json.loads(response.read())
            if not isinstance(answer, dict) or answer.get("accepted") is not True:
                raise RuntimeError("The Manufacturing Hub did not confirm the event.")
    except Exception:
        event.delivery_status = "failed"
        event.save(update_fields=["delivery_status", "updated_at"])
        logger.exception("Manufacturing Hub delivery failed for event %s", event.event_id)
        if event.delivery_attempts >= 5:
            notify_delivery_exhausted(event)
        return False
    if answer.get("superseded") is True:
        # The hub holds something newer and changed nothing, so do not call it delivered.
        event.delivery_status = "superseded"
        event.save(update_fields=["delivery_status", "updated_at"])
        logger.warning("Manufacturing Hub ignored event %s because it holds a newer one", event.event_id)
        return False
    event.delivery_status = "delivered"
    event.save(update_fields=["delivery_status", "updated_at"])
    return True


def notify_delivery_exhausted(event):
    """Notify active staff when a signed Hub event exhausts its retries."""
    from django.contrib.auth import get_user_model
    from manufacturing.models import ManufacturingNotification

    users = get_user_model().objects.filter(is_active=True, is_staff=True)
    detail = f"Signed Manufacturing Hub event {event.event_id} ({event.event_type}, {event.record_reference}) failed after {event.delivery_attempts} attempts. Check the integration logs and retry it after correcting the cause."
    notifications = [ManufacturingNotification(user=user, title="Manufacturing Hub delivery failed", detail=detail) for user in users]
    if notifications:
        ManufacturingNotification.objects.bulk_create(notifications)
    logger.critical("Manufacturing Hub event %s exhausted its delivery retries", event.event_id)


def require_active_role(user, allowed):
    role_record = professional_record(user)
    role = role_record.role if role_record else ""
    if role not in set(allowed):
        raise PermissionDenied("Active manufacturing professional authority is required.")
    if role_record.status == "Conditionally approved" and any("outcome" in str(x).lower() for x in allowed):
        raise PermissionDenied("Supervised professionals may read their scope but cannot record outcomes.")
    return role, role_record


def validate_stage(application, index, fields):
    if not isinstance(index, int) or index < 0 or index >= len(STAGE_FIELDS):
        raise ValidationError({"stage": "Choose a professional application stage from 1 to 15."})
    required = STAGE_FIELDS[index]
    missing = [key for key in sorted(required) if key not in fields or fields[key] in (None, "")]
    if missing:
        raise ValidationError({"fields": {key: "This field is required." for key in missing}})
    for key in ("years", "assessmentYears"):
        if key in fields:
            try:
                number = float(fields[key])
            except (TypeError, ValueError):
                raise ValidationError({"fields": {key: "Enter a number of zero or more."}})
            if number < 0:
                raise ValidationError({"fields": {key: "Enter a number of zero or more."}})
    if index == 2 and (fields["role"] != application.role or fields["classification"] != application.classification):
        raise ValidationError({"fields": "Role and classification come from the invitation or entitlement request."})
    if index == 12 and fields.get("independence") not in (True, "true", "True", "1", 1):
        raise ValidationError({"fields": {"independence": "The independence declaration is required."}})
    if index == 13 and any(fields.get(key) not in (True, "true", "True", "1", 1) for key in ("confidentiality", "conduct")):
        raise ValidationError({"fields": "Both declarations are required."})
    if index == 14 and fields.get("authority") not in {
        "Assessment recommendation only", "Intake and documentation", "Facility inspection", "Equipment assessment",
        "Technical competency assessment", "Capacity assessment", "Quality assessment", "Monitoring and corrective actions",
        "Read-only audit", "Independent eligibility approval",
    }:
        raise ValidationError({"fields": {"authority": "Choose a recognised delegated authority."}})


def application_record_visible(user, application):
    from manufacturing.permissions import application_visible
    if not application_visible(user, application):
        from rest_framework.exceptions import NotFound
        raise NotFound()


def outcome_refusal(role, record, outcome):
    if role == "Senior Manufacturing Compliance Approver":
        return "The Senior Approver has read-only register access; independent outcome recording is handled on the eligibility decision."
    if role in NO_WRITE:
        return "Your role does not have assessment write authority."
    if record.kind == RegisterRecord.Kind.ASSESSMENT and role != HEAD and record.owning_role != role:
        return "This assessment requires the assigned specialist role."
    if record.kind == RegisterRecord.Kind.FACILITY and record.status == "Restricted" and outcome == "Verified":
        return "Restricted scope requires separate independent reassessment and reinstatement."
    if record.kind in (RegisterRecord.Kind.LINE, RegisterRecord.Kind.EQUIPMENT) and record.status == "Restricted" and outcome == "Verified":
        return "Restricted scope requires separate independent reassessment and reinstatement."
    if record.kind == RegisterRecord.Kind.CORRECTIVE and outcome == "Closed" and (record.status != "Under review" or role != MONITORING):
        return "Independent monitoring officer review required before closure."
    allowed = ALLOWED_OUTCOMES.get(record.kind, set())
    if outcome not in allowed:
        return "This outcome is not available for this register."
    return ""


def capacity_faults(values):
    try:
        installed, demonstrated, effective, shared, committed, reserved, output = [float(values[k]) for k in ("installed", "demonstrated", "effective", "shared", "committed", "reserved", "output")]
    except (KeyError, TypeError, ValueError):
        return ["Every capacity figure must be a number of zero or more."]
    if min(installed, demonstrated, effective, shared, committed, reserved, output) < 0:
        return ["Every capacity figure must be a number of zero or more."]
    if effective > installed or effective > demonstrated or effective > shared or committed + reserved > effective:
        return ["Capacity cannot exceed evidence or shared constraints; commitments cannot exceed effective capacity."]
    return []


def readiness_faults(application, values):
    faults = []
    latest = application.eligibility_records.order_by("-version").first()
    if not latest or latest.status in {"Restricted", "Declined", "Deferred"}:
        faults.append("No active manufacturing eligibility record")
    facility = RegisterRecord.objects.filter(application=application, kind="facilities", reference=values.get("facility"), status="Verified").first()
    if not facility or values.get("line") and not RegisterRecord.objects.filter(application=application, kind="lines", reference=values.get("line"), status="Verified").exists():
        faults.append("Facility or line is restricted")
    if not RegisterRecord.objects.filter(application=application, kind="capabilities", status="Verified", data__material=values.get("material")).exists():
        faults.append("Input material is incompatible")
    try:
        quantity = float(values.get("quantity", 0))
    except (TypeError, ValueError):
        quantity = 0
    capacity = getattr(facility, "capacity_assessment", None) if facility else None
    if quantity <= 0 or not capacity or quantity > float(capacity.available_input):
        faults.append("Requested capacity exceeds availability")
    if values.get("authority") != "Verified commercial representative":
        faults.append("Professional lacks commercial authority")
    for key, label in (("quality", "Independent quality evidence outstanding"), ("finance", "Independent finance evidence outstanding"), ("insurance", "Independent insurance evidence outstanding")):
        if values.get(key) is not True:
            faults.append(label)
    return faults
