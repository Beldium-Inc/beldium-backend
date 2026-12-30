import hashlib
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from common.models import TimeStampedModel


def _token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def invitation_expiry():
    return timezone.now() + timedelta(days=14)


def _numbered_reference(prefix):
    return f"{prefix}-{secrets.randbelow(1_000_000_000):09d}"


class ApplicationStatus(models.TextChoices):
    SUBMITTED = "Submitted", "Submitted"
    INTAKE_REVIEW = "Intake review", "Intake review"
    ACCEPTED = "Accepted", "Accepted"
    ASSESSMENT_ASSIGNED = "Assessment assigned", "Assessment assigned"
    ASSESSMENT_IN_PROGRESS = "Assessment in progress", "Assessment in progress"
    ADDITIONAL_INFORMATION = "Additional information required", "Additional information required"
    AWAITING_APPROVAL = "Awaiting independent approval", "Awaiting independent approval"
    CONDITIONALLY_APPROVED = "Conditionally approved", "Conditionally approved"
    RESTRICTED = "Restricted", "Restricted"
    DEFERRED = "Deferred", "Deferred"
    DECLINED = "Declined", "Declined"
    WITHDRAWN = "Withdrawn", "Withdrawn"
    APPROVED = "Approved", "Approved"


class ProfessionalStatus(models.TextChoices):
    DRAFT = "Draft", "Draft"
    PENDING = "Pending assessment", "Pending assessment"
    AWAITING_APPROVAL = "Awaiting independent approval", "Awaiting independent approval"
    APPROVED = "Approved", "Approved"
    CONDITIONAL = "Conditionally approved", "Conditionally approved"
    EVIDENCE = "Additional evidence required", "Additional evidence required"
    ENTITLEMENT = "Entitlement required", "Entitlement required"
    DECLINED = "Declined", "Declined"
    EXPIRED = "Expired", "Expired"
    SUSPENDED = "Suspended", "Suspended"
    REVOKED = "Revoked", "Revoked"


COMPLIANCE_ROLES = (
    "Head of Manufacturing Compliance", "Application Intake Officer", "Corporate Verification Officer",
    "Beneficial Ownership Analyst", "Regulatory Compliance Officer", "Industrial Facility Inspector",
    "Industrial Equipment Assessor", "Manufacturing Engineering Assessor", "Chemical Process Assessor",
    "Materials and Metallurgical Assessor", "Electrical and Mechanical Engineering Assessor",
    "Production Capacity Analyst", "Industrial Quality Assessor", "Environmental Compliance Specialist",
    "Occupational Health and Safety Specialist", "Responsible Sourcing Specialist",
    "Professional Competency Verification Officer", "Financial Readiness Liaison", "Insurance Readiness Liaison",
    "Legal Counsel", "Risk and Governance Officer", "Senior Manufacturing Compliance Approver",
    "Continuous Monitoring Officer", "Appeals and Reconsideration Officer", "Data Protection Officer",
    "Internal Auditor", "System Administrator",
)
CLASSIFICATIONS = (
    "Beldium compliance personnel", "Independent industrial assessor",
    "External assessment institution", "Authorised auditor",
)
ASSESSMENT_AREAS = (
    "Corporate verification", "Ownership and governance", "Regulatory compliance", "Facility verification",
    "Equipment verification", "Production line assessment", "Technical manufacturing assessment",
    "Material compatibility assessment", "Production capacity assessment", "Quality management assessment",
    "Environmental assessment", "Occupational safety assessment", "Responsible sourcing assessment",
    "Professional competency assessment", "Commercial readiness",
)


class ManufacturingApplication(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    organisation = models.ForeignKey(
        "organisations.Organisation", on_delete=models.PROTECT, null=True, blank=True,
        related_name="manufacturing_applications",
    )
    institution_name = models.CharField(max_length=255)
    location = models.CharField(max_length=255)
    classification = models.CharField(max_length=100)
    status = models.CharField(max_length=50, choices=ApplicationStatus.choices, default=ApplicationStatus.SUBMITTED, db_index=True)
    risk = models.CharField(max_length=40, default="Not assessed")
    requested_scope = models.JSONField(default=dict, blank=True)
    version = models.PositiveIntegerField(default=1)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="owned_manufacturing_applications")
    received_at = models.DateTimeField(default=timezone.now, db_index=True)
    source_hub_application = models.UUIDField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ["-received_at"]
        constraints = [models.UniqueConstraint(
            models.functions.Lower("institution_name"),
            condition=~Q(status__in=[ApplicationStatus.DECLINED, ApplicationStatus.WITHDRAWN]),
            name="mfg_active_application_name_ci_unique",
        )]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("MCA")
        super().save(*args, **kwargs)


class ExternalAssessmentInstitution(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending assessment", "Pending assessment"
        AWAITING_APPROVAL = "Awaiting independent approval", "Awaiting independent approval"
        APPROVED = "Approved", "Approved"
        DECLINED = "Declined", "Declined"

    reference = models.CharField(max_length=32, unique=True, blank=True)
    eligibility_reference = models.CharField(max_length=32, blank=True)
    name = models.CharField(max_length=255)
    email = models.EmailField()
    jurisdiction = models.CharField(max_length=100)
    registration_reference = models.CharField(max_length=150)
    accreditation_reference = models.CharField(max_length=150)
    accreditation_expiry = models.DateField()
    mandate = models.TextField()
    technical_scope = models.TextField()
    independence_evidence = models.TextField()
    status = models.CharField(max_length=50, choices=Status.choices, default=Status.PENDING, db_index=True)
    administrator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="manufacturing_assessment_institutions")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="submitted_manufacturing_institutions")
    administrator_invite_hash = models.CharField(max_length=64, blank=True)
    administrator_invite_expires_at = models.DateTimeField(null=True, blank=True)
    recommended_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="recommended_manufacturing_institutions")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="decided_manufacturing_institutions")
    decision_reason = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(models.functions.Lower("name"), name="mfg_external_institution_name_ci_unique"),
            models.UniqueConstraint(models.functions.Lower("email"), name="mfg_external_institution_email_ci_unique"),
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("EXT")
        super().save(*args, **kwargs)


class ProfessionalInvitation(TimeStampedModel):
    class Status(models.TextChoices):
        ISSUED = "Issued", "Issued"
        ACCEPTED = "Accepted", "Accepted"
        REVOKED = "Revoked", "Revoked"
        EXPIRED = "Expired", "Expired"

    reference = models.CharField(max_length=32, unique=True, blank=True)
    code_hash = models.CharField(max_length=64, unique=True)
    email = models.EmailField(db_index=True)
    name = models.CharField(max_length=200)
    role = models.CharField(max_length=100, choices=[(v, v) for v in COMPLIANCE_ROLES])
    institution = models.CharField(max_length=255)
    classification = models.CharField(max_length=100, choices=[(v, v) for v in CLASSIFICATIONS])
    jurisdiction = models.CharField(max_length=100)
    competency_scope = models.TextField()
    proposed_authority = models.CharField(max_length=100, blank=True)
    expires_at = models.DateTimeField(default=invitation_expiry, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ISSUED, db_index=True)
    issuer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="issued_manufacturing_invitations")
    external_institution = models.ForeignKey(ExternalAssessmentInstitution, on_delete=models.PROTECT, null=True, blank=True, related_name="invitations")
    accepted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="accepted_manufacturing_invitations")

    class Meta:
        constraints = [models.UniqueConstraint(models.functions.Lower("email"), condition=Q(status="Issued"), name="mfg_one_issued_invite_per_email")]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("MINV")
        super().save(*args, **kwargs)

    @property
    def available(self):
        return self.status == self.Status.ISSUED and self.expires_at > timezone.now()


class ProfessionalAccessRequest(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    name = models.CharField(max_length=200)
    email = models.EmailField(db_index=True)
    institution = models.CharField(max_length=255)
    classification = models.CharField(max_length=100, choices=[(v, v) for v in CLASSIFICATIONS])
    role = models.CharField(max_length=100, choices=[(v, v) for v in COMPLIANCE_ROLES])
    discipline = models.CharField(max_length=150)
    manufacturing_years = models.PositiveSmallIntegerField()
    assessment_years = models.PositiveSmallIntegerField()
    jurisdiction = models.CharField(max_length=100)
    evidence_reference = models.CharField(max_length=255)
    reason = models.TextField()
    status = models.CharField(max_length=50, default="Pending preliminary review", db_index=True)
    decision_reason = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="reviewed_manufacturing_access_requests")
    invitation = models.ForeignKey(ProfessionalInvitation, on_delete=models.SET_NULL, null=True, blank=True, related_name="access_requests")

    class Meta:
        constraints = [models.UniqueConstraint(models.functions.Lower("email"), condition=~Q(status="Declined"), name="mfg_one_active_access_request_per_email")]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("PAR")
        super().save(*args, **kwargs)


class ProfessionalApplication(TimeStampedModel):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="manufacturing_professional_applications")
    reference = models.CharField(max_length=32, unique=True, blank=True)
    role = models.CharField(max_length=100, choices=[(v, v) for v in COMPLIANCE_ROLES])
    classification = models.CharField(max_length=100, choices=[(v, v) for v in CLASSIFICATIONS])
    institution = models.CharField(max_length=255)
    jurisdiction = models.CharField(max_length=100, blank=True)
    process_scope = models.CharField(max_length=255, blank=True)
    material_scope = models.CharField(max_length=255, blank=True)
    invitation = models.ForeignKey(ProfessionalInvitation, on_delete=models.PROTECT, null=True, blank=True, related_name="applications")
    entitlement_requested = models.BooleanField(default=False)
    stages = models.JSONField(default=dict, blank=True)
    current_stage = models.PositiveSmallIntegerField(default=0)
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=50, choices=ProfessionalStatus.choices, default=ProfessionalStatus.DRAFT, db_index=True)
    recommendation = models.CharField(max_length=60, blank=True)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="reviewed_manufacturing_professional_applications")
    review_gates = models.JSONField(default=list, blank=True)
    rationale = models.TextField(blank=True)
    supervisor = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="supervised_applications")
    submitted_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-updated_at"]
        constraints = [
            models.UniqueConstraint(fields=["user"], condition=Q(status__in=["Draft", "Pending assessment", "Awaiting independent approval", "Additional evidence required", "Entitlement required"]), name="mfg_one_open_professional_app_per_user")
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("MPA")
        super().save(*args, **kwargs)


class ProfessionalEligibilityRecord(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    application = models.ForeignKey(ProfessionalApplication, on_delete=models.PROTECT, related_name="eligibility_records")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_eligibility_records")
    role = models.CharField(max_length=100)
    authority = models.JSONField(default=list, blank=True)
    jurisdiction = models.CharField(max_length=100)
    status = models.CharField(max_length=40)
    valid_until = models.DateField(null=True, blank=True)
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="approved_manufacturing_eligibility_records")
    supervisor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="supervised_manufacturing_eligibility_records")
    version = models.PositiveIntegerField()
    rationale = models.TextField()

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("PEAR")
        super().save(*args, **kwargs)


class AssessmentAssignment(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    professional = models.ForeignKey(ProfessionalEligibilityRecord, on_delete=models.PROTECT, related_name="assignments")
    application = models.ForeignKey(ManufacturingApplication, on_delete=models.PROTECT, related_name="assignments")
    facility_reference = models.CharField(max_length=64)
    jurisdiction = models.CharField(max_length=100)
    process_scope = models.CharField(max_length=255)
    material_scope = models.CharField(max_length=255)
    conflict_checked = models.BooleanField(default=False)
    status = models.CharField(max_length=30, default="Accepted", db_index=True)
    assigned_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_assignments_made")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["professional", "facility_reference"], condition=Q(status="Accepted"), name="mfg_active_assignment_per_facility")]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("MASA")
        super().save(*args, **kwargs)


class RegisterRecord(TimeStampedModel):
    class Kind(models.TextChoices):
        FACILITY = "facilities", "Facilities"
        EQUIPMENT = "equipment", "Equipment"
        LINE = "lines", "Production lines"
        CAPABILITY = "capabilities", "Capabilities"
        PERSONNEL = "personnel", "Personnel"
        EVIDENCE = "evidence", "Evidence"
        ASSESSMENT = "assessments", "Assessments"

    kind = models.CharField(max_length=20, choices=Kind.choices, db_index=True)
    reference = models.CharField(max_length=40, unique=True, blank=True)
    application = models.ForeignKey(ManufacturingApplication, on_delete=models.PROTECT, null=True, blank=True, related_name="register_records")
    name = models.CharField(max_length=255)
    scope = models.CharField(max_length=255, blank=True)
    location = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=50, default="Under review", db_index=True)
    risk = models.CharField(max_length=40, blank=True)
    owner = models.CharField(max_length=150, blank=True)
    detail = models.TextField(blank=True)
    requirement = models.TextField(blank=True)
    finding = models.TextField(blank=True)
    evidence = models.JSONField(default=list, blank=True)
    issuer = models.CharField(max_length=255, blank=True)
    issued_at = models.DateField(null=True, blank=True)
    expires_at = models.DateField(null=True, blank=True)
    area = models.CharField(max_length=100, blank=True)
    owning_role = models.CharField(max_length=100, blank=True)
    data = models.JSONField(default=dict, blank=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["kind", "reference"]
        indexes = [models.Index(fields=["application", "kind", "status"])]

    def save(self, *args, **kwargs):
        if not self.reference:
            prefix = {"facilities": "FAC", "equipment": "EQ", "lines": "LINE", "capabilities": "CAP", "personnel": "PER", "evidence": "EVD", "assessments": "MAS"}[self.kind]
            self.reference = _numbered_reference(prefix)
        super().save(*args, **kwargs)


class CapacityAssessment(TimeStampedModel):
    facility = models.OneToOneField(RegisterRecord, on_delete=models.PROTECT, related_name="capacity_assessment")
    installed = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    demonstrated = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    effective = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    shared = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    committed = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    reserved = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    output = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    written_evidence = models.TextField()
    rationale = models.TextField()
    version = models.PositiveIntegerField(default=1)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_capacity_changes")

    @property
    def effective_input(self):
        return min(self.effective, self.shared)

    @property
    def available_input(self):
        return max(0, self.effective_input - self.committed - self.reserved)


class EvidenceRequest(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    application = models.ForeignKey(ManufacturingApplication, on_delete=models.PROTECT, related_name="evidence_requests")
    required_evidence = models.JSONField(default=list)
    reason = models.TextField()
    deadline = models.DateField()
    status = models.CharField(max_length=20, default="Submitted", db_index=True)
    response = models.JSONField(default=dict, blank=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_evidence_requests")

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("REQ")
        super().save(*args, **kwargs)


class ManufacturingEligibilityRecord(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    application = models.ForeignKey(ManufacturingApplication, on_delete=models.PROTECT, related_name="eligibility_records")
    organisation = models.ForeignKey("organisations.Organisation", on_delete=models.PROTECT, null=True, blank=True, related_name="manufacturing_eligibility_records")
    scope = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=40, db_index=True)
    rationale = models.TextField()
    capacity_limit = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    mineral_purchase_excluded = models.BooleanField(default=True)
    version = models.PositiveIntegerField()
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_eligibility_decisions")
    decision_participants = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["application", "-version"]
        constraints = [models.UniqueConstraint(fields=["application", "version"], name="mfg_eligibility_version_unique")]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("MER")
        super().save(*args, **kwargs)


class MonitoringRecord(TimeStampedModel):
    class Kind(models.TextChoices):
        MONITORING = "monitoring", "Monitoring event"
        CORRECTIVE = "corrective", "Corrective action"

    kind = models.CharField(max_length=20, choices=Kind.choices, db_index=True)
    reference = models.CharField(max_length=32, unique=True, blank=True)
    application = models.ForeignKey(ManufacturingApplication, on_delete=models.PROTECT, null=True, blank=True, related_name="monitoring_records")
    name = models.CharField(max_length=255)
    scope = models.CharField(max_length=255)
    risk = models.CharField(max_length=20, default="Medium")
    finding = models.TextField()
    required_action = models.TextField(blank=True)
    status = models.CharField(max_length=40, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_monitoring_created")
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="manufacturing_monitoring_reviewed")

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("CAR" if self.kind == self.Kind.CORRECTIVE else "MON")
        super().save(*args, **kwargs)


class ManufacturingAppeal(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    application = models.ForeignKey(ManufacturingApplication, on_delete=models.PROTECT, related_name="appeals")
    decision = models.ForeignKey(ManufacturingEligibilityRecord, on_delete=models.PROTECT, null=True, blank=True, related_name="appeals")
    grounds = models.TextField()
    evidence = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=40, default="Under review", db_index=True)
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_appeals_submitted")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="manufacturing_appeals_decided")
    decision_reason = models.TextField(blank=True)

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = _numbered_reference("APL")
        super().save(*args, **kwargs)


class ComplianceAuditEvent(TimeStampedModel):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="manufacturing_compliance_audit")
    role = models.CharField(max_length=100, blank=True)
    action = models.CharField(max_length=100)
    record_reference = models.CharField(max_length=64)
    previous_status = models.CharField(max_length=60, blank=True)
    new_status = models.CharField(max_length=60, blank=True)
    reason = models.TextField(blank=True)
    details = models.JSONField(default=dict, blank=True)

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            raise ValueError("Manufacturing audit entries are append only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Manufacturing audit entries are append only.")


class ManufacturingIntegrationEvent(TimeStampedModel):
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    event_type = models.CharField(max_length=100)
    source = models.CharField(max_length=60, default="manufacturing-compliance")
    record_reference = models.CharField(max_length=64)
    record_version = models.PositiveIntegerField(default=1)
    schema_version = models.PositiveSmallIntegerField(default=1)
    correlation_reference = models.CharField(max_length=64, blank=True)
    payload = models.JSONField(default=dict)
    signature = models.CharField(max_length=80, blank=True)
    delivery_status = models.CharField(max_length=30, default="pending")
    delivery_attempts = models.PositiveSmallIntegerField(default=0)
    last_delivery_attempt_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]


class ManufacturingNotification(TimeStampedModel):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="manufacturing_notifications")
    title = models.CharField(max_length=200)
    detail = models.TextField()
    read_at = models.DateTimeField(null=True, blank=True)


class ManufacturingConfigNote(TimeStampedModel):
    key = models.CharField(max_length=100, unique=True)
    note = models.TextField()
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_config_notes")
