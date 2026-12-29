import secrets
from pathlib import Path

from django.conf import settings
from django.core.validators import FileExtensionValidator
from django.db import models
from django.utils import timezone

from common.models import TimeStampedModel


def generate_application_reference():
    """Mirrors the organisation's BLD-ORG- id, so both read alike in support."""
    return f"BLD-APP-{timezone.now().year}-{secrets.token_hex(4).upper()}"


class ApplicationStatus(models.TextChoices):
    DRAFT = "draft", "Draft"
    UNDER_REVIEW = "under_review", "Under review"
    ACTION_REQUIRED = "action_required", "Action required"
    CONDITIONALLY_APPROVED = "conditionally_approved", "Conditionally approved"
    VERIFIED = "verified", "Verified"
    REJECTED = "rejected", "Rejected"


REQUIRED_DOCUMENTS = (
    ("certificate_of_incorporation", "Certificate of Incorporation"),
    ("cac_status_report", "CAC Status Report / Company Information"),
    ("tin_evidence", "TIN Evidence"),
    ("company_profile", "Company Profile"),
    ("mining_sector_registrations", "Relevant Mining Sector Registrations"),
    ("key_personnel_cvs", "Key Personnel CVs"),
    ("professional_licences", "Professional Licences"),
    ("professional_memberships", "Professional Memberships"),
    ("technical_qualifications", "Technical Qualifications"),
    ("relevant_certifications", "Relevant Certifications"),
    ("inspection_procedures", "Inspection Procedures"),
    ("quality_assurance_procedure", "Quality Assurance Procedure"),
    ("compliance_procedures", "Compliance Procedures"),
    ("conflict_of_interest_policy", "Conflict of Interest Policy"),
    ("code_of_conduct", "Code of Conduct"),
)


class Sector(models.TextChoices):
    """The compliance dashboards a partner can apply to work in."""
    MINING = "mining", "Mining"
    PROCESSING = "processing", "Processing"
    EXPORT = "export", "Export"
    QUALITY = "quality", "Quality & Control"
    WAREHOUSING = "warehousing", "Warehousing"
    LOGISTICS = "logistics", "Logistics"
    MARKETPLACE = "marketplace", "Marketplace"
    FINANCE = "finance", "Finance"
    INSURANCE = "insurance", "Insurance"
    MANUFACTURING = "manufacturing", "Manufacturing"


class ComplianceApplication(TimeStampedModel):
    # A UUID is unusable over the phone or in an email subject; this is the
    # reference an applicant and a reviewer actually quote to each other.
    reference = models.CharField(max_length=32, unique=True, null=True, blank=True, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="created_compliance_applications")
    organisation = models.OneToOneField(
        "organisations.Organisation", on_delete=models.CASCADE, related_name="compliance_application"
    )
    status = models.CharField(max_length=30, choices=ApplicationStatus.choices, default=ApplicationStatus.DRAFT, db_index=True)
    # Which sector the partner applied to work in, chosen at the start of
    # onboarding. Beldium's vetting desk sorts its queue by it. Blank on
    # applications filed before it was recorded.
    sector = models.CharField(max_length=20, choices=Sector.choices, blank=True, db_index=True)
    organisation_profile = models.JSONField(default=dict, blank=True)
    representative = models.JSONField(default=dict, blank=True)
    services = models.JSONField(default=dict, blank=True)
    professional_capability = models.JSONField(default=dict, blank=True)
    inspection_capability = models.JSONField(default=dict, blank=True)
    conflict_declaration = models.JSONField(default=dict, blank=True)
    declaration = models.JSONField(default=dict, blank=True)
    # Quality & Control applications answer a different set of sections; see
    # compliance/quality_sections.py. Empty for every other sector.
    quality_profile = models.JSONField(default=dict, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="reviewed_compliance_applications",
    )
    review_notes = models.TextField(blank=True)
    conditional_requirements = models.TextField(blank=True)

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = generate_application_reference()
        return super().save(*args, **kwargs)


class Personnel(TimeStampedModel):
    application = models.ForeignKey(ComplianceApplication, on_delete=models.CASCADE, related_name="personnel")
    full_name = models.CharField(max_length=200)
    role = models.CharField(max_length=150)
    discipline = models.CharField(max_length=150, blank=True)
    qualification = models.CharField(max_length=200, blank=True)
    years_experience = models.PositiveSmallIntegerField(default=0)
    registration_number = models.CharField(max_length=150, blank=True)
    cv = models.FileField(upload_to="compliance/personnel/cv/%Y/%m/", blank=True, validators=[FileExtensionValidator(["pdf", "doc", "docx"])])
    certificate = models.FileField(upload_to="compliance/personnel/certificates/%Y/%m/", blank=True, validators=[FileExtensionValidator(["pdf", "jpg", "jpeg", "png"])])


class ComplianceDocument(TimeStampedModel):
    due_date = models.DateField(null=True, blank=True)
    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        SUBMITTED = "submitted", "Submitted"
        VERIFIED = "verified", "Verified"
        REJECTED = "rejected", "Rejected"

    application = models.ForeignKey(ComplianceApplication, on_delete=models.CASCADE, related_name="documents")
    document_type = models.CharField(max_length=100, db_index=True)
    title = models.CharField(max_length=200)
    file = models.FileField(
        upload_to="compliance/documents/%Y/%m/", blank=True,
        validators=[FileExtensionValidator(["pdf", "doc", "docx", "jpg", "jpeg", "png"])],
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SUBMITTED, db_index=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="requested_compliance_documents")
    request_message = models.TextField(blank=True)
    review_notes = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="reviewed_compliance_documents")
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["application", "document_type"], name="unique_application_document_type")]

    @property
    def original_name(self):
        return Path(self.file.name).name if self.file else ""


class PendingDocumentUpload(TimeStampedModel):
    """One file the browser is sending straight to storage (QC-02).

    The API hands out a short-lived, single-key upload form, the browser
    sends the file to S3, and only when the API has checked the stored bytes
    does the file become the application's document. Until then nothing on
    the application changes, so a failed or abandoned upload loses nothing.
    """

    application = models.ForeignKey(ComplianceApplication, on_delete=models.CASCADE, related_name="pending_uploads")
    document_type = models.CharField(max_length=100)
    # The storage key the upload form is locked to. Becomes the document's
    # file name, so it fits ComplianceDocument.file's 100 characters.
    key = models.CharField(max_length=100, unique=True)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120)
    size = models.PositiveIntegerField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    document = models.ForeignKey(ComplianceDocument, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        indexes = [models.Index(fields=["completed_at", "expires_at"])]


class ApplicationMessage(TimeStampedModel):
    application = models.ForeignKey(ComplianceApplication, on_delete=models.CASCADE, related_name="messages")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="compliance_messages")
    body = models.TextField()
    is_internal = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]


class MessageReadReceipt(TimeStampedModel):
    message = models.ForeignKey(ApplicationMessage, on_delete=models.CASCADE, related_name="read_receipts")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["message", "user"], name="unique_message_reader")]


class ApprovalCondition(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending evidence"
        SUBMITTED = "submitted", "Evidence submitted"
        REJECTED = "rejected", "Evidence rejected"
        CLEARED = "cleared", "Cleared"

    application = models.ForeignKey(ComplianceApplication, on_delete=models.CASCADE, related_name="conditions")
    title = models.CharField(max_length=200)
    description = models.TextField()
    due_date = models.DateField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="issued_approval_conditions")

    class Meta:
        ordering = ["due_date", "created_at"]


class ConditionEvidence(TimeStampedModel):
    condition = models.ForeignKey(ApprovalCondition, on_delete=models.CASCADE, related_name="evidence")
    file = models.FileField(upload_to="compliance/conditions/%Y/%m/", validators=[FileExtensionValidator(["pdf", "doc", "docx", "jpg", "jpeg", "png"])])
    notes = models.TextField(blank=True)
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="submitted_condition_evidence")
    status = models.CharField(max_length=20, choices=[("submitted", "Submitted"), ("verified", "Verified"), ("rejected", "Rejected")], default="submitted")
    review_notes = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="reviewed_condition_evidence")
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
