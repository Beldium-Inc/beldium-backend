"""Settlement and invoicing domain.

``marketplace.MarketplaceOrder`` already carries a lightweight
``payment_status`` for its own buy-now flow; this app is the fuller
settlement ledger for the cross-domain transaction spine in ``ecosystem`` —
an ``Invoice`` raised against a ``Transaction`` and the ``Payment`` rows
received against it. It keeps the same status vocabulary shape
(pending/paid/...) so a dashboard summing "outstanding" across both concepts
reads consistently.

``Invoice`` has no hard FK to ``ecosystem.Transaction`` — it only carries the
transaction's reference string — so this app has no import-time dependency on
``ecosystem``. The FK lives the other way round instead
(``ecosystem.Transaction.finance_invoice``), which is the direction the
dashboard actually queries.
"""
import secrets

from django.conf import settings
from decimal import Decimal, ROUND_HALF_UP
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction as db_transaction
from django.utils import timezone

from common.models import TimeStampedModel


class FinanceInstitutionClassification(models.TextChoices):
    COMMERCIAL_BANK = "Commercial bank", "Commercial bank"
    MERCHANT_BANK = "Merchant bank", "Merchant bank"
    DEVELOPMENT_FINANCE = "Development finance institution", "Development finance institution"
    MULTILATERAL_BANK = "Multilateral development bank", "Multilateral development bank"
    REGIONAL_BANK = "Regional development bank", "Regional development bank"
    EXPORT_CREDIT = "Export credit agency", "Export credit agency"
    TRADE_FINANCE = "Trade finance institution", "Trade finance institution"
    INVESTMENT_BANK = "Investment bank", "Investment bank"
    ASSET_MANAGER = "Asset management company", "Asset management company"
    PRIVATE_EQUITY = "Private equity fund", "Private equity fund"
    PRIVATE_CREDIT = "Private credit fund", "Private credit fund"
    VENTURE_CAPITAL = "Venture capital fund", "Venture capital fund"
    INFRASTRUCTURE = "Infrastructure fund", "Infrastructure fund"
    COMMODITY_FINANCE = "Commodity financing institution", "Commodity financing institution"
    NON_BANK = "Non-bank financial institution", "Non-bank financial institution"
    MICROFINANCE = "Microfinance institution", "Microfinance institution"
    COOPERATIVE = "Cooperative financial institution", "Cooperative financial institution"
    SOVEREIGN_WEALTH = "Sovereign wealth fund", "Sovereign wealth fund"
    FAMILY_OFFICE = "Family office", "Family office"
    GUARANTEE = "Guarantee institution", "Guarantee institution"
    ELIGIBLE_INVESTOR = "Eligible institutional investor", "Eligible institutional investor"
    OTHER_ELIGIBLE = "Other legally eligible financing organisation", "Other legally eligible financing organisation"
    INSURANCE_COMPANY = "Insurance company", "Insurance company"
    ESCROW_PROVIDER = "Escrow provider", "Escrow provider"


class FinanceInstitutionStatus(models.TextChoices):
    DRAFT = "Draft", "Draft"
    SUBMITTED = "Submitted", "Submitted"
    PRELIMINARY = "Under preliminary review", "Under preliminary review"
    DETAILED = "Under detailed assessment", "Under detailed assessment"
    INFORMATION_REQUIRED = "Additional information required", "Additional information required"
    CONDITIONAL = "Conditionally approved", "Conditionally approved"
    VERIFIED = "Fully verified", "Fully verified"
    RESTRICTED = "Restricted", "Restricted"
    SUSPENDED = "Suspended", "Suspended"
    REJECTED = "Rejected", "Rejected"
    WITHDRAWN = "Withdrawn", "Withdrawn"
    RENEWAL = "Renewal required", "Renewal required"


class FinanceInstitution(TimeStampedModel):
    """Verified finance-sector profile for an institution organisation."""
    organisation = models.OneToOneField(
        "organisations.Organisation", on_delete=models.PROTECT, related_name="finance_profile",
    )
    classification = models.CharField(max_length=80, choices=FinanceInstitutionClassification.choices)
    status = models.CharField(
        max_length=40, choices=FinanceInstitutionStatus.choices,
        default=FinanceInstitutionStatus.DRAFT, db_index=True,
    )
    declared_capital = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    approved_capital = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)

    def __str__(self):
        return f"{self.organisation.name} ({self.classification})"


class FinanceInstitutionApplication(TimeStampedModel):
    """Step-saved application for one finance institution, owned by its applicant."""
    applicant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_institution_applications",
    )
    institution = models.OneToOneField(
        FinanceInstitution, on_delete=models.PROTECT, null=True, blank=True, related_name="application",
    )
    reference = models.CharField(max_length=32, unique=True, null=True, blank=True, editable=False)
    data = models.JSONField(default=dict, blank=True)
    completed_steps = models.JSONField(default=list, blank=True)
    current_step = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(
        max_length=40, choices=FinanceInstitutionStatus.choices,
        default=FinanceInstitutionStatus.DRAFT, db_index=True,
    )
    submitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["applicant"], name="unique_finance_application_applicant")]

class FinanceInstitutionRole(models.TextChoices):
    ADMIN = "Institutional administrator", "Institutional administrator"
    EXECUTIVE = "Executive representative", "Executive representative"
    RELATIONSHIP = "Relationship manager", "Relationship manager"
    CREDIT = "Credit analyst", "Credit analyst"
    RISK = "Risk officer", "Risk officer"
    LEGAL = "Legal officer", "Legal officer"
    COMPLIANCE = "Institutional compliance officer", "Institutional compliance officer"
    COMMITTEE = "Committee member", "Committee member"
    CHAIR = "Committee chairperson", "Committee chairperson"
    FACILITY = "Facility manager", "Facility manager"
    TREASURY = "Treasury officer", "Treasury officer"
    DISBURSEMENT = "Disbursement officer", "Disbursement officer"
    PORTFOLIO = "Portfolio manager", "Portfolio manager"
    SETTLEMENT = "Settlement and reconciliation officer", "Settlement and reconciliation officer"
    AUDITOR = "Internal auditor", "Internal auditor"
    OBSERVER = "Read-only observer", "Read-only observer"


class FinanceInstitutionMember(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        APPROVED = "Approved", "Approved"
        REJECTED = "Rejected", "Rejected"
        SUSPENDED = "Suspended", "Suspended"

    institution = models.ForeignKey(FinanceInstitution, on_delete=models.CASCADE, related_name="members")
    membership = models.OneToOneField(
        "organisations.OrganisationMembership", on_delete=models.CASCADE, related_name="finance_membership",
    )
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="finance_institution_memberships")
    role = models.CharField(max_length=60, choices=FinanceInstitutionRole.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    authority_limit = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    authority_currency = models.CharField(max_length=3, default="USD")
    authority_expires_at = models.DateTimeField(null=True, blank=True)
    appointment_evidence = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user"], name="unique_finance_institution_member_user")]


class FinanceInstitutionInvitation(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        ACCEPTED = "Accepted", "Accepted"
        REVOKED = "Revoked", "Revoked"
        EXPIRED = "Expired", "Expired"

    institution = models.ForeignKey(FinanceInstitution, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    role = models.CharField(max_length=60, choices=FinanceInstitutionRole.choices)
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_invitations_sent")
    accepted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="finance_invitations_accepted")


class FinanceMembershipRequest(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        APPROVED = "Approved", "Approved"
        REJECTED = "Rejected", "Rejected"

    institution = models.ForeignKey(FinanceInstitution, on_delete=models.CASCADE, related_name="membership_requests")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_membership_requests")
    role = models.CharField(max_length=60, choices=FinanceInstitutionRole.choices)
    position = models.CharField(max_length=120)
    department = models.CharField(max_length=120, blank=True)
    appointment_relationship = models.CharField(max_length=120)
    qualifications = models.TextField()
    appointment_evidence = models.TextField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="finance_membership_decisions")
    decision_reason = models.TextField(blank=True)


class FinanceAuthorityProposal(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        APPROVED = "Approved", "Approved"
        REJECTED = "Rejected", "Rejected"

    institution = models.ForeignKey(FinanceInstitution, on_delete=models.CASCADE, related_name="authority_proposals")
    recipient = models.ForeignKey(FinanceInstitutionMember, on_delete=models.PROTECT, related_name="authority_proposals")
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_authority_proposals")
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    expires_at = models.DateTimeField()
    reason = models.TextField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="finance_authority_decisions")
    decision_reason = models.TextField(blank=True)


class FinanceEvidenceStatus(models.TextChoices):
    MISSING = "Missing", "Missing"
    SUBMITTED = "Submitted", "Submitted"
    UNDER_REVIEW = "Under review", "Under review"
    VERIFIED = "Verified", "Verified"
    REJECTED = "Rejected", "Rejected"
    EXPIRED = "Expired", "Expired"
    REPLACEMENT_REQUIRED = "Replacement required", "Replacement required"
    NOT_APPLICABLE = "Not applicable", "Not applicable"


class FinanceEvidenceDocument(TimeStampedModel):
    """Immutable uploaded version; the largest version number is current."""
    application = models.ForeignKey(
        FinanceInstitutionApplication, on_delete=models.CASCADE, related_name="evidence_documents",
    )
    requirement_id = models.CharField(max_length=120, db_index=True)
    version = models.PositiveIntegerField()
    name = models.CharField(max_length=200)
    issuer = models.CharField(max_length=200, blank=True)
    reference = models.CharField(max_length=200, blank=True)
    issue_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    applicability = models.CharField(max_length=30, default="applicable")
    notes = models.TextField(blank=True)
    file = models.FileField(upload_to="finance/evidence/%Y/%m/")
    file_size = models.PositiveIntegerField()
    mime_type = models.CharField(max_length=120)
    sha256 = models.CharField(max_length=64)
    storage_key = models.CharField(max_length=255, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    uploaded_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(
        max_length=30, choices=FinanceEvidenceStatus.choices,
        default=FinanceEvidenceStatus.SUBMITTED, db_index=True,
    )

    class Meta:
        ordering = ["requirement_id", "-version"]
        constraints = [models.UniqueConstraint(
            fields=["application", "requirement_id", "version"], name="unique_finance_evidence_version",
        )]


class FinanceComplianceCase(TimeStampedModel):
    """Compliance desk case opened once when an institution submits."""
    application = models.OneToOneField(
        FinanceInstitutionApplication, on_delete=models.PROTECT, related_name="compliance_case",
    )
    institution = models.ForeignKey(FinanceInstitution, on_delete=models.PROTECT, related_name="compliance_cases")
    name = models.CharField(max_length=255)
    kind = models.CharField(max_length=20, default="Institution")
    classification = models.CharField(max_length=80, choices=FinanceInstitutionClassification.choices)
    jurisdiction = models.CharField(max_length=100)
    proposed_mandate = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=40, choices=FinanceInstitutionStatus.choices, db_index=True)
    risk = models.CharField(max_length=30, default="Assessment incomplete")
    assigned_officer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="finance_assigned_cases",
    )
    submitted_at = models.DateTimeField()
    deadline = models.DateField()
    financial_capacity = models.JSONField(default=dict, blank=True)
    evidence_list = models.JSONField(default=list, blank=True)
    assessments = models.JSONField(default=list, blank=True)
    conditions = models.JSONField(default=list, blank=True)
    requests = models.JSONField(default=list, blank=True)
    eligibility_records = models.JSONField(default=list, blank=True)
    monitoring_events = models.JSONField(default=list, blank=True)
    audit = models.JSONField(default=list, blank=True)
    recused_people = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-submitted_at"]


class PendingFinanceEvidenceUpload(TimeStampedModel):
    application = models.ForeignKey(FinanceInstitutionApplication, on_delete=models.CASCADE, related_name="pending_evidence_uploads")
    requirement_id = models.CharField(max_length=120)
    metadata = models.JSONField(default=dict, blank=True)
    key = models.CharField(max_length=100, unique=True)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120)
    size = models.PositiveIntegerField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    document = models.ForeignKey(FinanceEvidenceDocument, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        indexes = [models.Index(fields=["completed_at", "expires_at"])]


class FinanceReviewerRole(models.TextChoices):
    HEAD = "Head of Finance Compliance", "Head of Finance Compliance"
    INTAKE = "Compliance Intake Officer", "Compliance Intake Officer"
    REGULATORY = "Regulatory Compliance Officer", "Regulatory Compliance Officer"
    DUE_DILIGENCE = "Financial Due Diligence Analyst", "Financial Due Diligence Analyst"
    LEGAL = "Legal Counsel", "Legal Counsel"
    CRIME = "Financial Crime Compliance Specialist", "Financial Crime Compliance Specialist"
    RISK = "Institutional Risk Analyst", "Institutional Risk Analyst"
    COMPETENCY = "Professional Competency Assessor", "Professional Competency Assessor"
    ENVIRONMENT = "Environmental and Social Risk Specialist", "Environmental and Social Risk Specialist"
    DOCUMENT = "Document Verification Officer", "Document Verification Officer"
    SENIOR = "Senior Compliance Approver", "Senior Compliance Approver"
    MONITORING = "Compliance Monitoring Officer", "Compliance Monitoring Officer"
    AUDITOR = "Compliance Auditor", "Compliance Auditor"
    EXTERNAL = "Authorised External Specialist", "Authorised External Specialist"


class FinanceReviewerAppointment(TimeStampedModel):
    class Authority(models.TextChoices):
        READ = "Read only", "Read only"
        REVIEW = "Assigned review", "Assigned review"
        DECIDE = "Final decision", "Final decision"

    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        APPROVED = "Approved", "Approved"
        REJECTED = "Rejected", "Rejected"
        EXPIRED = "Expired", "Expired"
        REVOKED = "Revoked", "Revoked"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_reviewer_appointments")
    job_title = models.CharField(max_length=120)
    role = models.CharField(max_length=60, choices=FinanceReviewerRole.choices)
    scope_all_cases = models.BooleanField(default=False)
    case_ids = models.JSONField(default=list, blank=True)
    authority = models.CharField(max_length=30, choices=Authority.choices, default=Authority.READ)
    ends_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    appointed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_appointments_made")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="finance_appointments_approved")


class FinanceCaseConflict(TimeStampedModel):
    case = models.ForeignKey(FinanceComplianceCase, on_delete=models.CASCADE, related_name="conflicts")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_case_conflicts")
    reason = models.TextField()
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="resolved_finance_conflicts")


class FinanceCaseEvidenceReview(TimeStampedModel):
    class Outcome(models.TextChoices):
        UNDER_REVIEW = "Under review", "Under review"
        VERIFIED = "Verified", "Verified"
        REJECTED = "Rejected", "Rejected"
        EXPIRED = "Expired", "Expired"
        REPLACEMENT = "Replacement required", "Replacement required"
        NOT_APPLICABLE = "Not applicable", "Not applicable"

    case = models.ForeignKey(FinanceComplianceCase, on_delete=models.CASCADE, related_name="evidence_reviews")
    document = models.ForeignKey(FinanceEvidenceDocument, on_delete=models.PROTECT, related_name="reviews")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_evidence_reviews")
    outcome = models.CharField(max_length=30, choices=Outcome.choices)
    rationale = models.TextField()

    class Meta:
        ordering = ["-created_at"]


class FinanceCaseAssessment(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        COMPLETE = "Complete", "Complete"

    case = models.ForeignKey(FinanceComplianceCase, on_delete=models.CASCADE, related_name="assessment_records")
    category = models.CharField(max_length=100)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_assessment_records")
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.PENDING)
    finding = models.TextField(blank=True)
    score = models.PositiveSmallIntegerField(null=True, blank=True)
    risk = models.CharField(max_length=30, default="Assessment incomplete")
    evidence = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["case", "category"], name="unique_finance_case_assessment")]


class FinanceCaseRequest(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        RESPONDED = "Responded", "Responded"
        ACCEPTED = "Accepted", "Accepted"
        REOPENED = "Reopened", "Reopened"
        RESOLVED = "Resolved", "Resolved"

    case = models.ForeignKey(FinanceComplianceCase, on_delete=models.CASCADE, related_name="request_records")
    subject = models.CharField(max_length=200)
    detail = models.TextField()
    deadline = models.DateField(null=True, blank=True)
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_requests_sent")
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_requests_received")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    response = models.TextField(blank=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="finance_requests_resolved")
    resolved_at = models.DateTimeField(null=True, blank=True)


class FinanceCaseCondition(TimeStampedModel):
    case = models.ForeignKey(FinanceComplianceCase, on_delete=models.CASCADE, related_name="condition_records")
    detail = models.TextField()
    deadline = models.DateField(null=True, blank=True)
    response = models.TextField(blank=True)
    answered_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="finance_conditions_answered")
    answered_at = models.DateTimeField(null=True, blank=True)
    resolved = models.BooleanField(default=False)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="finance_conditions_resolved")
    resolved_at = models.DateTimeField(null=True, blank=True)


class FinanceEligibilityRecord(TimeStampedModel):
    institution = models.ForeignKey(FinanceInstitution, on_delete=models.PROTECT, related_name="eligibility_records")
    case = models.ForeignKey(FinanceComplianceCase, on_delete=models.PROTECT, related_name="eligibility_versions")
    version = models.PositiveIntegerField()
    status = models.CharField(max_length=40, choices=FinanceInstitutionStatus.choices)
    approved_capital = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    approved_products = models.JSONField(default=list, blank=True)
    conditions = models.JSONField(default=list, blank=True)
    restrictions = models.JSONField(default=list, blank=True)
    effective_at = models.DateTimeField()
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["institution", "version"], name="unique_finance_eligibility_version")]


class FinanceProduct(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        PENDING_REVIEW = "Pending review", "Pending review"
        ACTIVE = "Active", "Active"
        REJECTED = "Rejected", "Rejected"
        RETIRED = "Retired", "Retired"

    institution = models.ForeignKey(FinanceInstitution, on_delete=models.CASCADE, related_name="products")
    name = models.CharField(max_length=160)
    instrument = models.CharField(max_length=80)
    minimum_usd = models.DecimalField(max_digits=18, decimal_places=2)
    maximum_usd = models.DecimalField(max_digits=18, decimal_places=2)
    maximum_tenor_days = models.PositiveIntegerField()
    annual_pricing_percent = models.DecimalField(max_digits=8, decimal_places=4)
    fee_percent = models.DecimalField(max_digits=8, decimal_places=4)
    eligible_minerals = models.JSONField(default=list, blank=True)
    eligible_jurisdictions = models.JSONField(default=list, blank=True)
    collateral_required = models.BooleanField(default=False)
    insurance_required = models.BooleanField(default=False)
    binding_commitment_required = models.BooleanField(default=False)
    delegated_authority_usd = models.DecimalField(max_digits=18, decimal_places=2)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_products_created")


class FinanceTransaction(TimeStampedModel):
    class Status(models.TextChoices):
        OPPORTUNITY = "Opportunity", "Opportunity"
        ASSESSMENT = "Assessment", "Assessment"
        DECISION = "Decision", "Decision"
        EXECUTION = "Execution", "Execution"
        SETTLEMENT = "Settlement", "Settlement"
        COMPLETED = "Completed", "Completed"
        EXCEPTION = "Exception", "Exception"

    reference = models.CharField(max_length=50, unique=True)
    mineral = models.CharField(max_length=120)
    country = models.CharField(max_length=100)
    buyer = models.CharField(max_length=255, blank=True)
    quantity_tonnes = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    commercial_value = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total_execution_cost = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    buyer_contribution = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    other_funding = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    financing_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    currency = models.CharField(max_length=3, default="USD")
    origination_path = models.CharField(max_length=30, default="Buyer originated")
    legal_borrower = models.CharField(max_length=255, blank=True)
    obligor = models.CharField(max_length=255, blank=True)
    destination = models.CharField(max_length=255, blank=True)
    grade = models.CharField(max_length=80, blank=True)
    commercial_commitment = models.CharField(max_length=50, default="RFQ only")
    commitment_reference = models.CharField(max_length=150, blank=True)
    payment_terms = models.CharField(max_length=200, blank=True)
    funding_date = models.DateField(null=True, blank=True)
    execution_days = models.PositiveIntegerField(default=0)
    risk = models.CharField(max_length=30, default="Low")
    exception = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.OPPORTUNITY, db_index=True)
    passport = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="finance_transactions_originated")

    @property
    def financing_need(self):
        return max(self.total_execution_cost - self.buyer_contribution - self.other_funding, Decimal("0.00"))


class FinanceSectorEvent(TimeStampedModel):
    source_event_id = models.CharField(max_length=160, unique=True)
    sector = models.CharField(max_length=40)
    occurred_at = models.DateTimeField()
    actor_reference = models.CharField(max_length=120, blank=True)
    evidence_reference = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=40)
    payload = models.JSONField(default=dict, blank=True)
    transaction = models.ForeignKey(FinanceTransaction, on_delete=models.SET_NULL, null=True, blank=True, related_name="sector_events")


class FinanceTransactionCost(TimeStampedModel):
    transaction = models.ForeignKey(FinanceTransaction, on_delete=models.CASCADE, related_name="costs")
    sector = models.CharField(max_length=60)
    provider = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    quantity = models.DecimalField(max_digits=18, decimal_places=3, default=1)
    unit_cost = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")
    exchange_rate = models.DecimalField(max_digits=18, decimal_places=6, default=1)
    quotation_reference = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=30, default="Proposed")
    milestone = models.CharField(max_length=120, blank=True)
    approved = models.BooleanField(default=False)

    @property
    def total_usd(self):
        return self.quantity * self.unit_cost * self.exchange_rate


class FinanceSupplyAllocation(TimeStampedModel):
    transaction = models.ForeignKey(FinanceTransaction, on_delete=models.CASCADE, related_name="supply_allocations")
    miner_organisation = models.ForeignKey("organisations.Organisation", on_delete=models.PROTECT, related_name="finance_supply_allocations")
    site_reference = models.CharField(max_length=120)
    licensed = models.BooleanField(default=False)
    capacity_tonnes = models.DecimalField(max_digits=18, decimal_places=3)
    inventory_tonnes = models.DecimalField(max_digits=18, decimal_places=3)
    allocated_tonnes = models.DecimalField(max_digits=18, decimal_places=3)


class FinanceTransactionApplication(TimeStampedModel):
    class Status(models.TextChoices):
        UNDER_ASSESSMENT = "Under assessment", "Under assessment"
        RETURNED = "Returned", "Returned"
        REJECTED = "Rejected", "Rejected"
        WITHDRAWN = "Withdrawn", "Withdrawn"
        FURTHER_INFO = "Further information requested", "Further information requested"

    transaction = models.ForeignKey(FinanceTransaction, on_delete=models.PROTECT, related_name="institution_applications")
    institution = models.ForeignKey(FinanceInstitution, on_delete=models.PROTECT, related_name="transaction_applications")
    product = models.ForeignKey(FinanceProduct, on_delete=models.PROTECT, related_name="applications")
    relationship_manager = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_relationship_applications")
    analyst = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_analyst_applications")
    deadline = models.DateField()
    status = models.CharField(max_length=40, choices=Status.choices, default=Status.UNDER_ASSESSMENT, db_index=True)
    interest_status = models.CharField(max_length=20, default="Interested")
    decision = models.CharField(max_length=40, blank=True)
    decision_reason = models.TextField(blank=True)
    borrower_acceptance_reference = models.CharField(max_length=150, blank=True)
    borrower_accepted_at = models.DateTimeField(null=True, blank=True)
    conditions_reviewed = models.BooleanField(default=False)
    conflicted_users = models.JSONField(default=list, blank=True)
    security_status = models.CharField(max_length=20, default="Pending")
    escrow_status = models.CharField(max_length=20, default="Pending")
    security_notes = models.TextField(blank=True)
    escrow_notes = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["transaction", "institution"], name="unique_finance_transaction_institution")]


class FinanceAssessment(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        COMPLETE = "Complete", "Complete"
        FURTHER_INFO = "Further information required", "Further information required"

    application = models.ForeignKey(FinanceTransactionApplication, on_delete=models.CASCADE, related_name="assessments")
    category = models.CharField(max_length=80)
    finding = models.TextField(blank=True)
    risk = models.CharField(max_length=20, default="Low")
    status = models.CharField(max_length=40, choices=Status.choices, default=Status.PENDING)
    evidence_reference = models.CharField(max_length=150, blank=True)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_transaction_assessments")
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["application", "category"], name="unique_finance_transaction_assessment")]


class FinanceTransactionRequest(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        RESPONDED = "Responded", "Responded"
        ACCEPTED = "Accepted", "Accepted"
        REOPENED = "Reopened", "Reopened"

    application = models.ForeignKey(FinanceTransactionApplication, on_delete=models.CASCADE, related_name="requests")
    subject = models.CharField(max_length=200)
    deadline = models.DateField(null=True, blank=True)
    detail = models.TextField()
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_transaction_requests_sent")
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_transaction_requests_received")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    response = models.TextField(blank=True)


class FinanceOffer(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        INTERNAL_REVIEW = "Internal review", "Internal review"
        NEGOTIATION = "Negotiation", "Negotiation"
        COUNTEROFFER = "Counteroffer", "Counteroffer"
        WITHDRAWN = "Withdrawn", "Withdrawn"
        APPROVED = "Approved", "Approved"
        REJECTED = "Rejected", "Rejected"

    application = models.ForeignKey(FinanceTransactionApplication, on_delete=models.CASCADE, related_name="offers")
    version = models.PositiveIntegerField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    tenor_days = models.PositiveIntegerField()
    annual_pricing_percent = models.DecimalField(max_digits=8, decimal_places=4)
    fee_percent = models.DecimalField(max_digits=8, decimal_places=4)
    security = models.JSONField(default=list, blank=True)
    covenants = models.JSONField(default=list, blank=True)
    conditions_precedent = models.JSONField(default=list, blank=True)
    valid_until = models.DateField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_offers_created")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["application", "version"], name="unique_finance_offer_version")]


class FinanceCommitteeVote(TimeStampedModel):
    offer = models.ForeignKey(FinanceOffer, on_delete=models.CASCADE, related_name="votes")
    voter = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_committee_votes")
    vote = models.CharField(max_length=10)
    proposed_result = models.CharField(max_length=40)
    reason = models.TextField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["offer", "voter"], name="unique_finance_offer_voter")]


class FinanceFacility(TimeStampedModel):
    class Status(models.TextChoices):
        ACTIVE = "Active", "Active"
        CLOSED = "Closed", "Closed"

    application = models.OneToOneField(FinanceTransactionApplication, on_delete=models.PROTECT, related_name="facility")
    offer = models.ForeignKey(FinanceOffer, on_delete=models.PROTECT, related_name="facilities")
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    maturity_date = models.DateField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE, db_index=True)
    security_status = models.CharField(max_length=20, default="Pending")
    escrow_status = models.CharField(max_length=20, default="Pending")
    reserved_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)


class FinanceDisbursement(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        APPROVED = "Approved", "Approved"
        REJECTED = "Rejected", "Rejected"
        RETURNED = "Returned", "Returned"
        PAID = "Paid", "Paid"

    facility = models.ForeignKey(FinanceFacility, on_delete=models.PROTECT, related_name="disbursements")
    sector = models.CharField(max_length=60)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    beneficiary = models.CharField(max_length=255)
    evidence_reference = models.CharField(max_length=150)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    maker = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_disbursements_made")
    checker = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="finance_disbursements_checked")
    approved_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    notes = models.TextField(blank=True)


class FinanceCollateral(TimeStampedModel):
    transaction = models.ForeignKey(FinanceTransaction, on_delete=models.CASCADE, related_name="collateral_records")
    application = models.OneToOneField(FinanceTransactionApplication, on_delete=models.CASCADE, null=True, blank=True, related_name="collateral")
    asset = models.CharField(max_length=255)
    owner = models.CharField(max_length=255)
    valuation = models.DecimalField(max_digits=18, decimal_places=2)
    valuation_date = models.DateField()
    security_status = models.CharField(max_length=20, default="Pending")
    encumbrances = models.TextField(blank=True)


class FinanceInsuranceCover(TimeStampedModel):
    transaction = models.ForeignKey(FinanceTransaction, on_delete=models.CASCADE, related_name="insurance_cover_records")
    application = models.OneToOneField(FinanceTransactionApplication, on_delete=models.CASCADE, null=True, blank=True, related_name="insurance_cover")
    insurer = models.CharField(max_length=255)
    policy = models.CharField(max_length=150)
    coverage = models.DecimalField(max_digits=18, decimal_places=2)
    expiry = models.DateField()
    beneficiary = models.CharField(max_length=255)
    exclusions = models.TextField(blank=True)
    deductible = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    status = models.CharField(max_length=20, default="Pending")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="finance_insurance_covers_submitted")
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="finance_insurance_covers_reviewed")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_reason = models.TextField(blank=True)


class FinanceSettlementRecord(TimeStampedModel):
    class Kind(models.TextChoices):
        BUYER_PROCEEDS = "Buyer proceeds", "Buyer proceeds"
        PRINCIPAL = "Principal repayment", "Principal repayment"
        CHARGES = "Charges", "Charges"
        OTHER = "Other obligation", "Other obligation"

    facility = models.ForeignKey(FinanceFacility, on_delete=models.PROTECT, related_name="settlement_records")
    kind = models.CharField(max_length=30, choices=Kind.choices)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    reference = models.CharField(max_length=150)
    contractual_basis = models.TextField(blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="finance_settlement_records")


class FinanceAuditEvent(TimeStampedModel):
    institution = models.ForeignKey(FinanceInstitution, on_delete=models.PROTECT, null=True, blank=True, related_name="audit_events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="finance_audit_events")
    role = models.CharField(max_length=80, blank=True)
    action = models.CharField(max_length=100)
    record_type = models.CharField(max_length=80)
    record_id = models.CharField(max_length=64)
    previous = models.JSONField(default=dict, blank=True)
    new_value = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]


class FinanceNotification(TimeStampedModel):
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="finance_notifications")
    kind = models.CharField(max_length=80)
    title = models.CharField(max_length=200)
    detail = models.TextField(blank=True)
    record_type = models.CharField(max_length=80, blank=True)
    record_id = models.CharField(max_length=64, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)


def invoice_reference():
    return f"INV-{timezone.now().year}-{secrets.token_hex(4).upper()}"


def payment_reference():
    return f"PMT-{timezone.now().year}-{secrets.token_hex(4).upper()}"


class InvoiceStatus(models.TextChoices):
    DRAFT = "draft", "Draft"
    ISSUED = "issued", "Issued"
    PARTIALLY_PAID = "partially_paid", "Partially paid"
    PAID = "paid", "Paid"
    OVERDUE = "overdue", "Overdue"
    DISPUTED = "disputed", "Disputed"
    CANCELLED = "cancelled", "Cancelled"


class PaymentMethod(models.TextChoices):
    BANK_TRANSFER = "bank_transfer", "Bank transfer"
    LETTER_OF_CREDIT = "letter_of_credit", "Letter of credit"
    ESCROW = "escrow", "Escrow"
    CARD = "card", "Card"
    CASH = "cash", "Cash"
    OTHER = "other", "Other"


class PaymentStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    CLEARED = "cleared", "Cleared"
    FAILED = "failed", "Failed"
    REVERSED = "reversed", "Reversed"


class PlatformFeeRate(TimeStampedModel):
    """Append-only fee policy; each issued record keeps its chosen version."""
    version = models.PositiveIntegerField(unique=True)
    rate_percent = models.DecimalField(max_digits=7, decimal_places=4, validators=[MinValueValidator(0)])
    effective_from = models.DateTimeField(db_index=True)
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-effective_from", "-version"]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValueError("Fee rate versions are append only.")
        return super().save(*args, **kwargs)

    @classmethod
    def current(cls):
        return cls.objects.filter(effective_from__lte=timezone.now()).first()


def fee_amount(base, rate_percent):
    return (Decimal(base) * Decimal(rate_percent) / Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP,
    )


class Invoice(TimeStampedModel):
    reference = models.CharField(max_length=50, unique=True, default=invoice_reference, editable=False)
    seller_organisation = models.ForeignKey(
        "organisations.Organisation", on_delete=models.PROTECT, related_name="invoices_issued"
    )
    buyer_organisation = models.ForeignKey(
        "organisations.Organisation", on_delete=models.PROTECT, related_name="invoices_received"
    )
    transaction_reference = models.CharField(max_length=50, blank=True, db_index=True)
    description = models.CharField(max_length=255, blank=True)
    amount = models.DecimalField(max_digits=15, decimal_places=2, validators=[MinValueValidator(0)])
    platform_fee_rate = models.ForeignKey(
        PlatformFeeRate, on_delete=models.PROTECT, null=True, blank=True, related_name="invoices",
    )
    platform_fee_percent = models.DecimalField(max_digits=7, decimal_places=4, null=True, blank=True)
    platform_fee_amount = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    platform_fee_base_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    platform_fee_payer = models.ForeignKey(
        "organisations.Organisation", on_delete=models.PROTECT, null=True, blank=True,
        related_name="platform_fee_invoices",
    )
    platform_fee_fixed_at = models.DateTimeField(null=True, blank=True)
    currency = models.CharField(max_length=3, default="USD")
    advance_percent = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=20, choices=InvoiceStatus.choices, default=InvoiceStatus.DRAFT, db_index=True)
    issued_at = models.DateTimeField(null=True, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.reference

    @property
    def amount_paid(self):
        """Confirmed money only: payments that have cleared."""
        total = self.payments.filter(status=PaymentStatus.CLEARED).aggregate(models.Sum("amount"))["amount__sum"]
        return Decimal(total or 0).quantize(Decimal("0.01"))

    @property
    def balance(self):
        """Amount minus confirmed payments. Overpayment is refused on write, so this is never negative."""
        return self.amount - self.amount_paid

    @property
    def amount_outstanding(self):
        return max(self.balance, Decimal("0.00"))

    @property
    def age_days(self):
        """Whole days since the invoice was issued (created, if never issued)."""
        start = self.issued_at or self.created_at
        return max((timezone.now() - start).days, 0) if start else None

    @property
    def days_overdue(self):
        if not self.due_at or self.due_at >= timezone.now():
            return 0
        return (timezone.now() - self.due_at).days

    def refresh_status(self):
        """Recompute status from confirmed payments. Called after each payment write.

        Draft, cancelled and disputed invoices keep their status: a person put
        them there and only a person takes them out.
        """
        if self.status in {InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT, InvoiceStatus.DISPUTED}:
            return
        paid = self.amount_paid
        if self.amount > 0 and paid >= self.amount:
            self.status = InvoiceStatus.PAID
            self.paid_at = self.paid_at or timezone.now()
        else:
            # A reversed payment can take a paid invoice back, so clear paid_at.
            self.paid_at = None
            if paid > 0:
                self.status = InvoiceStatus.PARTIALLY_PAID
            elif self.due_at and self.due_at < timezone.now():
                self.status = InvoiceStatus.OVERDUE
            else:
                self.status = InvoiceStatus.ISSUED
        self.save(update_fields=["status", "paid_at", "updated_at"])


class Payment(TimeStampedModel):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="payments")
    reference = models.CharField(max_length=50, unique=True, default=payment_reference, editable=False)
    amount = models.DecimalField(max_digits=15, decimal_places=2, validators=[MinValueValidator(0)])
    currency = models.CharField(max_length=3, default="USD")
    method = models.CharField(max_length=20, choices=PaymentMethod.choices, default=PaymentMethod.BANK_TRANSFER)
    external_reference = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=20, choices=PaymentStatus.choices, default=PaymentStatus.PENDING, db_index=True)
    received_at = models.DateTimeField(null=True, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.reference

    def check_against_invoice(self, invoice):
        """Refuse a payment the invoice cannot take: wrong currency, cancelled invoice, or overpayment."""
        if (self.currency or "").upper() != (invoice.currency or "").upper():
            raise ValidationError({
                "currency": f"Payment is in {self.currency} but invoice {invoice.reference} is in {invoice.currency}.",
            })
        if invoice.status == InvoiceStatus.CANCELLED:
            raise ValidationError({"invoice": f"Invoice {invoice.reference} is cancelled and cannot take payments."})
        if self.status == PaymentStatus.CLEARED:
            others = invoice.payments.filter(status=PaymentStatus.CLEARED)
            if self.pk:
                others = others.exclude(pk=self.pk)
            already = others.aggregate(models.Sum("amount"))["amount__sum"] or Decimal("0.00")
            balance = invoice.amount - already
            if Decimal(self.amount) > balance:
                raise ValidationError({
                    "amount": f"Payment of {self.amount} {invoice.currency} is more than the balance due "
                              f"({max(balance, Decimal('0.00'))} {invoice.currency}) on invoice {invoice.reference}.",
                })

    def save(self, *args, **kwargs):
        # Lock the invoice so two payments recorded at once cannot both fit the same balance.
        with db_transaction.atomic():
            invoice = Invoice.objects.select_for_update().get(pk=self.invoice_id)
            self.amount = Decimal(self.amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            self.check_against_invoice(invoice)
            super().save(*args, **kwargs)
            invoice.refresh_status()
