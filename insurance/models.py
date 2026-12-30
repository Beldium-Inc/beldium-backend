from django.conf import settings
from django.db import models

from common.models import TimeStampedModel


class InsuranceClassification(models.TextChoices):
    GENERAL = "General insurance company", "General insurance company"
    SPECIALIST = "Specialist insurance company", "Specialist insurance company"
    MARINE = "Marine insurance company", "Marine insurance company"
    MINING = "Mining and industrial insurance company", "Mining and industrial insurance company"
    TRADE_CREDIT = "Trade credit insurer", "Trade credit insurer"
    EXPORT_CREDIT = "Export credit insurer", "Export credit insurer"
    POLITICAL_RISK = "Political risk insurer", "Political risk insurer"
    REINSURER = "Reinsurance company", "Reinsurance company"
    BROKER = "Insurance broker", "Insurance broker"
    AGENT = "Insurance agent", "Insurance agent"
    MGA = "Managing general agent", "Managing general agent"
    POOL = "Insurance pool", "Insurance pool"
    SYNDICATE = "Insurance syndicate", "Insurance syndicate"
    LOSS_ADJUSTER = "Loss adjusting company", "Loss adjusting company"
    SURVEYOR = "Risk surveying company", "Risk surveying company"
    ACTUARIAL = "Actuarial service provider", "Actuarial service provider"
    CLAIMS_ADMIN = "Claims administration company", "Claims administration company"


class InsuranceFamily(models.TextChoices):
    INSURER = "insurer", "Insurer"
    REINSURER = "reinsurer", "Reinsurer"
    BROKER = "broker", "Broker"
    AGENT = "agent", "Agent"
    MGA = "mga", "Managing general agent"
    POOL = "pool", "Pool or syndicate"
    PROFESSIONAL = "professional", "Professional services"
    CLAIMS = "claims", "Claims administration"


CLASSIFICATION_FAMILY = {
    InsuranceClassification.GENERAL: InsuranceFamily.INSURER,
    InsuranceClassification.SPECIALIST: InsuranceFamily.INSURER,
    InsuranceClassification.MARINE: InsuranceFamily.INSURER,
    InsuranceClassification.MINING: InsuranceFamily.INSURER,
    InsuranceClassification.TRADE_CREDIT: InsuranceFamily.INSURER,
    InsuranceClassification.EXPORT_CREDIT: InsuranceFamily.INSURER,
    InsuranceClassification.POLITICAL_RISK: InsuranceFamily.INSURER,
    InsuranceClassification.REINSURER: InsuranceFamily.REINSURER,
    InsuranceClassification.BROKER: InsuranceFamily.BROKER,
    InsuranceClassification.AGENT: InsuranceFamily.AGENT,
    InsuranceClassification.MGA: InsuranceFamily.MGA,
    InsuranceClassification.POOL: InsuranceFamily.POOL,
    InsuranceClassification.SYNDICATE: InsuranceFamily.POOL,
    InsuranceClassification.LOSS_ADJUSTER: InsuranceFamily.PROFESSIONAL,
    InsuranceClassification.SURVEYOR: InsuranceFamily.PROFESSIONAL,
    InsuranceClassification.ACTUARIAL: InsuranceFamily.PROFESSIONAL,
    InsuranceClassification.CLAIMS_ADMIN: InsuranceFamily.CLAIMS,
}


class InsuranceInstitutionProfile(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        SUBMITTED = "Submitted", "Submitted"
        UNDER_REVIEW = "Under review", "Under review"
        ADDITIONAL_INFORMATION = "Additional information required", "Additional information required"
        APPROVED = "Approved", "Approved"
        CONDITIONALLY_APPROVED = "Conditionally approved", "Conditionally approved"
        RESTRICTED = "Restricted", "Restricted"
        SUSPENDED = "Suspended", "Suspended"
        REJECTED = "Rejected", "Rejected"

    organisation = models.OneToOneField(
        "organisations.Organisation", on_delete=models.PROTECT, related_name="insurance_profile",
    )
    classification = models.CharField(max_length=60, choices=InsuranceClassification.choices)
    family = models.CharField(max_length=20, choices=InsuranceFamily.choices)
    status = models.CharField(max_length=40, choices=Status.choices, default=Status.DRAFT, db_index=True)

    def save(self, *args, **kwargs):
        self.family = CLASSIFICATION_FAMILY[self.classification]
        return super().save(*args, **kwargs)


class InsuranceApplicationStatus(models.TextChoices):
    DRAFT = "Draft", "Draft"
    SUBMITTED = "Submitted", "Submitted"
    INTAKE = "Intake review", "Intake review"
    INCOMPLETE = "Incomplete", "Incomplete"
    ASSESSMENT = "Assessment in progress", "Assessment in progress"
    INFORMATION = "Additional information required", "Additional information required"
    SPECIALIST = "Specialist review", "Specialist review"
    FINAL = "Final decision pending", "Final decision pending"
    CONDITIONAL = "Conditionally approved", "Conditionally approved"
    APPROVED = "Approved", "Approved"
    RESTRICTED = "Restricted", "Restricted"
    REJECTED = "Rejected", "Rejected"
    WITHDRAWN = "Withdrawn", "Withdrawn"
    SUSPENDED = "Suspended", "Suspended"
    REASSESSMENT = "Reassessment required", "Reassessment required"
    RENEWAL = "Renewal required", "Renewal required"


class InsuranceApplication(TimeStampedModel):
    class Pathway(models.TextChoices):
        INSTITUTION = "institution", "Institution"
        PROFESSIONAL = "professional", "Professional"

    applicant = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_applications")
    pathway = models.CharField(max_length=20, choices=Pathway.choices)
    institution = models.OneToOneField(
        InsuranceInstitutionProfile, on_delete=models.PROTECT, null=True, blank=True, related_name="application",
    )
    reference = models.CharField(max_length=32, unique=True, null=True, blank=True, editable=False)
    values = models.JSONField(default=dict, blank=True)
    documents = models.JSONField(default=dict, blank=True)
    personnel = models.JSONField(default=list, blank=True)
    declarations = models.JSONField(default=list, blank=True)
    completed_steps = models.JSONField(default=list, blank=True)
    current_step = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=40, choices=InsuranceApplicationStatus.choices, default=InsuranceApplicationStatus.DRAFT, db_index=True)
    status_history = models.JSONField(default=list, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["applicant", "pathway"], name="unique_insurance_applicant_pathway")]

class InsuranceProfession(models.TextChoices):
    LOSS_ADJUSTER = "Loss adjuster", "Loss adjuster"
    RISK_SURVEYOR = "Risk surveyor", "Risk surveyor"
    ACTUARY = "Actuary", "Actuary"
    RISK_ENGINEER = "Insurance risk engineer", "Insurance risk engineer"
    LEGAL_ADVISER = "Insurance legal adviser", "Insurance legal adviser"
    CLAIMS_SPECIALIST = "Insurance claims specialist", "Insurance claims specialist"
    TECHNICAL_CONSULTANT = "Insurance technical consultant", "Insurance technical consultant"
    VALUATION_SPECIALIST = "Insurance valuation specialist", "Insurance valuation specialist"
    OTHER = "Other authorised insurance professional", "Other authorised insurance professional"


class InsuranceRole(models.TextChoices):
    ADMIN = "Institutional Administrator", "Institutional Administrator"
    EXECUTIVE = "Executive Management", "Executive Management"
    RELATIONSHIP = "Insurance Relationship Manager", "Insurance Relationship Manager"
    BROKER = "Insurance Broker", "Insurance Broker"
    AGENT = "Insurance Agent", "Insurance Agent"
    UNDERWRITER = "Underwriter", "Underwriter"
    SENIOR_UNDERWRITER = "Senior Underwriter", "Senior Underwriter"
    ACTUARIAL = "Actuarial Analyst", "Actuarial Analyst"
    SURVEYOR = "Risk Surveyor", "Risk Surveyor"
    POLICY_ADMIN = "Policy Administrator", "Policy Administrator"
    CLAIMS = "Claims Officer", "Claims Officer"
    LOSS_ADJUSTER = "Loss Adjuster", "Loss Adjuster"
    CLAIMS_APPROVER = "Claims Approver", "Claims Approver"
    REINSURANCE = "Reinsurance Manager", "Reinsurance Manager"
    FINANCE = "Insurance Finance Officer", "Insurance Finance Officer"
    COMPLIANCE = "Institutional Compliance Officer", "Institutional Compliance Officer"
    PORTFOLIO_RISK = "Portfolio Risk Manager", "Portfolio Risk Manager"
    LEGAL = "Legal Officer", "Legal Officer"
    AUDITOR = "Internal Auditor", "Internal Auditor"


class InsuranceProfessionalProfile(TimeStampedModel):
    """Independent person applicant profile; N8's listed default."""
    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        SUBMITTED = "Submitted", "Submitted"
        UNDER_REVIEW = "Under review", "Under review"
        APPROVED = "Approved", "Approved"
        RESTRICTED = "Restricted", "Restricted"
        SUSPENDED = "Suspended", "Suspended"
        REJECTED = "Rejected", "Rejected"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_professional_profile")
    profession = models.CharField(max_length=60, choices=InsuranceProfession.choices)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.DRAFT, db_index=True)


class InsuranceApplicationDocument(TimeStampedModel):
    class Status(models.TextChoices):
        UPLOADED = "Uploaded", "Uploaded"
        SUBMITTED = "Submitted", "Submitted"
        PENDING = "Verification pending", "Verification pending"
        UNDER_REVIEW = "Under review", "Under review"
        VERIFIED = "Verified", "Verified"
        MORE_INFO = "Additional information required", "Additional information required"
        DISCREPANCY = "Discrepancy identified", "Discrepancy identified"
        REJECTED = "Rejected", "Rejected"
        EXPIRED = "Expired", "Expired"
        REPLACEMENT = "Replacement required", "Replacement required"
        SUPERSEDED = "Superseded", "Superseded"
        NOT_APPLICABLE = "Not applicable", "Not applicable"

    application = models.ForeignKey(InsuranceApplication, on_delete=models.CASCADE, related_name="document_versions")
    document_name = models.CharField(max_length=200)
    version = models.PositiveIntegerField()
    file = models.FileField(upload_to="insurance/applications/%Y/%m/")
    file_size = models.PositiveIntegerField()
    mime_type = models.CharField(max_length=120)
    sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=40, choices=Status.choices, default=Status.UPLOADED, db_index=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["application", "document_name", "version"], name="unique_insurance_document_version")]


class InsuranceInstitutionMember(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        ACTIVE = "Active", "Active"
        SUSPENDED = "Suspended", "Suspended"
        REVOKED = "Revoked", "Revoked"

    institution = models.ForeignKey(InsuranceInstitutionProfile, on_delete=models.CASCADE, related_name="members")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_memberships")
    role = models.CharField(max_length=60, choices=InsuranceRole.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    appointment_evidence = models.JSONField(default=list, blank=True)
    authority_limit = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    authority_expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["institution", "user"], name="unique_insurance_institution_member")]


class InsuranceInvitation(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "Pending", "Pending"
        ACCEPTED = "Accepted", "Accepted"
        REVOKED = "Revoked", "Revoked"
        EXPIRED = "Expired", "Expired"

    institution = models.ForeignKey(InsuranceInstitutionProfile, on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    role = models.CharField(max_length=60, choices=InsuranceRole.choices)
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_invitations_sent")
    accepted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="insurance_invitations_accepted")


class InsuranceAuthorityProposal(TimeStampedModel):
    institution = models.ForeignKey(InsuranceInstitutionProfile, on_delete=models.CASCADE, related_name="authority_proposals")
    recipient = models.ForeignKey(InsuranceInstitutionMember, on_delete=models.CASCADE, related_name="authority_proposals")
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    expires_at = models.DateTimeField()
    reason = models.TextField()
    status = models.CharField(max_length=20, default="Pending", db_index=True)
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_authority_proposals")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="insurance_authority_decisions")


class InsuranceOpportunity(TimeStampedModel):
    class Status(models.TextChoices):
        OPEN = "Open", "Open"
        QUOTED = "Quoted", "Quoted"
        BOUND = "Bound", "Bound"
        DECLINED = "Declined", "Declined"
        CLOSED = "Closed", "Closed"

    transaction_reference = models.CharField(max_length=120, unique=True)
    source_event_id = models.CharField(max_length=120, unique=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN, db_index=True)
    invited_institutions = models.ManyToManyField(InsuranceInstitutionProfile, blank=True, related_name="opportunities")


class InsuranceQuote(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        SUBMITTED = "Submitted", "Submitted"
        ACCEPTED = "Accepted", "Accepted"
        DECLINED = "Declined", "Declined"
        EXPIRED = "Expired", "Expired"

    opportunity = models.ForeignKey(InsuranceOpportunity, on_delete=models.CASCADE, related_name="quotes")
    institution = models.ForeignKey(InsuranceInstitutionProfile, on_delete=models.PROTECT, related_name="quotes")
    currency = models.CharField(max_length=3, choices=[("USD", "USD"), ("NGN", "NGN")])
    premium = models.DecimalField(max_digits=18, decimal_places=2)
    limit = models.DecimalField(max_digits=18, decimal_places=2)
    deductible = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    terms = models.JSONField(default=dict, blank=True)
    valid_until = models.DateField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_quotes_created")


class InsurancePolicy(TimeStampedModel):
    class Status(models.TextChoices):
        ISSUED = "Issued", "Issued"
        ACTIVE = "Active", "Active"
        SUSPENDED = "Suspended", "Suspended"
        CANCELLED = "Cancelled", "Cancelled"
        EXPIRED = "Expired", "Expired"

    quote = models.OneToOneField(InsuranceQuote, on_delete=models.PROTECT, related_name="policy")
    policy_number = models.CharField(max_length=80, unique=True)
    currency = models.CharField(max_length=3, choices=[("USD", "USD"), ("NGN", "NGN")])
    premium = models.DecimalField(max_digits=18, decimal_places=2)
    limit = models.DecimalField(max_digits=18, decimal_places=2)
    starts_on = models.DateField()
    ends_on = models.DateField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ISSUED, db_index=True)
    details = models.JSONField(default=dict, blank=True)


class InsuranceClaim(TimeStampedModel):
    class Status(models.TextChoices):
        NOTIFIED = "Notified", "Notified"
        ASSESSING = "Assessing", "Assessing"
        INFORMATION = "Information required", "Information required"
        APPROVED = "Approved", "Approved"
        DECLINED = "Declined", "Declined"
        SETTLED = "Settled", "Settled"

    policy = models.ForeignKey(InsurancePolicy, on_delete=models.PROTECT, related_name="claims")
    reference = models.CharField(max_length=80, unique=True)
    amount_claimed = models.DecimalField(max_digits=18, decimal_places=2)
    amount_approved = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, choices=[("USD", "USD"), ("NGN", "NGN")])
    incident = models.JSONField(default=dict)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.NOTIFIED, db_index=True)
    reserve = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    assigned_adjuster = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="insurance_claims_assigned")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_claims_created")


class InsuranceComplianceCase(TimeStampedModel):
    application = models.OneToOneField(InsuranceApplication, on_delete=models.PROTECT, related_name="compliance_case")
    assigned_reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="insurance_cases_assigned")
    status = models.CharField(max_length=40, default="Intake review", db_index=True)
    risk_rating = models.CharField(max_length=20, default="Unrated")
    conflicts = models.JSONField(default=list, blank=True)
    evidence_reviews = models.JSONField(default=list, blank=True)
    assessments = models.JSONField(default=list, blank=True)
    requests = models.JSONField(default=list, blank=True)
    decision = models.JSONField(default=dict, blank=True)
    audit = models.JSONField(default=list, blank=True)


class InsuranceReviewerAppointment(TimeStampedModel):
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_reviewer_appointments")
    role = models.CharField(max_length=60)
    status = models.CharField(max_length=20, default="Active", db_index=True)
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_reviewer_appointments_created")
    scope_all_cases = models.BooleanField(default=False)
    case_ids = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["reviewer", "role"], name="unique_insurance_reviewer_role")]


class InsuranceAuditEvent(TimeStampedModel):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_audit_events")
    institution = models.ForeignKey(InsuranceInstitutionProfile, on_delete=models.PROTECT, null=True, blank=True, related_name="audit_events")
    record_type = models.CharField(max_length=80)
    record_id = models.CharField(max_length=80)
    action = models.CharField(max_length=100)
    detail = models.JSONField(default=dict, blank=True)


class InsuranceReinsurancePlacement(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "Draft", "Draft"
        SUBMITTED = "Submitted", "Submitted"
        ACCEPTED = "Accepted", "Accepted"
        DECLINED = "Declined", "Declined"
        EXPIRED = "Expired", "Expired"

    policy = models.ForeignKey(InsurancePolicy, on_delete=models.PROTECT, related_name="reinsurance_placements")
    reinsurer = models.ForeignKey(InsuranceInstitutionProfile, on_delete=models.PROTECT, related_name="reinsurance_placements")
    treaty_reference = models.CharField(max_length=100)
    share_percent = models.DecimalField(max_digits=7, decimal_places=4)
    ceded_limit = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, choices=[("USD", "USD"), ("NGN", "NGN")])
    terms = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_reinsurance_placements")


class InsurancePremiumRecord(TimeStampedModel):
    class Kind(models.TextChoices):
        DUE = "Due", "Due"
        RECEIVED = "Received", "Received"
        REFUNDED = "Refunded", "Refunded"

    policy = models.ForeignKey(InsurancePolicy, on_delete=models.PROTECT, related_name="premium_records")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, choices=[("USD", "USD"), ("NGN", "NGN")])
    reference = models.CharField(max_length=120)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_premium_records")


class InsurancePolicyEndorsement(TimeStampedModel):
    policy = models.ForeignKey(InsurancePolicy, on_delete=models.PROTECT, related_name="endorsements")
    reference = models.CharField(max_length=100, unique=True)
    changes = models.JSONField(default=dict)
    effective_on = models.DateField()
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_endorsements_approved")


class InsuranceClaimPayment(TimeStampedModel):
    claim = models.ForeignKey(InsuranceClaim, on_delete=models.PROTECT, related_name="payments")
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=3, choices=[("USD", "USD"), ("NGN", "NGN")])
    reference = models.CharField(max_length=120, unique=True)
    paid_at = models.DateTimeField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_claim_payments")


class InsurancePortfolioSnapshot(TimeStampedModel):
    institution = models.ForeignKey(InsuranceInstitutionProfile, on_delete=models.PROTECT, related_name="portfolio_snapshots")
    as_of = models.DateField(db_index=True)
    currency = models.CharField(max_length=3, choices=[("USD", "USD"), ("NGN", "NGN")])
    in_force_limit = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    gross_premium = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    claims_incurred = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    open_reserve = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    exposure_by_class = models.JSONField(default=dict, blank=True)
    exposure_by_country = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["institution", "as_of", "currency"], name="unique_insurance_portfolio_snapshot")]


class InsuranceComplianceAppeal(TimeStampedModel):
    application = models.ForeignKey(InsuranceApplication, on_delete=models.PROTECT, related_name="appeals")
    appellant = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_appeals")
    reason = models.TextField()
    evidence = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=30, default="Submitted", db_index=True)
    outcome = models.JSONField(default=dict, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="insurance_appeals_decided")


class InsuranceMonitoringEvent(TimeStampedModel):
    institution = models.ForeignKey(InsuranceInstitutionProfile, on_delete=models.PROTECT, related_name="monitoring_events")
    category = models.CharField(max_length=80)
    severity = models.CharField(max_length=20, default="Info")
    detail = models.JSONField(default=dict, blank=True)
    source_reference = models.CharField(max_length=120, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_monitoring_events")


class InsuranceRuleVersion(TimeStampedModel):
    key = models.CharField(max_length=100, unique=True)
    version = models.PositiveIntegerField()
    rules = models.JSONField(default=dict)
    effective_at = models.DateTimeField()
    retired_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="insurance_rule_versions")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["key", "version"], name="unique_insurance_rule_version")]
