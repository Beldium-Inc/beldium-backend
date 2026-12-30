from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from manufacturing.models import (
    ASSESSMENT_AREAS, AssessmentAssignment, ManufacturingApplication,
    ProfessionalEligibilityRecord, RegisterRecord,
)

HEAD = "Head of Manufacturing Compliance"
INTAKE = "Application Intake Officer"
APPROVER = "Senior Manufacturing Compliance Approver"
CAPACITY = "Production Capacity Analyst"
COMPETENCY = "Professional Competency Verification Officer"
MONITORING = "Continuous Monitoring Officer"
APPEALS = "Appeals and Reconsideration Officer"
AUDITOR = "Internal Auditor"
NO_WRITE = {
    "Data Protection Officer", AUDITOR, "System Administrator",
    "Financial Readiness Liaison", "Insurance Readiness Liaison",
}

ROLE_AREAS = {
    "Corporate Verification Officer": ["Corporate verification"],
    "Beneficial Ownership Analyst": ["Ownership and governance"],
    "Regulatory Compliance Officer": ["Regulatory compliance"],
    "Industrial Facility Inspector": ["Facility verification"],
    "Industrial Equipment Assessor": ["Equipment verification"],
    "Manufacturing Engineering Assessor": ["Production line assessment", "Technical manufacturing assessment"],
    "Chemical Process Assessor": ["Technical manufacturing assessment"],
    "Materials and Metallurgical Assessor": ["Material compatibility assessment"],
    "Electrical and Mechanical Engineering Assessor": ["Equipment verification", "Production line assessment"],
    CAPACITY: ["Production capacity assessment"],
    "Industrial Quality Assessor": ["Quality management assessment"],
    "Environmental Compliance Specialist": ["Environmental assessment"],
    "Occupational Health and Safety Specialist": ["Occupational safety assessment"],
    "Responsible Sourcing Specialist": ["Responsible sourcing assessment"],
    COMPETENCY: ["Professional competency assessment"],
    "Financial Readiness Liaison": ["Commercial readiness"],
    "Insurance Readiness Liaison": ["Commercial readiness"],
    "Legal Counsel": ["Regulatory compliance"],
    "Risk and Governance Officer": ["Consolidated assessment dossiers"],
    APPROVER: ["Independent approvals"],
}


def professional_record(user, require_mfa=True):
    if not user or not user.is_authenticated:
        return None
    today = timezone.localdate()
    record = ProfessionalEligibilityRecord.objects.filter(user=user).select_related(
        "application", "supervisor"
    ).order_by("-created_at", "-version").first()
    if not record or record.status not in {"Approved", "Conditionally approved"}:
        return None
    if record.valid_until and record.valid_until < today:
        return None
    if require_mfa:
        from accounts import mfa
        if not mfa.is_enabled(user):
            return None
    return record


def latest_eligibility_records(*, role=None, user=None):
    """Return each person's newest record for each role, across applications."""
    records = ProfessionalEligibilityRecord.objects.select_related("application")
    if role is not None:
        records = records.filter(role=role)
    if user is not None:
        records = records.filter(user=user)
    newest = {}
    for record in records.order_by("-created_at", "-version", "-pk"):
        newest.setdefault((record.user_id, record.role), record)
    return list(newest.values())


def active_principal_records(*, role=None, user=None, today=None):
    today = today or timezone.localdate()
    return [
        record for record in latest_eligibility_records(role=role, user=user)
        if record.status in {"Approved", "Conditionally approved"}
        and (record.valid_until is None or record.valid_until >= today)
    ]


def current_role(user):
    record = professional_record(user)
    return record.role if record else ""


def require_role(user, roles):
    role = current_role(user)
    if role not in set(roles):
        raise PermissionDenied("Active manufacturing professional authority is required.")
    return role


def require_writer(user, roles):
    role = require_role(user, roles)
    record = professional_record(user)
    if record and record.status == "Conditionally approved":
        raise PermissionDenied("Conditionally approved professionals are supervised and cannot record outcomes.")
    return role


def active_assignments(record):
    return AssessmentAssignment.objects.filter(professional=record, status="Accepted")


def application_visible(user, application):
    role_record = professional_record(user)
    role = role_record.role if role_record else ""
    if role in {HEAD, APPROVER}:
        return True
    if role in {INTAKE, AUDITOR, APPROVER}:
        return True
    if role_record and active_assignments(role_record).filter(application=application).exists():
        return True
    areas = ROLE_AREAS.get(role, [])
    return bool(areas and RegisterRecord.objects.filter(application=application, kind="assessments", area__in=areas).exists())


def scoped_application(user, pk):
    try:
        application = ManufacturingApplication.objects.get(pk=pk)
    except ManufacturingApplication.DoesNotExist:
        raise NotFound()
    if not application_visible(user, application):
        raise NotFound()
    return application


def record_visible(user, record):
    role_record = professional_record(user)
    if not role_record:
        return False
    role = role_record.role
    if role in {HEAD, APPROVER}:
        return True
    if role == AUDITOR:
        return False
    assignments = active_assignments(role_record)
    if role_record.application.classification == "Independent industrial assessor" or assignments.exists():
        facility_refs = set(assignments.filter(application=record.application).values_list("facility_reference", flat=True))
        if not facility_refs:
            return False
        record_facility = record.data.get("facility_reference", "")
        return (
            record.reference in facility_refs
            or record.scope in facility_refs
            or record_facility in facility_refs
            or any(record.reference == f"MAS-{ref}" or record.reference == f"EVD-{ref}" for ref in facility_refs)
        )
    if record.kind == RegisterRecord.Kind.ASSESSMENT:
        return record.owning_role == role or record.area in ROLE_AREAS.get(role, [])
    if record.kind == RegisterRecord.Kind.FACILITY and role == "Industrial Facility Inspector":
        return True
    if record.kind == RegisterRecord.Kind.EQUIPMENT and role in {"Industrial Equipment Assessor", "Electrical and Mechanical Engineering Assessor"}:
        return True
    if record.kind == RegisterRecord.Kind.LINE and role in {"Manufacturing Engineering Assessor", "Electrical and Mechanical Engineering Assessor"}:
        return True
    if record.kind == RegisterRecord.Kind.CAPABILITY and role in {"Manufacturing Engineering Assessor", "Chemical Process Assessor", "Materials and Metallurgical Assessor"}:
        return True
    if record.kind == RegisterRecord.Kind.PERSONNEL and role == "Professional Competency Verification Officer":
        return True
    return record.kind == RegisterRecord.Kind.EVIDENCE and RegisterRecord.objects.filter(
        kind=RegisterRecord.Kind.ASSESSMENT, application=record.application,
        area__in=ROLE_AREAS.get(role, []), evidence__contains=[record.reference],
    ).exists()


def scoped_record(user, pk):
    try:
        record = RegisterRecord.objects.get(pk=pk)
    except RegisterRecord.DoesNotExist:
        raise NotFound()
    if not record_visible(user, record):
        raise NotFound()
    return record


def role_can_record_area(role, record):
    return role == HEAD or (record.owning_role == role and record.area in ASSESSMENT_AREAS)
