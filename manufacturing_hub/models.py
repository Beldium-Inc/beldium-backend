import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from common.models import TimeStampedModel


def reference(prefix):
    return f"{prefix}-{secrets.randbelow(1_000_000_000):09d}"


def invitation_expiry():
    return timezone.now() + timedelta(days=14)


CLASSIFICATIONS = (
    "Lithium chemical manufacturing", "Battery component manufacturing", "Battery cell manufacturing",
    "Metallurgical manufacturing", "Industrial materials manufacturing", "Other manufacturing",
)
PARTICIPATION_MODELS = (
    "Manufacturing service provider", "Institutional mineral buyer", "Dual participation",
)
HUB_ROLES = (
    "Institutional Administrator", "Managing Director", "Executive Director", "Manufacturing Director",
    "Chief Operating Officer", "Internal Auditor", "Plant Manager", "Facility Manager", "Production Manager",
    "Production Supervisor", "Maintenance Manager", "Manufacturing Engineer", "Process Engineer", "Chemical Engineer",
    "Industrial Engineer", "Materials Engineer", "Metallurgical Engineer", "Mechanical Engineer", "Electrical Engineer",
    "Maintenance Engineer", "Production Planning Manager", "Production Planning Officer", "Materials Planning Officer",
    "Production Scheduling Officer", "Quality Assurance Manager", "Quality Control Officer", "Laboratory Coordinator",
    "Inspection Officer", "Authorised Product Release Officer", "Procurement Manager", "Procurement Officer",
    "Commercial Manager", "Contract Manufacturing Manager", "Institutional Relationship Manager",
    "Authorised Commercial Signatory", "Inventory Manager", "Materials Controller", "Warehouse Coordinator",
    "Logistics Coordinator", "Dispatch Officer", "Environmental Officer", "Health and Safety Officer",
    "Sustainability Officer", "Industrial Safety Manager", "Finance Director", "Finance Manager", "Cost Accountant",
    "Treasury Officer", "Financial Controller", "System Administrator",
)
RELEASE_ROLES = {"Quality Assurance Manager", "Authorised Product Release Officer"}


class ManufacturingInstitution(TimeStampedModel):
    organisation = models.OneToOneField("organisations.Organisation", on_delete=models.PROTECT, related_name="manufacturing_hub_profile")
    classification = models.CharField(max_length=100, choices=[(v, v) for v in CLASSIFICATIONS], blank=True)
    requested_model = models.CharField(max_length=50, choices=[(v, v) for v in PARTICIPATION_MODELS], blank=True)
    confirmed_model = models.CharField(max_length=50, choices=[(v, v) for v in PARTICIPATION_MODELS], blank=True)
    eligibility = models.CharField(max_length=50, default="Not assessed", db_index=True)
    buyer_eligibility = models.CharField(max_length=20, default="Restricted")
    purchasing_capacity = models.CharField(max_length=20, default="Restricted")
    insurance_coverage = models.CharField(max_length=20, default="Restricted")


class InstitutionApplication(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        PENDING = "Pending independent assessment", "Pending independent assessment"
        INFORMATION = "Additional information required", "Additional information required"
        APPROVED = "Approved", "Approved"
        CONDITIONAL = "Conditionally approved", "Conditionally approved"
        SUSPENDED = "Suspended", "Suspended"
        DEFERRED = "Deferred", "Deferred"
        DECLINED = "Declined", "Declined"
        WITHDRAWN = "Withdrawn", "Withdrawn"

    class Path(models.TextChoices):
        NEW = "new", "New institution"
        EXISTING = "existing", "Existing Beldium institution"
        JOIN = "join", "Join institution"
        INVITE = "invite", "Institution invitation"

    reference = models.CharField(max_length=32, unique=True, blank=True)
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.PROTECT, related_name="applications")
    applicant = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_institution_applications")
    path = models.CharField(max_length=12, choices=Path.choices)
    stage = models.PositiveSmallIntegerField(default=0)
    answers = models.JSONField(default=dict, blank=True)
    documents = models.JSONField(default=list, blank=True)
    declared = models.BooleanField(default=False)
    status = models.CharField(max_length=50, choices=Status.choices, default=Status.DRAFT, db_index=True)
    version = models.PositiveIntegerField(default=1)
    submitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["institution"], condition=Q(status__in=["Draft", "Pending independent assessment", "Additional information required"]), name="mfg_one_open_institution_application")]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = reference("MHA")
        super().save(*args, **kwargs)


class HubInvitation(TimeStampedModel):
    code_hash = models.CharField(max_length=64, unique=True)
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField(db_index=True)
    role = models.CharField(max_length=100, choices=[(v, v) for v in HUB_ROLES])
    facility = models.ForeignKey("HubFacility", on_delete=models.PROTECT, null=True, blank=True, related_name="invitations")
    expires_at = models.DateTimeField(default=invitation_expiry)
    used_at = models.DateTimeField(null=True, blank=True)
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_hub_invitations_issued")

    class Meta:
        constraints = [models.UniqueConstraint(models.functions.Lower("email"), F("institution"), condition=Q(used_at__isnull=True), name="mfg_one_active_hub_invite_per_institution_email")]


class ProfessionalApplication(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        PENDING = "Pending administrator approval", "Pending administrator approval"
        ASSESSMENT = "Pending independent assessment", "Pending independent assessment"
        INFORMATION = "Additional information required", "Additional information required"
        APPROVED = "Approved", "Approved"
        DECLINED = "Declined", "Declined"
        SUSPENDED = "Suspended", "Suspended"

    reference = models.CharField(max_length=32, unique=True, blank=True)
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.PROTECT, related_name="professional_applications")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_hub_applications")
    invitation = models.ForeignKey(HubInvitation, on_delete=models.PROTECT, null=True, blank=True, related_name="applications")
    role = models.CharField(max_length=100, choices=[(v, v) for v in HUB_ROLES])
    facility = models.ForeignKey("HubFacility", on_delete=models.PROTECT, null=True, blank=True, related_name="professional_applications")
    line_reference = models.CharField(max_length=64, blank=True)
    stage = models.PositiveSmallIntegerField(default=0)
    answers = models.JSONField(default=dict, blank=True)
    documents = models.JSONField(default=list, blank=True)
    declared = models.BooleanField(default=False)
    status = models.CharField(max_length=50, choices=Status.choices, default=Status.DRAFT, db_index=True)
    version = models.PositiveIntegerField(default=1)
    submitted_at = models.DateTimeField(null=True, blank=True)
    admin_approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="approved_manufacturing_hub_appointments")
    admin_approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = reference("MHP")
        super().save(*args, **kwargs)


class HubAppointment(TimeStampedModel):
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.CASCADE, related_name="appointments")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="manufacturing_hub_appointments")
    professional_application = models.ForeignKey(ProfessionalApplication, on_delete=models.PROTECT, null=True, blank=True, related_name="appointments")
    role = models.CharField(max_length=100, choices=[(v, v) for v in HUB_ROLES])
    facility = models.ForeignKey("HubFacility", on_delete=models.PROTECT, null=True, blank=True, related_name="appointments")
    line_reference = models.CharField(max_length=64, blank=True)
    delegated_authority = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, default="Pending", db_index=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="manufacturing_hub_appointments_approved")
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["institution", "user", "role", "facility", "line_reference"], condition=Q(status="Approved"), name="mfg_unique_active_hub_appointment")]


class HubContext(TimeStampedModel):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="manufacturing_hub_context")
    appointment = models.ForeignKey(HubAppointment, on_delete=models.CASCADE, related_name="selected_by")


class HubDecision(TimeStampedModel):
    class Kind(models.TextChoices):
        ELIGIBILITY = "eligibility", "Manufacturing eligibility"
        BUYER = "buyer", "Buyer eligibility"
        FINANCE = "finance", "Purchasing capacity"
        INSURANCE = "insurance", "Insurance coverage"

    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.CASCADE, related_name="decision_history")
    kind = models.CharField(max_length=20, choices=Kind.choices, db_index=True)
    value = models.CharField(max_length=50)
    source = models.CharField(max_length=60)
    source_record = models.CharField(max_length=64)
    version = models.PositiveIntegerField()
    event_id = models.UUIDField()
    actor = models.CharField(max_length=100)
    event_time = models.DateTimeField()
    payload = models.JSONField(default=dict)

    class Meta:
        ordering = ["institution", "kind", "-version"]
        constraints = [models.UniqueConstraint(fields=["institution", "kind", "version"], name="mfg_hub_decision_version_unique")]


class HubIntegrationInbox(TimeStampedModel):
    event_id = models.UUIDField(unique=True)
    source = models.CharField(max_length=60)
    idempotency_key = models.CharField(max_length=100)
    schema_version = models.PositiveSmallIntegerField()
    payload_hash = models.CharField(max_length=64)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "idempotency_key"], name="mfg_hub_integration_idempotency_unique")]


class HubFacility(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.CASCADE, related_name="facilities")
    name = models.CharField(max_length=255)
    location = models.CharField(max_length=255)
    status = models.CharField(max_length=30, default="Pending review", db_index=True)
    declared_capacity = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    verified_capacity = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    compliance_record = models.CharField(max_length=64, blank=True)
    verified_by = models.CharField(max_length=100, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    evidence_reference = models.CharField(max_length=255, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["institution", "name", "location"], name="mfg_hub_facility_identity_unique")]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = reference("BMF")
        super().save(*args, **kwargs)


class HubBid(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.CASCADE, related_name="bids")
    facility = models.ForeignKey(HubFacility, on_delete=models.PROTECT, null=True, blank=True, related_name="bids")
    opportunity_reference = models.CharField(max_length=64)
    quantity = models.DecimalField(max_digits=14, decimal_places=3)
    price = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")
    status = models.CharField(max_length=20, default="Draft", db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_bids_created")

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = reference("BID")
        super().save(*args, **kwargs)


class HubJourney(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.CASCADE, related_name="journeys")
    facility = models.ForeignKey(HubFacility, on_delete=models.PROTECT, null=True, blank=True, related_name="journeys")
    demand = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    grade_percent = models.DecimalField(max_digits=6, decimal_places=3, default=0)
    recovery_percent = models.DecimalField(max_digits=6, decimal_places=3, default=0)
    rfq_status = models.CharField(max_length=20, default="Draft")
    commitment_status = models.CharField(max_length=20, default="Not accepted")
    received = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    allocated = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    consumed = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    output = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    released = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    quality = models.CharField(max_length=30, default="Not tested")
    dispatched = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    delivered_quantity = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    delivered = models.BooleanField(default=False)
    settled = models.BooleanField(default=False)
    order_status = models.CharField(max_length=30, default="Not started")
    hold = models.BooleanField(default=False)
    planned = models.BooleanField(default=False)
    reserved = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    demand_reference = models.CharField(max_length=32, blank=True)
    rfq_reference = models.CharField(max_length=32, blank=True)
    commitment_reference = models.CharField(max_length=32, blank=True)
    lot_reference = models.CharField(max_length=32, blank=True)
    order_reference = models.CharField(max_length=32, blank=True)
    batch_reference = models.CharField(max_length=32, blank=True)
    release_reference = models.CharField(max_length=32, blank=True)
    dispatch_reference = models.CharField(max_length=32, blank=True)
    delivery_reference = models.CharField(max_length=32, blank=True)
    settlement_reference = models.CharField(max_length=32, blank=True)
    origin_material = models.CharField(max_length=255, blank=True)
    source_quality = models.CharField(max_length=80, blank=True)
    costs_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = reference("MJT")
        if not self.demand_reference:
            self.demand_reference = reference("DEM")
        super().save(*args, **kwargs)


class HubDiscrepancy(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    journey = models.ForeignKey(HubJourney, on_delete=models.CASCADE, related_name="discrepancies")
    quantity = models.DecimalField(max_digits=14, decimal_places=3)
    status = models.CharField(max_length=20, default="Open", db_index=True)
    resolution_reference = models.CharField(max_length=255, blank=True)
    rationale = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_discrepancies_created")
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="manufacturing_discrepancies_resolved")

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = reference("DSP")
        super().save(*args, **kwargs)


class HubCostRecord(TimeStampedModel):
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.CASCADE, related_name="cost_records")
    journey = models.ForeignKey(HubJourney, on_delete=models.CASCADE, null=True, blank=True, related_name="cost_records")
    name = models.CharField(max_length=200)
    amount_usd = models.DecimalField(max_digits=14, decimal_places=2)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_costs_recorded")


class HubRequirement(TimeStampedModel):
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.CASCADE, related_name="requirements")
    kind = models.CharField(max_length=20, choices=[("Finance", "Finance"), ("Insurance", "Insurance")])
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=20, default="Submitted")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_requirements_submitted")
    outbound_event_id = models.UUIDField(null=True, blank=True)


class HubDraftRecord(TimeStampedModel):
    reference = models.CharField(max_length=32, unique=True, blank=True)
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.CASCADE, related_name="draft_records")
    section = models.CharField(max_length=100)
    tab = models.CharField(max_length=150)
    name = models.CharField(max_length=200)
    details = models.TextField()
    status = models.CharField(max_length=40, default="Draft")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="manufacturing_drafts_created")

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = reference("MDR")
        super().save(*args, **kwargs)


class HubAuditEvent(TimeStampedModel):
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.PROTECT, related_name="audit_events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="manufacturing_hub_audit")
    role = models.CharField(max_length=100, blank=True)
    action = models.CharField(max_length=100)
    record_reference = models.CharField(max_length=64)
    previous = models.CharField(max_length=60, blank=True)
    new = models.CharField(max_length=60, blank=True)
    details = models.JSONField(default=dict, blank=True)

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            raise ValueError("Manufacturing Hub audit entries are append only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Manufacturing Hub audit entries are append only.")


class HubOutboxEvent(TimeStampedModel):
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    idempotency_key = models.CharField(max_length=100, unique=True)
    institution = models.ForeignKey(ManufacturingInstitution, on_delete=models.PROTECT, related_name="outbox_events")
    event_type = models.CharField(max_length=100)
    source = models.CharField(max_length=60, default="manufacturing-hub")
    record_reference = models.CharField(max_length=64)
    record_version = models.PositiveIntegerField(default=1)
    schema_version = models.PositiveSmallIntegerField(default=1)
    payload = models.JSONField(default=dict)
    signature = models.CharField(max_length=80)
    delivery_status = models.CharField(max_length=20, default="pending")

    class Meta:
        ordering = ["created_at"]
