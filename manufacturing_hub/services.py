import hashlib
import hmac
import json
import uuid
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from manufacturing_hub.models import (
    HubAppointment, HubAuditEvent, HubContext, HubDecision, HubDiscrepancy,
    HubFacility, HubJourney, HubOutboxEvent, ManufacturingInstitution,
    PARTICIPATION_MODELS, RELEASE_ROLES,
)

INSTITUTION_STAGES = [
    {"representative", "authority", "role"},
    {"classification", "activity"},
    {"legal", "registration", "jurisdiction", "address"},
    {"ownership", "governance"},
    {"model", "scope"},
    {"licence", "issuer", "expiry"},
    {"facility", "location", "status", "evidence"},
    {"facility", "equipment", "line"},
    {"line", "process", "competency"},
    {"materials", "products"},
    {"line", "capacity", "evidence"},
    {"qms", "lab", "evidence"},
    {"environment", "safety"},
    {"demand", "procurement"},
    {"finance", "insurance"},
    {"personnel", "competencies"},
]
PROFESSIONAL_STAGES = [
    {"name", "contact", "identity"}, {"appointment", "department", "designation", "employment", "date"},
    {"role", "responsibilities"}, {"school", "qualification", "date"}, {"body", "ref", "status"},
    {"years", "experience"}, {"process", "material", "evidence"}, {"facility", "line"},
    {"activities", "limits"},
]
INSTITUTION_DOCUMENTS = {
    "Corporate registration", "Representative authority", "Facility evidence", "Regulatory evidence",
    "Quality evidence", "Finance / insurance evidence",
}


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def integration_signature(value):
    secret = getattr(settings, "MANUFACTURING_INTEGRATION_SECRET", settings.SECRET_KEY).encode()
    return "sha256=" + hmac.new(secret, canonical_json(value), hashlib.sha256).hexdigest()


def verify_signature(raw_body, signature):
    secret = getattr(settings, "MANUFACTURING_INTEGRATION_SECRET", settings.SECRET_KEY).encode()
    expected = "sha256=" + hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    return bool(signature and hmac.compare_digest(signature, expected))


def active_appointments(user):
    """Approved appointments of someone who is still an active member of the institution."""
    return HubAppointment.objects.filter(
        user=user, status="Approved",
        institution__organisation__memberships__user=user,
        institution__organisation__memberships__is_active=True,
    )


def current_context(user):
    appointments = active_appointments(user).select_related("institution__organisation", "facility")
    context = HubContext.objects.filter(user=user).first()
    chosen = appointments.filter(pk=context.appointment_id).first() if context else None
    if chosen:
        return chosen
    if appointments.count() == 1:
        appointment = appointments.first()
        HubContext.objects.update_or_create(user=user, defaults={"appointment": appointment})
        return appointment
    if appointments.exists():
        raise ValidationError({"context": "Choose one of your approved appointments before continuing."})
    raise PermissionDenied("An approved manufacturing institution appointment is required.")


def set_context(user, appointment_id):
    appointment = active_appointments(user).filter(id=appointment_id).select_related("institution", "facility").first()
    if not appointment:
        raise NotFound("You do not hold this approved manufacturing appointment.")
    HubContext.objects.update_or_create(user=user, defaults={"appointment": appointment})
    return appointment


def participation_flags(model):
    if model not in PARTICIPATION_MODELS:
        return False, False
    return model != "Institutional mineral buyer", model != "Manufacturing service provider"


def require_participation(appointment, side):
    service, buyer = participation_flags(appointment.institution.confirmed_model or appointment.institution.requested_model)
    if side == "service" and not service:
        raise PermissionDenied("This institution's confirmed participation model does not include manufacturing services.")
    if side == "buyer" and not buyer:
        raise PermissionDenied("This institution's confirmed participation model does not include mineral purchasing.")


def facility_scope(appointment, facility):
    if appointment.facility_id and appointment.facility_id != facility.id:
        raise NotFound()


def require_role(appointment, roles):
    if appointment.role not in set(roles):
        raise PermissionDenied("Your approved manufacturing role cannot perform this action.")
    return appointment.role


def settings_tab_allowed(role, tab):
    if role in {"Institutional Administrator", "Internal Auditor", "Finance Director", "Finance Manager", "Cost Accountant", "Treasury Officer", "Financial Controller", "System Administrator"}:
        return True
    return tab in {"Notifications", "Security", "Personnel", "Roles and permissions", "Delegated authority", "Compliance records"}


def number(value, field):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({field: "Enter a valid number."})
    if not result.is_finite():
        raise ValidationError({field: "Enter a finite number."})
    return result


def available_capacity(institution):
    operational = sum((row.verified_capacity for row in institution.facilities.filter(status="Operational")), Decimal("0"))
    commitments = sum((row.reserved for row in institution.journeys.all()), Decimal("0"))
    bids = sum((row.quantity for row in institution.bids.filter(status="Selected")), Decimal("0"))
    return max(Decimal("0"), operational - commitments - bids)


def eligible(appointment, journey):
    institution = appointment.institution
    facility = journey.facility or institution.facilities.filter(status="Operational").first()
    return institution.eligibility == "Verified" and bool(facility and facility.status == "Operational")


def ready(appointment, journey):
    institution = appointment.institution
    return eligible(appointment, journey) and institution.purchasing_capacity == "Approved" and institution.insurance_coverage == "Covered"


def open_discrepancy(journey):
    return journey.discrepancies.filter(status="Open").exists()


def step_refusal(appointment, journey, step, output=None):
    ops = journey
    is_eligible = eligible(appointment, journey)
    is_ready = ready(appointment, journey)
    buyer_ok = appointment.institution.buyer_eligibility == "Verified"
    capacity = available_capacity(appointment.institution)
    discrepancy = open_discrepancy(journey)
    if step == "rfq":
        require_participation(appointment, "buyer")
        require_role(appointment, {"Institutional Administrator", "Managing Director", "Procurement Manager", "Procurement Officer", "Authorised Commercial Signatory"})
        if not (is_eligible and buyer_ok): return "Blocked: verified eligibility and buyer eligibility required."
        if ops.rfq_status == "Submitted": return "The RFQ is already submitted."
    elif step == "commit":
        require_participation(appointment, "buyer")
        require_role(appointment, {"Institutional Administrator", "Managing Director", "Procurement Manager", "Authorised Commercial Signatory"})
        if not (ops.rfq_status == "Submitted" and is_eligible and buyer_ok and appointment.institution.purchasing_capacity == "Approved"):
            return "Blocked: submitted RFQ, eligibility, buyer approval and financial readiness required."
        if ops.commitment_status == "Accepted": return "The quotation is already accepted."
        if ops.demand > capacity + ops.reserved: return "Blocked: verified capacity exceeded."
    elif step == "receive":
        require_participation(appointment, "buyer")
        require_role(appointment, {"Institutional Administrator", "Inventory Manager", "Materials Controller", "Warehouse Coordinator", "Procurement Manager"})
        if ops.commitment_status != "Accepted" or discrepancy: return "Blocked: accepted commitment and resolved discrepancy required."
        if ops.received >= ops.demand: return "Shipment has already been fully received."
    elif step == "plan":
        require_participation(appointment, "service")
        require_role(appointment, {"Institutional Administrator", "Plant Manager", "Production Manager", "Production Planning Manager", "Production Planning Officer"})
        if not (is_eligible and ops.commitment_status == "Accepted"): return "Blocked: eligibility and accepted commitment required."
        if ops.planned: return "Production plan already exists."
    elif step == "allocate":
        require_participation(appointment, "service")
        require_role(appointment, {"Institutional Administrator", "Production Manager", "Production Planning Manager", "Materials Controller", "Inventory Manager"})
        if not (ops.planned and ops.received >= ops.demand and not ops.allocated): return "Blocked: plan, sufficient received lot and no prior allocation required."
    elif step == "releaseOrder":
        require_participation(appointment, "service")
        require_role(appointment, {"Institutional Administrator", "Plant Manager", "Production Manager", "Manufacturing Director"})
        if not (is_ready and ops.allocated == ops.demand and not discrepancy and ops.order_status == "Planned"):
            return "Blocked: planned order, exact allocation, readiness and discrepancy clearance required."
    elif step == "start":
        require_participation(appointment, "service")
        require_role(appointment, {"Institutional Administrator", "Plant Manager", "Production Manager", "Production Supervisor"})
        if ops.order_status != "Released" or not is_ready: return "Blocked: released order and readiness required."
    elif step == "hold":
        require_participation(appointment, "service")
        require_role(appointment, {"Institutional Administrator", "Plant Manager", "Production Manager", "Production Supervisor"})
        if ops.order_status != "In production": return "Only an active batch may be placed on hold."
    elif step == "complete":
        require_participation(appointment, "service")
        require_role(appointment, {"Institutional Administrator", "Plant Manager", "Production Manager", "Production Supervisor"})
        if ops.order_status != "In production" or ops.hold or discrepancy: return "Blocked: active batch, no hold and discrepancy clearance required."
        if output is None or output <= 0: return "Enter actual output above zero."
        if output > ops.consumed: return "Output exceeds input consumed; record and resolve a discrepancy first."
    elif step == "qualityResult":
        return "Quality results are written by the Quality & Control integration."
    elif step == "qualityRelease":
        require_participation(appointment, "service")
        require_role(appointment, RELEASE_ROLES)
        if not (ops.quality == "Passed" and not discrepancy and ops.output > 0 and is_eligible): return "Blocked: passed quality result, eligibility and discrepancy clearance required."
        if ops.released: return "Output already released."
    elif step == "dispatch":
        require_participation(appointment, "service")
        require_role(appointment, {"Institutional Administrator", "Dispatch Officer", "Logistics Coordinator", "Commercial Manager"})
        if not (ops.released > 0 and not discrepancy and is_ready and not ops.dispatched): return "Blocked: quality release, readiness and discrepancy clearance required, or already dispatched."
    elif step == "delivery":
        require_participation(appointment, "buyer")
        require_role(appointment, {"Institutional Administrator", "Managing Director", "Procurement Manager", "Authorised Commercial Signatory"})
        if ops.dispatched <= 0: return "Dispatch required before delivery acceptance."
        if ops.delivered: return "The full dispatched quantity has already been accepted."
    elif step == "settle":
        require_participation(appointment, "buyer")
        require_role(appointment, {"Institutional Administrator", "Managing Director", "Finance Director", "Finance Manager", "Treasury Officer", "Financial Controller", "Commercial Manager", "Authorised Commercial Signatory"})
        if appointment.role == "Quality Assurance Manager": return "Quality Assurance Managers cannot settle a transaction."
        if not ops.delivered or discrepancy: return "Blocked: full accepted delivery and discrepancy clearance required."
        if ops.settled: return "Settlement is already recorded."
    else:
        raise ValidationError({"step": "Unknown manufacturing workflow step."})
    if journey.facility_id:
        facility_scope(appointment, journey.facility)
    return ""


@transaction.atomic
def record_action(appointment, actor, action, reference_value, previous="", new="", details=None, outbound=False):
    audit = HubAuditEvent.objects.create(
        institution=appointment.institution, actor=actor, role=appointment.role,
        action=action, record_reference=str(reference_value), previous=str(previous or ""),
        new=str(new or ""), details=details or {},
    )
    event = None
    if outbound:
        event_id = uuid.uuid4()
        key = str(event_id)
        envelope = {
            "eventId": str(event_id), "schemaVersion": 1, "source": "manufacturing-hub",
            "record": str(reference_value), "institution": str(appointment.institution.organisation_id),
            "actor": str(actor.id), "role": appointment.role, "time": timezone.now().isoformat(),
            "idempotencyKey": key, "payload": details or {},
        }
        event = HubOutboxEvent.objects.create(
            event_id=event_id, idempotency_key=key, institution=appointment.institution,
            event_type=action, record_reference=str(reference_value), payload=envelope,
            signature=integration_signature(envelope),
        )
    return audit, event


def lce(input_tonnes, grade_percent):
    return input_tonnes * grade_percent / Decimal("100") * Decimal("2.473")


def recovered_lce(input_tonnes, grade_percent, recovery_percent):
    return lce(input_tonnes, grade_percent) * recovery_percent / Decimal("100")
