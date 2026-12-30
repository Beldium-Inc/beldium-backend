from django.utils import timezone
from collections import OrderedDict
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timedelta
from pathlib import Path
import json
import re
import secrets
import hashlib

from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, IsAdminUser
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.views import APIView
from rest_framework import status
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
from drf_spectacular.utils import extend_schema
from django.conf import settings
from django.core.files.storage import default_storage
from django.core.mail import send_mail
from django.db import IntegrityError, transaction, models
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils.text import get_valid_filename

from finance.models import (
    Invoice, InvoiceStatus, Payment, FinanceInstitution, FinanceInstitutionApplication,
    FinanceInstitutionClassification, FinanceInstitutionStatus, FinanceEvidenceDocument,
    FinanceEvidenceStatus,
    FinanceComplianceCase,
    PendingFinanceEvidenceUpload,
    FinanceInstitutionMember,
    FinanceInstitutionRole,
    FinanceInstitutionInvitation,
    FinanceMembershipRequest,
    FinanceAuthorityProposal,
    FinanceProduct,
    FinanceSectorEvent,
    FinanceTransaction,
    FinanceTransactionCost,
    FinanceSupplyAllocation,
    FinanceTransactionApplication,
    FinanceAssessment,
    FinanceOffer,
    FinanceCommitteeVote,
    FinanceFacility,
    FinanceDisbursement,
    FinanceCollateral,
    FinanceInsuranceCover,
    FinanceSettlementRecord,
    FinanceAuditEvent,
    FinanceNotification,
    FinanceReviewerAppointment,
    FinanceReviewerRole,
    FinanceCaseConflict,
    FinanceCaseEvidenceReview,
    FinanceCaseAssessment,
    FinanceCaseRequest,
    FinanceCaseCondition,
    FinanceEligibilityRecord,
)
from organisations.models import Organisation
from finance.permissions import IsFinanceParticipant, can_write_for_seller, party_organisation_ids
from finance.serializers import InvoiceSerializer, PaymentSerializer
from organisations.access import is_regulator as _is_regulator


FINANCE_STEPS = [
    ("Authorised representative", {"fullName", "title", "department", "email", "phone", "residence", "relationship", "authorityRef", "authority"}),
    ("Institutional identity", {"legalName", "classification", "registration", "country", "established", "registeredOffice", "hq", "jurisdictions", "officialEmail", "institutionPhone", "profile"}),
    ("Regulatory and legal information", {"regulator", "licenceCategory", "licenceRef", "permitted", "restrictions", "legalEstablishment"}),
    ("Governance and ownership", {"governancePolicy", "ownership", "creditCommittee", "delegation", "conflict"}),
    ("Financial capacity", {"availableCapital", "committed", "singleExposure", "borrowerExposure", "countryLimits", "sources", "currency", "trackRecord"}),
    ("Financing mandate", {"financingSectors", "minerals", "mandateCountries", "instruments", "minSize", "maxSize", "tenor", "pricing", "security", "insurance", "borrowerClass"}),
    ("Risk and compliance framework", {"aml", "dueDiligence", "creditRisk", "es", "securityPolicy", "disputes", "continuity"}),
    ("Supporting documentation", set()),
    ("Institutional personnel", set()),
    ("Review and submission", {"declaration"}),
]
OPTIONAL_FINANCE_FIELDS = {
    "tradingName", "website", "parent", "professionalID", "licenceIssue", "licenceExpiry", "tax", "assets", "adequacy",
}
FINANCE_IDENTITY_FIELDS = {"legalName", "registration", "country", "classification"}
FINANCE_CATALOGUE_PATH = Path(__file__).resolve().parent / "data" / "evidence_catalogue_v1.json"


def finance_catalogue():
    with FINANCE_CATALOGUE_PATH.open(encoding="utf-8") as source:
        return json.load(source)


def _normalise(value):
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _parse_optional_date(value, field):
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ValidationError({field: "Enter a valid ISO date."})


def _finance_application_payload(application):
    return {
        "id": str(application.id), "reference": application.reference, "status": application.status,
        "data": application.data, "completed": application.completed_steps,
        "step": application.current_step, "submitted": application.submitted_at,
        "institution": ({
            "id": str(application.institution.organisation_id),
            "organisationId": str(application.institution.organisation_id),
            "financeInstitutionId": str(application.institution_id),
            "name": application.institution.organisation.name,
            "classification": application.institution.classification,
            "status": application.institution.status,
            "declaredCapital": str(application.institution.declared_capital) if application.institution.declared_capital is not None else None,
            "approvedCapital": str(application.institution.approved_capital) if application.institution.approved_capital is not None else None,
        } if application.institution_id else None),
    }


class FinanceEvidenceRequirementsView(APIView):
    """Return the versioned, authoritative finance evidence catalogue."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        catalogue = finance_catalogue()
        kind = request.query_params.get("kind", "Institution")
        classification = request.query_params.get("classification", "")
        if kind not in catalogue["catalog"]:
            raise ValidationError({"kind": "Choose Institution, Professional, Membership or Staff."})
        if not classification:
            return Response({"schemaVersion": catalogue["schemaVersion"], "policyStatus": catalogue["policyStatus"], "kind": kind, "classifications": list(catalogue["catalog"][kind])})
        requirements = catalogue["catalog"][kind].get(classification)
        if requirements is None:
            raise ValidationError({"classification": "Unknown classification for this subject kind."})
        return Response({"schemaVersion": catalogue["schemaVersion"], "policyStatus": catalogue["policyStatus"], "kind": kind, "classification": classification, "requirements": requirements})


class FinanceApplicationView(APIView):
    """Applicant-owned ten-step finance institution application."""
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def get_application(self, request, create=False):
        application = FinanceInstitutionApplication.objects.filter(applicant=request.user).select_related(
            "institution", "institution__organisation",
        ).first()
        if application or not create:
            return application
        application, _ = FinanceInstitutionApplication.objects.get_or_create(applicant=request.user)
        return application

    def get(self, request):
        application = self.get_application(request, create=True)
        return Response(_finance_application_payload(application))

    @transaction.atomic
    def patch(self, request):
        application = self.get_application(request, create=True)
        application = FinanceInstitutionApplication.objects.select_for_update().get(pk=application.pk)
        if application.status != FinanceInstitutionStatus.DRAFT:
            raise ValidationError({"status": "A submitted finance application cannot be edited."})
        try:
            step = int(request.data.get("step"))
        except (TypeError, ValueError):
            raise ValidationError({"step": "Provide a step number from 1 to 10."})
        if step < 1 or step > len(FINANCE_STEPS):
            raise ValidationError({"step": "Provide a step number from 1 to 10."})
        index = step - 1
        if index > 0 and FINANCE_STEPS[index - 1][0] not in application.completed_steps:
            raise ValidationError({"step": "Complete the previous step before opening this one."})
        data = request.data.get("data")
        if not isinstance(data, dict):
            raise ValidationError({"data": "Provide the step data as an object."})
        if index != 1:
            changed_identity = [
                key for key in FINANCE_IDENTITY_FIELDS
                if key in data and _normalise(data[key]) != _normalise(application.data.get(key))
            ]
            if changed_identity:
                raise ValidationError({key: "Institution identity can only be changed in step 2; later steps cannot replace it." for key in changed_identity})
        combined = {**application.data, **data}
        for collection in ("licences", "governance", "personnel"):
            if collection in request.data:
                combined[collection] = request.data[collection]
        required = FINANCE_STEPS[index][1]
        missing = sorted(key for key in required if combined.get(key) in (None, "", False))
        missing = [key for key in missing if not (key == "authority" and combined.get(key) is True)]
        if missing:
            raise ValidationError({"fields": {key: "This field is required." for key in missing}})
        if index == 0:
            if not request.user.email_verified_at or _normalise(combined.get("email")) != _normalise(request.user.email):
                raise ValidationError({"email": "Use the signed-in user's verified email address."})
            if combined.get("authority") is not True:
                raise ValidationError({"authority": "Confirm that you are authorised to initiate registration."})
        if index == 1:
            if combined.get("classification") not in FinanceInstitutionClassification.values:
                raise ValidationError({"classification": "Choose a supported institution classification."})
            _parse_optional_date(combined.get("established"), "established")
            country = _normalise(combined.get("country"))
            legal_name = _normalise(combined.get("legalName"))
            registration = _normalise(combined.get("registration"))
            existing = FinanceInstitution.objects.filter(organisation__organisation_type="financing_institution").select_related("organisation")
            for profile in existing:
                org = profile.organisation
                if _normalise(org.country) == country and (
                    (legal_name and _normalise(org.name) == legal_name)
                    or (registration and _normalise(org.registration_number) == registration)
                ):
                    raise ValidationError({"institution": "This institution is already registered. Ask its administrator to invite you instead."})
        if index == 5:
            try:
                minimum = Decimal(str(combined.get("minSize")))
                maximum = Decimal(str(combined.get("maxSize")))
                if minimum < 0 or maximum < minimum:
                    raise ValidationError({"maxSize": "Maximum transaction size must be at least the minimum."})
                if Decimal(str(combined.get("tenor"))) <= 0:
                    raise ValidationError({"tenor": "Maximum tenor must be above zero."})
            except (TypeError, ValueError, ArithmeticError):
                raise ValidationError({"minSize": "Provide valid transaction sizes and tenor."})
        if index == 4 and combined.get("currency") not in {"USD", "NGN", "EUR", "GBP", "ZMW", "GHS"}:
            raise ValidationError({"currency": "Choose USD, NGN, EUR, GBP, ZMW or GHS."})
        if index == 2:
            issue = _parse_optional_date(combined.get("licenceIssue"), "licenceIssue")
            expiry = _parse_optional_date(combined.get("licenceExpiry"), "licenceExpiry")
            if issue and expiry and expiry < issue:
                raise ValidationError({"licenceExpiry": "Expiry date cannot be before the issue date."})
            licences = combined.get("licences", [])
            if not isinstance(licences, list) or any(
                not isinstance(item, dict) or not str(item.get("authority", "")).strip() or not str(item.get("reference", "")).strip()
                for item in licences
            ):
                raise ValidationError({"licences": "Additional authorisations need an authority and reference."})
        if index == 3:
            governance = combined.get("governance", [])
            if not isinstance(governance, list) or any(
                not isinstance(item, dict) or not all(str(item.get(key, "")).strip() for key in ("name", "type", "reference"))
                or item.get("type") not in {"Director", "Executive", "Owner", "Authorised signatory"}
                for item in governance
            ):
                raise ValidationError({"governance": "Governance records need a name, supported type and reference."})
        if index == 8:
            personnel = combined.get("personnel", [])
            if not isinstance(personnel, list):
                raise ValidationError({"personnel": "Personnel must be a list."})
            for person in personnel:
                if not isinstance(person, dict) or not all(str(person.get(key, "")).strip() for key in ("name", "email", "position", "role")):
                    raise ValidationError({"personnel": "Each proposed person needs a name, email, position and role."})
                if person["role"] not in FinanceInstitutionRole.values:
                    raise ValidationError({"personnel": "Choose a supported finance institution role."})
                if person.get("limit") not in (None, ""):
                    try:
                        if Decimal(str(person["limit"])) < 0:
                            raise ValidationError({"personnel": "Proposed authority cannot be negative."})
                    except (TypeError, ValueError, ArithmeticError):
                        raise ValidationError({"personnel": "Proposed authority must be a valid amount."})
        if index == 9 and combined.get("declaration") is not True:
            raise ValidationError({"declaration": "The declaration must be accepted before submission."})
        application.data = combined
        if index == 7:
            if self._missing_evidence(application, combined.get("classification")):
                raise ValidationError({"evidence": "Upload every required evidence item before completing this step."})
        if FINANCE_STEPS[index][0] not in application.completed_steps:
            application.completed_steps = [*application.completed_steps, FINANCE_STEPS[index][0]]
        application.current_step = min(index + 1, len(FINANCE_STEPS) - 1)
        if index == 9:
            application.save(update_fields=["data", "completed_steps", "current_step", "updated_at"])
            self._submit(application, request.user)
        else:
            application.save(update_fields=["data", "completed_steps", "current_step", "updated_at"])
        application = FinanceInstitutionApplication.objects.select_related("institution", "institution__organisation").get(pk=application.pk)
        return Response(_finance_application_payload(application))

    @staticmethod
    def _missing_evidence(application, classification):
        requirements = finance_catalogue()["catalog"]["Institution"].get(classification, [])
        for requirement in requirements:
            if requirement.get("required"):
                latest = application.evidence_documents.filter(requirement_id=requirement["id"]).order_by("-version").first()
                if not latest or latest.status in {FinanceEvidenceStatus.MISSING, FinanceEvidenceStatus.REJECTED, FinanceEvidenceStatus.EXPIRED, FinanceEvidenceStatus.REPLACEMENT_REQUIRED}:
                    return True
                if latest.expiry_date and latest.expiry_date < date.today():
                    return True
        return False

    @transaction.atomic
    def _submit(self, application, actor):
        application = FinanceInstitutionApplication.objects.select_for_update().get(pk=application.pk)
        if application.status != FinanceInstitutionStatus.DRAFT:
            raise ValidationError({"status": "This application has already been submitted."})
        if len(application.completed_steps) < 9:
            raise ValidationError({"steps": "Complete the first nine steps before submitting."})
        classification = application.data.get("classification")
        if self._missing_evidence(application, classification):
            raise ValidationError({"evidence": "Required evidence is missing, expired or needs replacement."})
        if FinanceInstitutionMember.objects.filter(user=actor).exists():
            raise ValidationError({"membership": "A person can hold a finance institution membership in only one institution."})
        d = application.data
        org = Organisation.objects.create(
            name=d["legalName"], organisation_type="financing_institution",
            registration_number=d.get("registration", ""), country=d.get("country", ""),
            tax_identifier=d.get("tax", ""), email=d.get("officialEmail", ""),
            phone_number=d.get("institutionPhone", ""), website=d.get("website", ""),
            address=d.get("registeredOffice", ""), verification_status="under_review",
        )
        profile = FinanceInstitution.objects.create(
            organisation=org, classification=classification, status=FinanceInstitutionStatus.SUBMITTED,
            declared_capital=d.get("availableCapital") or None,
        )
        from organisations.models import OrganisationMembership, MembershipRole
        membership = OrganisationMembership.objects.create(
            organisation=org, user=actor, role=MembershipRole.ADMIN, is_active=True,
        )
        FinanceInstitutionMember.objects.create(
            institution=profile, membership=membership, user=actor,
            role=FinanceInstitutionRole.ADMIN, status=FinanceInstitutionMember.Status.APPROVED,
            authority_limit=Decimal("0.00"), authority_currency="USD",
        )
        application.institution = profile
        application.status = FinanceInstitutionStatus.SUBMITTED
        application.submitted_at = timezone.now()
        application.reference = application.reference or f"BLD-FIN-{application.submitted_at.year}-{secrets.token_hex(4).upper()}"
        application.save(update_fields=["institution", "status", "submitted_at", "reference", "data", "completed_steps", "current_step", "updated_at"])
        latest_evidence = []
        for requirement in finance_catalogue()["catalog"]["Institution"].get(classification, []):
            doc = application.evidence_documents.filter(requirement_id=requirement["id"]).order_by("-version").first()
            if doc:
                latest_evidence.append({"requirementId": doc.requirement_id, "version": doc.version, "status": doc.status})
        FinanceComplianceCase.objects.create(
            application=application, institution=profile, name=org.name, classification=classification,
            jurisdiction=d.get("country", ""), proposed_mandate={key: d.get(key) for key in (
                "financingSectors", "minerals", "mandateCountries", "instruments", "minSize", "maxSize", "tenor", "pricing", "security", "insurance", "borrowerClass",
            )}, status=FinanceInstitutionStatus.SUBMITTED, submitted_at=application.submitted_at,
            deadline=(application.submitted_at + timedelta(days=14)).date(), evidence_list=latest_evidence,
            financial_capacity={key: d.get(key) for key in ("assets", "availableCapital", "committed", "singleExposure", "borrowerExposure", "currency")},
        )
        if actor.email:
            finance_url = getattr(settings, "FINANCE_PORTAL_URL", "https://finance.beldium.com").rstrip("/")
            transaction.on_commit(lambda: send_mail(
                "Finance institution application received",
                f"Your application {application.reference} has been submitted for independent review.\n\nOpen the Finance Hub: {finance_url}",
                settings.DEFAULT_FROM_EMAIL, [actor.email], fail_silently=True,
            ))


class FinanceEvidenceView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def _application(self, request):
        return get_object_or_404(FinanceInstitutionApplication, applicant=request.user)

    def get(self, request):
        application = self._application(request)
        rows = []
        requirement_ids = application.evidence_documents.values_list("requirement_id", flat=True).distinct()
        for requirement_id in requirement_ids:
            versions = list(application.evidence_documents.filter(requirement_id=requirement_id).order_by("-version"))
            doc = versions[0]
            current_status = FinanceEvidenceStatus.EXPIRED if doc.expiry_date and doc.expiry_date < date.today() else doc.status
            history = [{"version": old.version, "status": old.status, "fileName": Path(old.file.name).name if old.file else "", "fileSize": old.file_size, "mimeType": old.mime_type, "sha256": old.sha256, "storageKey": old.storage_key, "uploadedAt": old.uploaded_at} for old in versions[1:]]
            rows.append({"id": str(doc.id), "requirementId": doc.requirement_id, "version": doc.version, "name": doc.name, "issuer": doc.issuer, "reference": doc.reference, "issueDate": doc.issue_date, "expiryDate": doc.expiry_date, "applicability": doc.applicability, "notes": doc.notes, "status": current_status, "fileName": Path(doc.file.name).name if doc.file else "", "fileSize": doc.file_size, "mimeType": doc.mime_type, "sha256": doc.sha256, "uploadedAt": doc.uploaded_at, "history": history})
        institution_id = application.institution.organisation_id if application.institution_id else None
        packet = {
            "schemaVersion": "beldium.finance.evidence.v1",
            "policyStatus": finance_catalogue()["policyStatus"], "simulation": True,
            "source": "Beldium Finance Hub", "destination": "Beldium Finance Compliance Hub (future)",
            "subjectKinds": finance_catalogue()["subjectKinds"],
            "recordFields": finance_catalogue()["recordFields"],
            "reviewStates": finance_catalogue()["reviewStates"],
            "reviewKinds": finance_catalogue()["reviewKinds"],
            "applicationId": str(application.id), "institutionId": str(institution_id) if institution_id else None,
            "subjectKind": "Institution", "classification": application.data.get("classification", ""),
            "records": [{
                "id": row["id"], "requirementId": row["requirementId"], "applicationId": str(application.id),
                "institutionId": str(institution_id) if institution_id else None, "subjectUserId": str(application.applicant_id),
                "subjectKind": "Institution", "classification": application.data.get("classification", ""),
                "category": next((r["category"] for r in finance_catalogue()["catalog"]["Institution"].get(application.data.get("classification"), []) if r["id"] == row["requirementId"]), ""),
                "name": row["name"], "issuer": row["issuer"], "reference": row["reference"],
                "issue": row["issueDate"], "expiry": row["expiryDate"], "basis": row["applicability"], "notes": row["notes"],
                "version": row["version"], "status": row["status"], "submitted": row["uploadedAt"],
                "uploaderId": str(application.applicant_id), "fileName": row["fileName"], "fileSize": row["fileSize"],
                "mimeType": row["mimeType"], "sha256": row["sha256"],
                "storageKey": application.evidence_documents.get(id=row["id"]).storage_key,
                "reviewerId": None, "reviewedAt": None, "comments": "", "history": row["history"],
            } for row in rows],
        }
        return Response(packet)

    @transaction.atomic
    def post(self, request):
        application = self._application(request)
        application = FinanceInstitutionApplication.objects.select_for_update().get(pk=application.pk)
        if application.status != FinanceInstitutionStatus.DRAFT:
            raise ValidationError({"status": "Evidence for a submitted application can only be replaced in response to a request or condition."})
        req_id = str(request.data.get("requirementId", ""))
        catalogue = finance_catalogue()["catalog"]["Institution"].get(application.data.get("classification"), [])
        requirement = next((r for r in catalogue if r["id"] == req_id), None)
        if not requirement:
            raise ValidationError({"requirementId": "This requirement is not in the institution's catalogue."})
        uploaded = request.FILES.get("file")
        applicability = request.data.get("applicability", "applicable")
        notes = str(request.data.get("notes", ""))
        if applicability not in {"applicable", "not_applicable"}:
            raise ValidationError({"applicability": "Choose applicable or not_applicable."})
        if applicability == "not_applicable" and not notes.strip():
            raise ValidationError({"notes": "Explain why this requirement does not apply."})
        issue_date = _parse_optional_date(request.data.get("issueDate"), "issueDate")
        expiry_date = _parse_optional_date(request.data.get("expiryDate"), "expiryDate")
        if issue_date and expiry_date and expiry_date < issue_date:
            raise ValidationError({"expiryDate": "Expiry date cannot be before the issue date."})
        if applicability == "applicable" and not uploaded:
            raise ValidationError({"file": "Upload a PDF, JPEG, PNG or WebP file."})
        metadata = {"name": str(request.data.get("name", "")).strip(), "issuer": str(request.data.get("issuer", "")).strip(), "reference": str(request.data.get("reference", "")).strip()}
        if not metadata["name"]:
            raise ValidationError({"name": "Document name is required."})
        if uploaded:
            if uploaded.size < 1 or uploaded.size > 5 * 1024 * 1024:
                raise ValidationError({"file": "File must be between 1 byte and 5 MB."})
            extension = Path(uploaded.name).suffix.lower()
            allowed = {".pdf": {"application/pdf"}, ".jpg": {"image/jpeg"}, ".jpeg": {"image/jpeg"}, ".png": {"image/png"}, ".webp": {"image/webp"}}
            if extension not in allowed:
                raise ValidationError({"file": "Only PDF, JPEG, PNG and WebP files are supported."})
            from common.scanning import inspect_upload, disguised
            inspection = inspect_upload(uploaded)
            if inspection["size"] > 5 * 1024 * 1024 or inspection["sniffed_type"] not in allowed[extension] or disguised(uploaded.name, inspection["sniffed_type"]):
                raise ValidationError({"file": "The file contents do not match the declared PDF, JPEG, PNG or WebP type."})
            if inspection["scan_status"] == "infected":
                raise ValidationError({"file": "The virus scan flagged this file."})
            if inspection["scan_status"] != "clean":
                raise ValidationError({"file": "Evidence uploads are unavailable until the malware scanner is connected."})
            uploaded.seek(0)
        latest = application.evidence_documents.filter(requirement_id=req_id).order_by("-version").first()
        version = latest.version + 1 if latest else 1
        if uploaded:
            inspect = inspection
            file_size, mime_type, sha256 = inspect["size"], inspect["sniffed_type"], inspect["sha256"]
        else:
            file_size, mime_type, sha256 = 0, "", ""
        doc = FinanceEvidenceDocument.objects.create(
            application=application, requirement_id=req_id, version=version,
            name=metadata["name"], issuer=metadata["issuer"], reference=metadata["reference"],
            issue_date=issue_date, expiry_date=expiry_date, applicability=applicability, notes=notes,
            file=uploaded if uploaded else "", file_size=file_size, mime_type=mime_type, sha256=sha256,
            uploaded_by=request.user, status=(FinanceEvidenceStatus.NOT_APPLICABLE if applicability == "not_applicable" else FinanceEvidenceStatus.SUBMITTED),
        )
        if doc.file:
            doc.storage_key = doc.file.name
            doc.save(update_fields=["storage_key", "updated_at"])
        return Response({"id": str(doc.id), "requirementId": req_id, "version": version, "status": doc.status, "fileName": Path(doc.file.name).name if doc.file else "", "fileSize": doc.file_size, "mimeType": doc.mime_type, "sha256": doc.sha256}, status=status.HTTP_201_CREATED)


class FinanceEvidenceDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, document_id):
        document = get_object_or_404(FinanceEvidenceDocument.objects.select_related("application"), pk=document_id)
        if document.application.applicant_id != request.user.id and not (request.user.is_staff or request.user.is_superuser):
            raise PermissionDenied("You cannot access this finance evidence file.")
        if not document.file:
            raise ValidationError({"file": "This record has no file."})
        return FileResponse(document.file.open("rb"), as_attachment=True, filename=Path(document.file.name).name, content_type=document.mime_type or "application/octet-stream")


class FinanceEvidenceUploadStartView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        application = get_object_or_404(FinanceInstitutionApplication, applicant=request.user)
        if application.status != FinanceInstitutionStatus.DRAFT:
            raise ValidationError({"status": "Evidence can only be uploaded while the application is a draft."})
        req_id = str(request.data.get("requirementId", ""))
        requirements = finance_catalogue()["catalog"]["Institution"].get(application.data.get("classification"), [])
        if req_id not in {item["id"] for item in requirements}:
            raise ValidationError({"requirementId": "This requirement is not in the institution's catalogue."})
        filename = Path(str(request.data.get("file_name", ""))).name
        extension = Path(filename).suffix.lower()
        content_type = str(request.data.get("content_type", ""))
        types = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
        if not filename or types.get(extension) != content_type:
            raise ValidationError({"file_name": "Choose a PDF, JPEG, PNG or WebP file with its matching content type."})
        try:
            size = int(request.data.get("size", 0))
        except (TypeError, ValueError):
            size = 0
        if size < 1 or size > 5 * 1024 * 1024:
            raise ValidationError({"size": "File must be between 1 byte and 5 MB."})
        metadata = {key: request.data.get(key, "") for key in (
            "name", "issuer", "reference", "issueDate", "expiryDate", "applicability", "notes",
        )}
        if not str(metadata["name"]).strip():
            raise ValidationError({"name": "Document name is required."})
        if metadata["applicability"] not in ("", "applicable"):
            raise ValidationError({"applicability": "Use the multipart endpoint for a non-applicability explanation."})
        issue_date = _parse_optional_date(metadata.get("issueDate"), "issueDate")
        expiry_date = _parse_optional_date(metadata.get("expiryDate"), "expiryDate")
        if issue_date and expiry_date and expiry_date < issue_date:
            raise ValidationError({"expiryDate": "Expiry date cannot be before the issue date."})
        from compliance import direct_uploads
        if not direct_uploads.enabled():
            return Response({"mode": "server", "message": "Use the multipart evidence endpoint for this environment."})
        key = direct_uploads.build_key(filename)
        pending = PendingFinanceEvidenceUpload.objects.create(
            application=application, requirement_id=req_id, metadata=metadata, key=key,
            original_name=filename, content_type=content_type, size=size, created_by=request.user,
            expires_at=timezone.now() + direct_uploads.UPLOAD_WINDOW,
        )
        form = direct_uploads.presigned_post(key, content_type, 5 * 1024 * 1024)
        return Response({"mode": "direct", "upload_id": str(pending.id), "url": form["url"], "fields": form["fields"], "expires_at": pending.expires_at}, status=201)


class FinanceEvidenceUploadCompleteView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    @transaction.atomic
    def post(self, request, upload_id):
        application = get_object_or_404(FinanceInstitutionApplication, applicant=request.user)
        application = FinanceInstitutionApplication.objects.select_for_update().get(pk=application.pk)
        pending = get_object_or_404(PendingFinanceEvidenceUpload.objects.select_for_update(), pk=upload_id, application=application)
        if pending.created_by_id != request.user.id:
            raise PermissionDenied("This upload was started by another account.")
        if pending.completed_at:
            doc = pending.document
            return Response({"id": str(doc.id), "requirementId": doc.requirement_id, "version": doc.version, "status": doc.status})
        if pending.expires_at <= timezone.now():
            raise ValidationError({"upload": "This upload expired. Start a new upload."})
        if application.status != FinanceInstitutionStatus.DRAFT:
            raise ValidationError({"status": "Evidence can only be attached while the application is a draft."})
        from compliance import direct_uploads
        try:
            inspection = direct_uploads.check_stored_file(pending, 5 * 1024 * 1024)
        except direct_uploads.UploadProblem as problem:
            raise ValidationError({"file": str(problem)})
        if inspection["scan_status"] != "clean":
            direct_uploads.delete_quietly(pending.key)
            raise ValidationError({"file": "Evidence uploads are unavailable until the malware scanner is connected."})
        latest = application.evidence_documents.filter(requirement_id=pending.requirement_id).order_by("-version").first()
        metadata = pending.metadata
        issue_date = _parse_optional_date(metadata.get("issueDate"), "issueDate")
        expiry_date = _parse_optional_date(metadata.get("expiryDate"), "expiryDate")
        doc = FinanceEvidenceDocument.objects.create(
            application=application, requirement_id=pending.requirement_id,
            version=(latest.version + 1 if latest else 1), name=metadata["name"],
            issuer=metadata.get("issuer", ""), reference=metadata.get("reference", ""),
            issue_date=issue_date, expiry_date=expiry_date, applicability="applicable",
            notes=metadata.get("notes", ""), file=pending.key,
            file_size=inspection["size"], mime_type=inspection["sniffed_type"], sha256=inspection["sha256"],
            storage_key=pending.key, uploaded_by=request.user, status=FinanceEvidenceStatus.SUBMITTED,
        )
        pending.completed_at = timezone.now()
        pending.document = doc
        pending.save(update_fields=["completed_at", "document", "updated_at"])
        return Response({"id": str(doc.id), "requirementId": doc.requirement_id, "version": doc.version, "status": doc.status}, status=201)


class FinanceComplianceCaseView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, case_id=None):
        queryset = FinanceComplianceCase.objects.select_related("institution", "institution__organisation", "application")
        if not request.user.is_staff and not request.user.is_superuser:
            appointment = self._appointment(request.user, FinanceReviewerAppointment.Authority.READ)
            if not appointment:
                raise PermissionDenied("Finance compliance access requires an active reviewer appointment.")
            if appointment.scope_all_cases:
                pass
            elif appointment.case_ids:
                queryset = queryset.filter(pk__in=appointment.case_ids)
            else:
                queryset = queryset.filter(assigned_officer=request.user)
        if case_id:
            case = get_object_or_404(queryset, pk=case_id)
            return Response(self.serialize(case))
        return Response([self.serialize(case) for case in queryset.all()])

    @transaction.atomic
    def post(self, request, case_id=None):
        action = request.data.get("action")
        if action == "appoint":
            if not (request.user.is_staff or request.user.is_superuser):
                raise PermissionDenied("Only Beldium staff can appoint finance compliance reviewers.")
            ends_at = self._date_time(request.data.get("endsAt"))
            role, authority = request.data.get("role"), request.data.get("authority", FinanceReviewerAppointment.Authority.READ)
            case_ids = request.data.get("caseIds", [])
            if role not in FinanceReviewerRole.values or authority not in FinanceReviewerAppointment.Authority.values:
                raise ValidationError({"appointment": "Choose a supported reviewer role and authority."})
            if not str(request.data.get("jobTitle", "")).strip() or not isinstance(case_ids, list):
                raise ValidationError({"appointment": "Provide a job title and case id list."})
            appointment = FinanceReviewerAppointment.objects.create(
                user_id=request.data.get("userId"), job_title=str(request.data.get("jobTitle", "")).strip(),
                role=request.data.get("role"), scope_all_cases=bool(request.data.get("scopeAllCases")),
                case_ids=case_ids, authority=authority,
                ends_at=ends_at, appointed_by=request.user,
            )
            return Response({"id": str(appointment.id), "status": appointment.status}, status=201)
        if action == "approve_appointment":
            if not (request.user.is_staff or request.user.is_superuser):
                raise PermissionDenied("Only Beldium staff can approve reviewer appointments.")
            appointment = get_object_or_404(FinanceReviewerAppointment, pk=request.data.get("appointmentId"))
            if appointment.appointed_by_id == request.user.id or appointment.status != FinanceReviewerAppointment.Status.PENDING:
                raise PermissionDenied("A different staff member must approve a pending appointment.")
            appointment.status = FinanceReviewerAppointment.Status.APPROVED
            appointment.approved_by = request.user
            appointment.save(update_fields=["status", "approved_by", "updated_at"])
            return Response({"id": str(appointment.id), "status": appointment.status})
        if not case_id:
            raise ValidationError({"caseId": "Choose a compliance case for this action."})
        case = get_object_or_404(FinanceComplianceCase.objects.select_for_update().select_related("institution", "application"), pk=case_id)
        appointment = self._appointment(request.user, FinanceReviewerAppointment.Authority.REVIEW)
        if not (request.user.is_staff or request.user.is_superuser or appointment):
            raise PermissionDenied("An active assigned reviewer appointment is required.")
        if appointment and not appointment.scope_all_cases and appointment.case_ids and str(case.id) not in {str(x) for x in appointment.case_ids}:
            raise PermissionDenied("This case is outside your appointment scope.")
        if action != "assign" and case.assigned_officer_id not in {None, request.user.id} and not (request.user.is_staff or request.user.is_superuser):
            raise PermissionDenied("This case is assigned to another reviewer.")
        if action == "assign":
            if not (request.user.is_staff or request.user.is_superuser or (appointment and appointment.role == FinanceReviewerRole.HEAD)):
                raise PermissionDenied("Only the Head of Finance Compliance can assign cases.")
            reviewer = get_object_or_404(FinanceReviewerAppointment, user_id=request.data.get("reviewerId"), status=FinanceReviewerAppointment.Status.APPROVED, ends_at__gt=timezone.now())
            if not reviewer.scope_all_cases and str(case.id) not in {str(x) for x in reviewer.case_ids}:
                reviewer.case_ids = [*reviewer.case_ids, str(case.id)]
                reviewer.save(update_fields=["case_ids", "updated_at"])
            case.assigned_officer_id = reviewer.user_id
            case.status = FinanceInstitutionStatus.PRELIMINARY
        elif action == "conflict":
            reason = str(request.data.get("reason", "")).strip()
            if not reason:
                raise ValidationError({"reason": "Provide the conflict reason."})
            conflict = FinanceCaseConflict.objects.create(case=case, reviewer=request.user, reason=reason)
            case.recused_people = list(dict.fromkeys([*case.recused_people, str(request.user.id)]))
            if case.assigned_officer_id == request.user.id:
                case.assigned_officer = None
            case.audit.append({"action": action, "actor": str(request.user.id), "id": str(conflict.id), "at": timezone.now().isoformat()})
        elif action == "evidence_review":
            doc = get_object_or_404(FinanceEvidenceDocument, pk=request.data.get("documentId"), application=case.application)
            outcome = request.data.get("outcome")
            if outcome not in FinanceCaseEvidenceReview.Outcome.values:
                raise ValidationError({"outcome": "Choose a supported evidence review outcome."})
            review = FinanceCaseEvidenceReview.objects.create(case=case, document=doc, reviewer=request.user, outcome=outcome, rationale=request.data.get("rationale", ""))
            doc.status = {"Verified": FinanceEvidenceStatus.VERIFIED, "Rejected": FinanceEvidenceStatus.REJECTED, "Expired": FinanceEvidenceStatus.EXPIRED, "Replacement required": FinanceEvidenceStatus.REPLACEMENT_REQUIRED, "Not applicable": FinanceEvidenceStatus.NOT_APPLICABLE, "Under review": FinanceEvidenceStatus.UNDER_REVIEW}[outcome]
            doc.save(update_fields=["status", "updated_at"])
            case.evidence_list = [*case.evidence_list, {"documentId": str(doc.id), "requirementId": doc.requirement_id, "version": doc.version, "outcome": outcome, "reviewId": str(review.id)}]
        elif action == "assessment":
            category, finding = str(request.data.get("category", "")).strip(), str(request.data.get("finding", "")).strip()
            if not category or not finding:
                raise ValidationError({"assessment": "Provide assessment category and finding."})
            score = request.data.get("score")
            if score is not None and (not isinstance(score, int) or score < 0 or score > 100):
                raise ValidationError({"score": "Score must be between 0 and 100."})
            assessment, _ = FinanceCaseAssessment.objects.update_or_create(case=case, category=category,
                defaults={"owner": request.user, "status": FinanceCaseAssessment.Status.COMPLETE if request.data.get("complete") else FinanceCaseAssessment.Status.PENDING,
                    "finding": finding, "score": score, "risk": request.data.get("risk", "Assessment incomplete"), "evidence": request.data.get("evidence", [])})
            case.assessments = [*case.assessments, {"id": str(assessment.id), "category": category, "status": assessment.status, "score": score, "risk": assessment.risk}]
        elif action == "request":
            detail, subject = str(request.data.get("detail", "")).strip(), str(request.data.get("subject", "")).strip()
            if not subject or not detail:
                raise ValidationError({"request": "Provide a subject and a detailed request."})
            deadline = date.fromisoformat(str(request.data["deadline"])) if request.data.get("deadline") else None
            item = FinanceCaseRequest.objects.create(case=case, subject=subject, detail=detail, deadline=deadline, sender=request.user, recipient=case.application.applicant)
            case.requests = [*case.requests, {"id": str(item.id), "subject": subject, "deadline": str(deadline) if deadline else None, "status": item.status}]
            case.status = FinanceInstitutionStatus.INFORMATION_REQUIRED
        elif action == "respond_request":
            item = get_object_or_404(FinanceCaseRequest, pk=request.data.get("requestId"), case=case, recipient=request.user, status=FinanceCaseRequest.Status.PENDING)
            item.response = str(request.data.get("response", "")).strip()
            if not item.response:
                raise ValidationError({"response": "Provide a response."})
            item.status = FinanceCaseRequest.Status.RESPONDED
            item.save(update_fields=["response", "status", "updated_at"])
        elif action == "condition":
            detail = str(request.data.get("detail", "")).strip()
            if not detail:
                raise ValidationError({"detail": "Provide the condition."})
            condition = FinanceCaseCondition.objects.create(case=case, detail=detail, deadline=date.fromisoformat(str(request.data["deadline"])) if request.data.get("deadline") else None)
            case.conditions = [*case.conditions, {"id": str(condition.id), "detail": detail, "resolved": False}]
        elif action == "decide":
            if not (request.user.is_staff or request.user.is_superuser or (appointment and appointment.authority == FinanceReviewerAppointment.Authority.DECIDE and appointment.role == FinanceReviewerRole.SENIOR)):
                raise PermissionDenied("A Senior Compliance Approver is required for the final decision.")
            if str(request.user.id) in {str(x) for x in case.recused_people}:
                raise PermissionDenied("A conflicted reviewer cannot decide this case.")
            outcome = request.data.get("outcome")
            if outcome not in FinanceInstitutionStatus.values or outcome in {
                FinanceInstitutionStatus.DRAFT, FinanceInstitutionStatus.SUBMITTED,
                FinanceInstitutionStatus.PRELIMINARY, FinanceInstitutionStatus.DETAILED,
                FinanceInstitutionStatus.INFORMATION_REQUIRED,
            }:
                raise ValidationError({"outcome": "Choose a valid final institution status."})
            approved_capital = Decimal(str(request.data["approvedCapital"])) if request.data.get("approvedCapital") not in (None, "") else None
            if approved_capital is not None and approved_capital < 0:
                raise ValidationError({"approvedCapital": "Approved capital cannot be negative."})
            case.status = outcome
            case.risk = request.data.get("risk", case.risk)
            case.application.status = outcome
            case.application.save(update_fields=["status", "updated_at"])
            case.institution.status = outcome
            case.institution.approved_capital = approved_capital
            case.institution.save(update_fields=["status", "approved_capital", "updated_at"])
            version = (case.institution.eligibility_records.aggregate(v=models.Max("version"))["v"] or 0) + 1
            eligibility = FinanceEligibilityRecord.objects.create(institution=case.institution, case=case, version=version,
                status=outcome, approved_capital=approved_capital, approved_products=request.data.get("approvedProducts", []),
                conditions=request.data.get("conditions", []), restrictions=request.data.get("restrictions", []), effective_at=timezone.now())
            case.eligibility_records = [*case.eligibility_records, {"id": str(eligibility.id), "version": version, "status": outcome, "effectiveAt": eligibility.effective_at.isoformat()}]
        elif action == "monitor":
            event = {"category": request.data.get("category", "Review"), "severity": request.data.get("severity", "Info"), "detail": request.data.get("detail", ""), "actor": str(request.user.id), "at": timezone.now().isoformat()}
            if not event["detail"]:
                raise ValidationError({"detail": "Provide monitoring event details."})
            case.monitoring_events = [*case.monitoring_events, event]
        else:
            raise ValidationError({"action": "Choose a supported compliance case action."})
        case.audit = [*case.audit, {"action": action, "actor": str(request.user.id), "at": timezone.now().isoformat()}]
        case.save()
        finance_audit(request.user, case.institution, f"case.{action}", "FinanceComplianceCase", case, new_value={"status": case.status})
        return Response(self.serialize(case))

    @staticmethod
    def _date_time(value):
        try:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            raise ValidationError({"endsAt": "Provide a valid appointment end date and time."})
        if result <= timezone.now():
            raise ValidationError({"endsAt": "Reviewer appointments must end in the future."})
        return result

    @staticmethod
    def _appointment(user, authority):
        order = {FinanceReviewerAppointment.Authority.READ: 0, FinanceReviewerAppointment.Authority.REVIEW: 1, FinanceReviewerAppointment.Authority.DECIDE: 2}
        return next((a for a in FinanceReviewerAppointment.objects.filter(user=user, status=FinanceReviewerAppointment.Status.APPROVED, ends_at__gt=timezone.now()).order_by("-ends_at") if order[a.authority] >= order[authority]), None)

    @staticmethod
    def serialize(case):
        return {
            "id": str(case.id), "applicationId": str(case.application_id),
            "institutionId": str(case.institution.organisation_id), "name": case.name,
            "kind": case.kind, "classification": case.classification, "jurisdiction": case.jurisdiction,
            "proposedMandate": case.proposed_mandate, "status": case.status, "risk": case.risk,
            "assignedOfficer": case.assigned_officer_id, "submittedAt": case.submitted_at,
            "deadline": case.deadline, "financialCapacity": case.financial_capacity,
            "evidence": case.evidence_list, "assessments": case.assessments,
            "conditions": case.conditions, "requests": case.requests,
            "eligibilityRecords": case.eligibility_records, "monitoringEvents": case.monitoring_events,
            "audit": case.audit, "recusedPeople": case.recused_people,
        }


class FinanceComplianceResponseView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, request_id):
        item = get_object_or_404(FinanceCaseRequest.objects.select_for_update().select_related("case__application"), pk=request_id, recipient=request.user, status=FinanceCaseRequest.Status.PENDING)
        response_text = str(request.data.get("response", "")).strip()
        if not response_text:
            raise ValidationError({"response": "Provide a response to the compliance request."})
        item.response = response_text
        item.status = FinanceCaseRequest.Status.RESPONDED
        item.save(update_fields=["response", "status", "updated_at"])
        case = item.case
        case.requests = [*case.requests, {"id": str(item.id), "status": item.status, "response": response_text}]
        case.save(update_fields=["requests", "updated_at"])
        return Response({"id": str(item.id), "status": item.status})


FINANCE_ACTION_ROLES = {
    "profile_edit": [FinanceInstitutionRole.ADMIN],
    "invite": [FinanceInstitutionRole.ADMIN], "membership_manage": [FinanceInstitutionRole.ADMIN],
    "product_propose": [FinanceInstitutionRole.ADMIN], "submit_evidence": [FinanceInstitutionRole.ADMIN, FinanceInstitutionRole.COMPLIANCE],
    "interest": [FinanceInstitutionRole.RELATIONSHIP], "decline": [FinanceInstitutionRole.RELATIONSHIP],
    "start_assessment": [FinanceInstitutionRole.RELATIONSHIP], "assign": [FinanceInstitutionRole.RELATIONSHIP],
    "request_info": [FinanceInstitutionRole.RELATIONSHIP, FinanceInstitutionRole.CREDIT, FinanceInstitutionRole.RISK, FinanceInstitutionRole.LEGAL, FinanceInstitutionRole.COMPLIANCE, FinanceInstitutionRole.FACILITY, FinanceInstitutionRole.PORTFOLIO],
    "draft_offer": [FinanceInstitutionRole.RELATIONSHIP, FinanceInstitutionRole.CREDIT],
    "offer": [FinanceInstitutionRole.RELATIONSHIP, FinanceInstitutionRole.CREDIT],
    "borrower_acceptance": [FinanceInstitutionRole.RELATIONSHIP],
    "accept": [FinanceInstitutionRole.RELATIONSHIP],
    "flag": [FinanceInstitutionRole.RELATIONSHIP, FinanceInstitutionRole.CREDIT, FinanceInstitutionRole.RISK, FinanceInstitutionRole.LEGAL, FinanceInstitutionRole.COMPLIANCE, FinanceInstitutionRole.FACILITY, FinanceInstitutionRole.PORTFOLIO],
    "committee_vote": [FinanceInstitutionRole.COMMITTEE], "committee_confirm": [FinanceInstitutionRole.CHAIR],
    "vote": [FinanceInstitutionRole.COMMITTEE], "confirm": [FinanceInstitutionRole.CHAIR],
    "facility_update": [FinanceInstitutionRole.FACILITY], "facility_readiness": [FinanceInstitutionRole.FACILITY],
    "activate": [FinanceInstitutionRole.FACILITY], "reserve": [FinanceInstitutionRole.TREASURY],
    "disbursement_request": [FinanceInstitutionRole.DISBURSEMENT], "disbursement_check": [FinanceInstitutionRole.DISBURSEMENT],
    "buyer_proceeds": [FinanceInstitutionRole.SETTLEMENT], "repayment": [FinanceInstitutionRole.SETTLEMENT],
    "reconcile": [FinanceInstitutionRole.SETTLEMENT], "close": [FinanceInstitutionRole.SETTLEMENT],
    "revalue": [FinanceInstitutionRole.RISK, FinanceInstitutionRole.FACILITY, FinanceInstitutionRole.PORTFOLIO],
    "collateral": [FinanceInstitutionRole.RISK, FinanceInstitutionRole.FACILITY, FinanceInstitutionRole.PORTFOLIO],
    "insurance": [FinanceInstitutionRole.RISK, FinanceInstitutionRole.COMPLIANCE],
    "insurance_review": [FinanceInstitutionRole.COMPLIANCE],
    "respond_request": [FinanceInstitutionRole.ADMIN, FinanceInstitutionRole.COMPLIANCE],
}
ASSESSMENT_ROLE = {
    "Commercial": {FinanceInstitutionRole.RELATIONSHIP, FinanceInstitutionRole.CREDIT},
    "Financial": {FinanceInstitutionRole.CREDIT, FinanceInstitutionRole.RISK},
    "Technical": {FinanceInstitutionRole.CREDIT}, "Operational": {FinanceInstitutionRole.CREDIT},
    "Legal": {FinanceInstitutionRole.LEGAL}, "Environmental and social": {FinanceInstitutionRole.RISK},
    "Buyer": {FinanceInstitutionRole.RELATIONSHIP, FinanceInstitutionRole.CREDIT},
    "Miner": {FinanceInstitutionRole.RELATIONSHIP, FinanceInstitutionRole.CREDIT},
    "Collateral": {FinanceInstitutionRole.RISK, FinanceInstitutionRole.FACILITY, FinanceInstitutionRole.PORTFOLIO},
    "Insurance": {FinanceInstitutionRole.RISK}, "Repayment": {FinanceInstitutionRole.CREDIT},
}
FINANCE_INSTRUMENTS = ["Trade finance", "Purchase order financing", "Working capital financing", "Inventory financing", "Receivables financing", "Equipment financing", "Supply chain financing", "Project financing", "Structured commodity finance", "Guarantees", "Eligible investment instruments"]


def finance_institution_pk(institution_id):
    institution = FinanceInstitution.objects.filter(pk=institution_id).first()
    if institution:
        return institution.pk
    return get_object_or_404(FinanceInstitution, organisation_id=institution_id).pk


def finance_member_for(user, institution_id, action="view"):
    if user.is_staff or user.is_superuser:
        return None
    institution_id = finance_institution_pk(institution_id)
    membership = FinanceInstitutionMember.objects.select_related("institution", "membership").filter(
        user=user, institution_id=institution_id, status=FinanceInstitutionMember.Status.APPROVED,
        membership__is_active=True,
    ).first()
    if not membership:
        raise PermissionDenied("You do not have an approved membership in this finance institution.")
    allowed = FINANCE_ACTION_ROLES.get(action)
    if action != "view" and allowed and membership.role not in allowed:
        raise PermissionDenied("Your institution role cannot perform this action.")
    if membership.institution.status != FinanceInstitutionStatus.VERIFIED and action not in {"view", "interest", "start_assessment"}:
        raise PermissionDenied("Institution is restricted pending independent compliance review.")
    return membership


def finance_audit(actor, institution, action, record_type, record, previous=None, new_value=None, reason="", role=""):
    return FinanceAuditEvent.objects.create(
        institution=institution, actor=actor, action=action, record_type=record_type,
        record_id=str(getattr(record, "pk", record)), previous=previous or {}, new_value=new_value or {},
        reason=reason, role=role,
    )


class FinanceInstitutionInvitationsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, institution_id):
        institution_id = finance_institution_pk(institution_id)
        finance_member_for(request.user, institution_id, "view")
        invitations = FinanceInstitutionInvitation.objects.filter(institution_id=institution_id)
        return Response([{"id": str(i.id), "email": i.email, "role": i.role, "status": i.status, "expiresAt": i.expires_at} for i in invitations])

    def post(self, request, institution_id):
        institution_id = finance_institution_pk(institution_id)
        member = finance_member_for(request.user, institution_id, "invite")
        if member is None:
            raise PermissionDenied("Institution invitations must be managed by an approved institution member.")
        email = str(request.data.get("email", "")).strip().casefold()
        role = request.data.get("role")
        if not email or role not in FinanceInstitutionRole.values:
            raise ValidationError({"invitation": "Provide a valid email and institution role."})
        token = secrets.token_urlsafe(32)
        invitation = FinanceInstitutionInvitation.objects.create(
            institution_id=institution_id, email=email, role=role,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(days=7), invited_by=request.user,
        )
        finance_audit(request.user, member.institution, "invitation.created", "FinanceInstitutionInvitation", invitation, new_value={"email": email, "role": role}, role=member.role)
        url = f"{settings.FINANCE_PORTAL_URL.rstrip('/')}/onboarding?invitation={token}"
        send_mail("Finance institution invitation", f"You have been invited as {role}. Accept using this link: {url}", settings.DEFAULT_FROM_EMAIL, [email], fail_silently=True)
        return Response({"id": str(invitation.id), "email": email, "role": role, "status": invitation.status, "expiresAt": invitation.expires_at}, status=201)


class FinanceInvitationAcceptView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        token = str(request.data.get("token", ""))
        digest = hashlib.sha256(token.encode()).hexdigest()
        invitation = get_object_or_404(FinanceInstitutionInvitation.objects.select_for_update().select_related("institution"), token_hash=digest)
        if invitation.status != FinanceInstitutionInvitation.Status.PENDING or invitation.expires_at <= timezone.now():
            invitation.status = FinanceInstitutionInvitation.Status.EXPIRED if invitation.expires_at <= timezone.now() else invitation.status
            invitation.save(update_fields=["status", "updated_at"])
            raise ValidationError({"invitation": "This invitation is no longer valid."})
        if not request.user.email_verified_at or request.user.email.casefold() != invitation.email.casefold():
            raise PermissionDenied("Accept the invitation with the invited, verified email address.")
        if FinanceInstitutionMember.objects.filter(user=request.user).exists():
            raise ValidationError({"membership": "A person cannot hold memberships in two finance institutions."})
        org_member = OrganisationMembership.objects.create(organisation=invitation.institution.organisation, user=request.user, role=MembershipRole.MEMBER, is_active=True)
        evidence = request.data.get("appointmentEvidence", [])
        if not isinstance(evidence, list) or not evidence:
            raise ValidationError({"appointmentEvidence": "Provide appointment evidence before accepting the institutional role."})
        member = FinanceInstitutionMember.objects.create(
            institution=invitation.institution, membership=org_member, user=request.user,
            role=invitation.role, status=FinanceInstitutionMember.Status.PENDING, appointment_evidence=evidence,
        )
        invitation.status = FinanceInstitutionInvitation.Status.ACCEPTED
        invitation.accepted_by = request.user
        invitation.save(update_fields=["status", "accepted_by", "updated_at"])
        return Response({"membershipId": str(member.id), "status": member.status, "role": member.role}, status=201)


class FinanceMembershipRequestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, institution_id):
        institution_id = finance_institution_pk(institution_id)
        if FinanceInstitutionMember.objects.filter(user=request.user).exists():
            raise ValidationError({"membership": "A person cannot hold memberships in two finance institutions."})
        role = request.data.get("role")
        if role not in FinanceInstitutionRole.values:
            raise ValidationError({"role": "Choose a supported finance institution role."})
        item = FinanceMembershipRequest.objects.create(
            institution_id=institution_id, user=request.user, role=role,
            position=request.data.get("position", ""), department=request.data.get("department", ""),
            appointment_relationship=request.data.get("appointmentRelationship", ""),
            qualifications=request.data.get("qualifications", ""), appointment_evidence=request.data.get("appointmentEvidence", ""),
        )
        return Response({"id": str(item.id), "status": item.status}, status=201)


class FinanceMembershipDecisionView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, request_id):
        item = get_object_or_404(FinanceMembershipRequest.objects.select_for_update().select_related("institution"), pk=request_id)
        member = finance_member_for(request.user, item.institution_id, "membership_manage")
        if item.user_id == request.user.id:
            raise PermissionDenied("You cannot approve your own membership request.")
        if item.status != FinanceMembershipRequest.Status.PENDING:
            raise ValidationError({"status": "This membership request was already decided."})
        if not item.appointment_evidence.strip():
            raise ValidationError({"appointmentEvidence": "Appointment evidence is required before membership can be approved."})
        approve = request.data.get("decision") == "approve"
        item.status = FinanceMembershipRequest.Status.APPROVED if approve else FinanceMembershipRequest.Status.REJECTED
        item.decided_by = request.user
        item.decision_reason = str(request.data.get("reason", ""))
        item.save(update_fields=["status", "decided_by", "decision_reason", "updated_at"])
        if approve:
            if FinanceInstitutionMember.objects.filter(user=item.user).exists():
                raise ValidationError({"membership": "This person already belongs to a finance institution."})
            org_member = OrganisationMembership.objects.create(organisation=item.institution.organisation, user=item.user, role=MembershipRole.MEMBER, is_active=True)
            FinanceInstitutionMember.objects.create(institution=item.institution, membership=org_member, user=item.user, role=item.role, status=FinanceInstitutionMember.Status.APPROVED, appointment_evidence=[item.appointment_evidence])
        finance_audit(request.user, item.institution, "membership.decided", "FinanceMembershipRequest", item, new_value={"status": item.status}, reason=item.decision_reason, role=member.role)
        return Response({"id": str(item.id), "status": item.status})


class FinanceAuthorityProposalView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, institution_id):
        institution_id = finance_institution_pk(institution_id)
        finance_member_for(request.user, institution_id, "view")
        rows = FinanceAuthorityProposal.objects.filter(institution_id=institution_id).select_related("recipient", "recipient__user")
        return Response([{"id": str(p.id), "userId": str(p.recipient.user_id), "role": p.recipient.role, "amount": str(p.amount), "expiresAt": p.expires_at, "reason": p.reason, "status": p.status} for p in rows])

    def post(self, request, institution_id):
        institution_id = finance_institution_pk(institution_id)
        proposer = finance_member_for(request.user, institution_id, "profile_edit")
        if proposer is None:
            raise PermissionDenied("Authority must be proposed by an approved institution member.")
        recipient = get_object_or_404(FinanceInstitutionMember, institution_id=institution_id, user_id=request.data.get("userId"), status=FinanceInstitutionMember.Status.APPROVED)
        if recipient.user_id == request.user.id:
            raise PermissionDenied("You cannot propose authority for yourself.")
        if recipient.role not in {FinanceInstitutionRole.COMMITTEE, FinanceInstitutionRole.CHAIR, FinanceInstitutionRole.DISBURSEMENT}:
            raise ValidationError({"userId": "Only committee members, the chairperson and disbursement officers can receive authority."})
        try:
            amount = Decimal(str(request.data.get("amount")))
            expiry = datetime.fromisoformat(str(request.data.get("expiresAt")))
        except (TypeError, ValueError, ArithmeticError):
            raise ValidationError({"proposal": "Provide a valid amount and expiry date."})
        if amount <= 0 or expiry <= timezone.now() or not str(request.data.get("reason", "")).strip():
            raise ValidationError({"proposal": "Authority needs a positive amount, future expiry and reason."})
        proposal = FinanceAuthorityProposal.objects.create(institution_id=institution_id, recipient=recipient, proposed_by=request.user, amount=amount, expires_at=expiry, reason=request.data["reason"])
        finance_audit(request.user, proposer.institution, "authority.proposed", "FinanceAuthorityProposal", proposal, new_value={"amount": str(amount)}, reason=proposal.reason, role=proposer.role)
        return Response({"id": str(proposal.id), "status": proposal.status}, status=201)


class FinanceAuthorityDecisionView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, proposal_id):
        proposal = get_object_or_404(FinanceAuthorityProposal.objects.select_for_update().select_related("institution", "recipient"), pk=proposal_id)
        member = finance_member_for(request.user, proposal.institution_id, "view")
        if member.role not in {FinanceInstitutionRole.EXECUTIVE, FinanceInstitutionRole.CHAIR}:
            raise PermissionDenied("Only the Executive representative or Committee chairperson may decide authority.")
        if request.user.id in {proposal.proposed_by_id, proposal.recipient.user_id}:
            raise PermissionDenied("The approver cannot be the proposer or the recipient.")
        if proposal.status != FinanceAuthorityProposal.Status.PENDING:
            raise ValidationError({"status": "This authority proposal was already decided."})
        approve = request.data.get("decision") == "approve"
        proposal.status = FinanceAuthorityProposal.Status.APPROVED if approve else FinanceAuthorityProposal.Status.REJECTED
        proposal.decided_by = request.user
        proposal.decision_reason = str(request.data.get("reason", ""))
        proposal.save(update_fields=["status", "decided_by", "decision_reason", "updated_at"])
        if approve:
            proposal.recipient.authority_limit = proposal.amount
            proposal.recipient.authority_expires_at = proposal.expires_at
            proposal.recipient.save(update_fields=["authority_limit", "authority_expires_at", "updated_at"])
        finance_audit(request.user, proposal.institution, "authority.decided", "FinanceAuthorityProposal", proposal, new_value={"status": proposal.status, "amount": str(proposal.amount)}, reason=proposal.decision_reason, role=member.role)
        return Response({"id": str(proposal.id), "status": proposal.status})


class FinanceProductView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, institution_id):
        institution_id = finance_institution_pk(institution_id)
        finance_member_for(request.user, institution_id, "view")
        products = FinanceProduct.objects.filter(institution_id=institution_id)
        return Response([self.serialize(p) for p in products])

    def post(self, request, institution_id):
        institution_id = finance_institution_pk(institution_id)
        member = finance_member_for(request.user, institution_id, "product_propose")
        if member is None:
            raise PermissionDenied("Products must be managed by an approved institution member.")
        return self._save(request, institution_id, None, member)

    def patch(self, request, institution_id, product_id):
        institution_id = finance_institution_pk(institution_id)
        member = finance_member_for(request.user, institution_id, "product_propose")
        if member is None:
            raise PermissionDenied("Products must be managed by an approved institution member.")
        product = get_object_or_404(FinanceProduct, pk=product_id, institution_id=institution_id)
        return self._save(request, institution_id, product, member)

    def _save(self, request, institution_id, product, member):
        is_new = product is None
        data = {**(self.serialize(product) if product else {}), **request.data}
        try:
            minimum, maximum = Decimal(str(data["minimumUsd"])), Decimal(str(data["maximumUsd"]))
            tenor, authority = int(data["maximumTenorDays"]), Decimal(str(data["delegatedAuthorityUsd"]))
            rate, fee = Decimal(str(data.get("annualPricingPercent", 0))), Decimal(str(data.get("feePercent", 0)))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            raise ValidationError({"product": "Provide valid product limits, tenor, pricing and authority."})
        if data.get("instrument") not in FINANCE_INSTRUMENTS or minimum < 0 or maximum < minimum or tenor <= 0 or authority > maximum or rate < 0 or fee < 0:
            raise ValidationError({"product": "Product instrument or limits are invalid."})
        if not product:
            product = FinanceProduct.objects.create(
                institution_id=institution_id, name=data.get("name", data["instrument"]), instrument=data["instrument"],
                minimum_usd=minimum, maximum_usd=maximum, maximum_tenor_days=tenor,
                annual_pricing_percent=rate, fee_percent=fee, eligible_minerals=data.get("eligibleMinerals", []),
                eligible_jurisdictions=data.get("eligibleJurisdictions", []), collateral_required=bool(data.get("collateralRequired")),
                insurance_required=bool(data.get("insuranceRequired")), binding_commitment_required=bool(data.get("bindingCommitmentRequired")),
                delegated_authority_usd=authority, status=FinanceProduct.Status.PENDING_REVIEW, created_by=request.user,
            )
        else:
            if product.status == FinanceProduct.Status.ACTIVE:
                product.version += 1
                product.status = FinanceProduct.Status.PENDING_REVIEW
            product.minimum_usd, product.maximum_usd = minimum, maximum
            product.maximum_tenor_days, product.annual_pricing_percent, product.fee_percent = tenor, rate, fee
            product.eligible_minerals, product.eligible_jurisdictions = data.get("eligibleMinerals", []), data.get("eligibleJurisdictions", [])
            product.collateral_required, product.insurance_required = bool(data.get("collateralRequired")), bool(data.get("insuranceRequired"))
            product.binding_commitment_required, product.delegated_authority_usd = bool(data.get("bindingCommitmentRequired")), authority
            product.save()
        finance_audit(request.user, member.institution, "product.proposed", "FinanceProduct", product, new_value=self.serialize(product), role=member.role)
        return Response(self.serialize(product), status=201 if is_new else 200)

    @staticmethod
    def serialize(product):
        if not product:
            return {}
        return {"id": str(product.id), "name": product.name, "instrument": product.instrument,
                "minimumUsd": str(product.minimum_usd), "maximumUsd": str(product.maximum_usd),
                "maximumTenorDays": product.maximum_tenor_days, "annualPricingPercent": str(product.annual_pricing_percent),
                "feePercent": str(product.fee_percent), "eligibleMinerals": product.eligible_minerals,
                "eligibleJurisdictions": product.eligible_jurisdictions, "collateralRequired": product.collateral_required,
                "insuranceRequired": product.insurance_required, "bindingCommitmentRequired": product.binding_commitment_required,
                "delegatedAuthorityUsd": str(product.delegated_authority_usd), "status": product.status, "version": product.version}


class FinanceProductReviewView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def post(self, request, product_id):
        product = get_object_or_404(FinanceProduct.objects.select_for_update().select_related("institution"), pk=product_id)
        if product.status != FinanceProduct.Status.PENDING_REVIEW:
            raise ValidationError({"status": "Only a product awaiting independent review can be decided."})
        decision = request.data.get("decision")
        if decision not in {"approve", "reject"}:
            raise ValidationError({"decision": "Choose approve or reject."})
        if decision == "approve" and product.institution.status != FinanceInstitutionStatus.VERIFIED:
            raise ValidationError({"institution": "A product cannot activate before the institution is verified."})
        product.status = FinanceProduct.Status.ACTIVE if decision == "approve" else FinanceProduct.Status.REJECTED
        reason = str(request.data.get("reason", ""))
        product.save(update_fields=["status", "updated_at"])
        finance_audit(request.user, product.institution, f"product.{decision}", "FinanceProduct", product,
                      new_value={"status": product.status}, reason=reason)
        return Response({"id": str(product.id), "status": product.status})


def product_match_reasons(product, transaction):
    reasons = []
    amount = transaction.financing_need
    if amount < product.minimum_usd:
        reasons.append(f"Financing need is below the product minimum of {product.minimum_usd} USD.")
    if amount > product.maximum_usd:
        reasons.append(f"Financing need exceeds the product maximum of {product.maximum_usd} USD.")
    if product.eligible_minerals and "All" not in product.eligible_minerals and transaction.mineral not in product.eligible_minerals:
        reasons.append("Mineral is outside the product mandate.")
    if product.eligible_jurisdictions and "All" not in product.eligible_jurisdictions and transaction.country not in product.eligible_jurisdictions:
        reasons.append("Country is outside the product mandate.")
    if transaction.execution_days > product.maximum_tenor_days:
        reasons.append("Execution days exceed the product tenor.")
    return reasons


class FinanceTransactionsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, transaction_id=None):
        institution_id = request.query_params.get("institutionId")
        if institution_id:
            institution_id = finance_institution_pk(institution_id)
        if not request.user.is_staff and not request.user.is_superuser:
            if not institution_id:
                raise ValidationError({"institutionId": "Choose the institution workspace."})
            finance_member_for(request.user, institution_id, "view")
        if transaction_id:
            transaction = get_object_or_404(FinanceTransaction, pk=transaction_id)
            if request.query_params.get("resource") == "matches":
                products = FinanceProduct.objects.filter(institution_id=institution_id, status=FinanceProduct.Status.ACTIVE)
                return Response([{"productId": str(p.id), "matches": not product_match_reasons(p, transaction), "reasons": product_match_reasons(p, transaction)} for p in products])
            if request.query_params.get("resource") == "costs":
                return Response([{"id": str(c.id), "sector": c.sector, "provider": c.provider, "description": c.description, "quantity": str(c.quantity), "unitCost": str(c.unit_cost), "currency": c.currency, "exchangeRate": str(c.exchange_rate), "quotationReference": c.quotation_reference, "status": c.status, "approved": c.approved, "totalUsd": str(c.total_usd)} for c in transaction.costs.all()])
            if request.query_params.get("resource") == "supply":
                return Response([{"minerOrganisationId": str(s.miner_organisation_id), "siteReference": s.site_reference, "capacityTonnes": str(s.capacity_tonnes), "inventoryTonnes": str(s.inventory_tonnes), "allocatedTonnes": str(s.allocated_tonnes)} for s in transaction.supply_allocations.all()])
            if request.query_params.get("resource") == "passport":
                return Response({"reference": transaction.reference, "evidence": transaction.passport})
            return Response(self.serialize(transaction))
        qs = FinanceTransaction.objects.all()
        if institution_id:
            qs = qs.exclude(institution_applications__institution_id=institution_id)
        for field in ("status", "mineral", "country"):
            if request.query_params.get(field):
                qs = qs.filter(**{f"{field}__iexact": request.query_params[field]})
        search = request.query_params.get("q")
        if search:
            from django.db.models import Q
            qs = qs.filter(Q(reference__icontains=search) | Q(mineral__icontains=search) | Q(buyer__icontains=search) | Q(country__icontains=search))
        return Response([self.serialize(t) for t in qs.distinct()])

    @staticmethod
    def serialize(item):
        return {"id": str(item.id), "reference": item.reference, "mineral": item.mineral, "country": item.country, "buyer": item.buyer, "quantityTonnes": str(item.quantity_tonnes), "commercialValue": str(item.commercial_value), "totalExecutionCost": str(item.total_execution_cost), "buyerContribution": str(item.buyer_contribution), "otherFunding": str(item.other_funding), "financingAmount": str(item.financing_need), "currency": item.currency, "originationPath": item.origination_path, "legalBorrower": item.legal_borrower, "obligor": item.obligor, "destination": item.destination, "grade": item.grade, "commercialCommitment": item.commercial_commitment, "commitmentReference": item.commitment_reference, "paymentTerms": item.payment_terms, "fundingDate": item.funding_date, "executionDays": item.execution_days, "risk": item.risk, "exception": item.exception, "status": item.status}


class FinanceSectorEventView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not request.user.is_staff and not request.user.is_superuser:
            raise PermissionDenied("Sector events require a trusted sector service account.")
        source_id = str(request.data.get("sourceEventId", ""))
        if not source_id:
            raise ValidationError({"sourceEventId": "Provide the idempotency key from the source hub."})
        existing = FinanceSectorEvent.objects.filter(source_event_id=source_id).first()
        if existing:
            return Response({"id": str(existing.id), "transactionId": str(existing.transaction_id) if existing.transaction_id else None, "duplicate": True})
        payload = request.data.get("transaction", {})
        transaction_record = None
        if payload:
            required = ("reference", "mineral", "country")
            if any(not payload.get(k) for k in required):
                raise ValidationError({"transaction": "A source transaction needs a reference, mineral and country."})
            transaction_record, _ = FinanceTransaction.objects.get_or_create(
                reference=payload["reference"], defaults={
                    "mineral": payload["mineral"], "country": payload["country"],
                    "buyer": payload.get("buyer", ""), "quantity_tonnes": payload.get("quantityTonnes", 0),
                    "commercial_value": payload.get("commercialValue", 0), "total_execution_cost": payload.get("totalExecutionCost", 0),
                    "buyer_contribution": payload.get("buyerContribution", 0), "other_funding": payload.get("otherFunding", 0),
                    "currency": payload.get("currency", "USD"), "origination_path": payload.get("originationPath", "Buyer originated"),
                    "legal_borrower": payload.get("legalBorrower", ""), "obligor": payload.get("obligor", ""),
                    "destination": payload.get("destination", ""), "grade": payload.get("grade", ""),
                    "commercial_commitment": payload.get("commercialCommitment", "RFQ only"),
                    "commitment_reference": payload.get("commitmentReference", ""), "payment_terms": payload.get("paymentTerms", ""),
                    "execution_days": payload.get("executionDays", 0), "passport": payload.get("passport", []),
                    "created_by": request.user,
                },
            )
        event = FinanceSectorEvent.objects.create(
            source_event_id=source_id, sector=request.data.get("sector", ""),
            occurred_at=request.data.get("time") or timezone.now(), actor_reference=request.data.get("actor", ""),
            evidence_reference=request.data.get("evidenceReference", ""), status=request.data.get("status", "Recorded"),
            payload=request.data.get("payload", {}), transaction=transaction_record,
        )
        return Response({"id": str(event.id), "transactionId": str(event.transaction_id) if event.transaction_id else None, "duplicate": False}, status=201)


def require_finance_step_up(user, code):
    from accounts import mfa
    device = mfa.confirmed_device(user)
    if not device:
        raise PermissionDenied("Set up an authenticator before this action.")
    try:
        mfa.verify(device, code)
    except Exception as exc:
        raise PermissionDenied("A fresh valid second factor is required.") from exc


def finance_step_up_error_response(user, code):
    """Return a response inside the caller's atomic block so failed-code counters commit."""
    try:
        require_finance_step_up(user, code)
    except PermissionDenied as exc:
        return Response({"detail": str(exc.detail)}, status=exc.status_code)
    return None


class FinanceTransactionActionView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, transaction_id, action):
        if request.user.is_staff or request.user.is_superuser:
            raise PermissionDenied("Transaction actions must be performed by an authorised finance institution member.")
        tx = get_object_or_404(FinanceTransaction.objects.select_for_update(), pk=transaction_id)
        institution_id = request.data.get("institutionId")
        if institution_id:
            institution_id = finance_institution_pk(institution_id)
        member = finance_member_for(request.user, institution_id, action if action in FINANCE_ACTION_ROLES else "view")
        if request.user.id in (tx.institution_applications.filter(institution_id=institution_id).values_list("conflicted_users", flat=True) if institution_id else []):
            raise PermissionDenied("You recused yourself from this application.")
        app = FinanceTransactionApplication.objects.filter(transaction=tx, institution_id=institution_id).select_related("product", "institution").first() if institution_id else None
        if action == "interest":
            finance_audit(request.user, member.institution, "transaction.interest", "FinanceTransaction", tx, new_value={"reference": tx.reference}, role=member.role)
            return Response({"recorded": True})
        if action == "decline":
            finance_audit(request.user, member.institution, "transaction.declined", "FinanceTransaction", tx, reason=request.data.get("reason", ""), role=member.role)
            return Response({"recorded": True})
        if action == "start_assessment":
            if not institution_id:
                raise ValidationError({"institutionId": "Select an institution."})
            product = get_object_or_404(FinanceProduct, pk=request.data.get("productId"), institution_id=institution_id, status=FinanceProduct.Status.ACTIVE)
            reasons = product_match_reasons(product, tx)
            if reasons:
                raise ValidationError({"product": reasons})
            analyst = get_object_or_404(FinanceInstitutionMember, institution_id=institution_id, user_id=request.data.get("analystId"), status=FinanceInstitutionMember.Status.APPROVED, role=FinanceInstitutionRole.CREDIT)
            deadline = date.fromisoformat(str(request.data.get("deadline")))
            app, created = FinanceTransactionApplication.objects.get_or_create(
                transaction=tx, institution_id=institution_id,
                defaults={"product": product, "relationship_manager": request.user, "analyst": analyst.user, "deadline": deadline},
            )
            if created:
                tx.status = FinanceTransaction.Status.ASSESSMENT
                tx.save(update_fields=["status", "updated_at"])
                finance_audit(request.user, member.institution, "assessment.started", "FinanceTransactionApplication", app, role=member.role)
            return Response({"applicationId": str(app.id), "status": app.status}, status=201 if created else 200)
        if action == "assign":
            if not app:
                raise ValidationError({"application": "Start an assessment first."})
            rm = get_object_or_404(FinanceInstitutionMember, institution_id=institution_id, user_id=request.data.get("relationshipManagerId"), role=FinanceInstitutionRole.RELATIONSHIP, status=FinanceInstitutionMember.Status.APPROVED)
            analyst = get_object_or_404(FinanceInstitutionMember, institution_id=institution_id, user_id=request.data.get("analystId"), role=FinanceInstitutionRole.CREDIT, status=FinanceInstitutionMember.Status.APPROVED)
            app.relationship_manager, app.analyst = rm.user, analyst.user
            app.save(update_fields=["relationship_manager", "analyst", "updated_at"])
            finance_audit(request.user, member.institution, "assessment.assigned", "FinanceTransactionApplication", app, new_value={"analyst": str(analyst.user_id), "relationshipManager": str(rm.user_id)}, role=member.role)
            return Response({"applicationId": str(app.id)})
        if not app:
            raise ValidationError({"application": "Start an assessment first."})
        if action == "assessment":
            category = str(request.data.get("category", ""))
            roles = ASSESSMENT_ROLE.get(category)
            if not roles or member.role not in roles:
                raise PermissionDenied("Your role cannot record this assessment.")
            status_value = request.data.get("status", "Pending")
            if status_value == "Complete" and category in {"Technical", "Legal", "Operational", "Insurance"} and not tx.passport:
                raise ValidationError({"evidence": "This assessment cannot complete while passport evidence is missing."})
            if status_value == "Complete" and category in {"Technical", "Legal", "Operational", "Insurance"} and any(item.get("status") != "Verified" for item in tx.passport):
                raise ValidationError({"evidence": "This assessment cannot complete while passport evidence is not Verified."})
            assessment, _ = FinanceAssessment.objects.update_or_create(
                application=app, category=category,
                defaults={"finding": request.data.get("finding", ""), "risk": request.data.get("risk", "Low"), "status": status_value, "evidence_reference": request.data.get("evidenceReference", ""), "reviewer": request.user, "reviewed_at": timezone.now()},
            )
            finance_audit(request.user, member.institution, "assessment.recorded", "FinanceAssessment", assessment, new_value={"status": status_value}, role=member.role)
            return Response({"id": str(assessment.id), "status": assessment.status})
        if action == "request_info":
            recipient = get_object_or_404(FinanceInstitutionMember, institution=member.institution, user_id=request.data.get("recipientId"), status=FinanceInstitutionMember.Status.APPROVED)
            req = FinanceTransactionRequest.objects.create(application=app, subject=request.data.get("subject", "Information request"), detail=request.data.get("detail", ""), deadline=request.data.get("deadline"), sender=request.user, recipient=recipient.user)
            app.status = FinanceTransactionApplication.Status.FURTHER_INFO
            app.save(update_fields=["status", "updated_at"])
            return Response({"id": str(req.id), "status": req.status}, status=201)
        if action == "respond_request":
            req = get_object_or_404(FinanceTransactionRequest, pk=request.data.get("requestId"), application=app, recipient=request.user)
            req.response = str(request.data.get("response", ""))
            req.status = FinanceTransactionRequest.Status.RESPONDED
            req.save(update_fields=["response", "status", "updated_at"])
            return Response({"id": str(req.id), "status": req.status})
        if action == "offer":
            if not app:
                raise ValidationError({"application": "Start an assessment first."})
            data = request.data
            try:
                amount = Decimal(str(data["amount"]))
                tenor = int(data["tenorDays"])
                rate, fee = Decimal(str(data["annualPricingPercent"])), Decimal(str(data["feePercent"]))
                valid = date.fromisoformat(str(data["validUntil"]))
            except (KeyError, ValueError, TypeError, ArithmeticError):
                raise ValidationError({"offer": "Provide valid amount, tenor, pricing and validity."})
            if amount <= 0 or amount > tx.financing_need or amount < app.product.minimum_usd or amount > app.product.maximum_usd or tenor <= 0 or tenor > app.product.maximum_tenor_days or rate < 0 or fee < 0:
                raise ValidationError({"offer": "Offer is outside the financing or product limits."})
            version = (app.offers.aggregate(models.Max("version"))["version__max"] or 0) + 1
            offer = FinanceOffer.objects.create(application=app, version=version, amount=amount, tenor_days=tenor, annual_pricing_percent=rate, fee_percent=fee, security=data.get("security", []), covenants=data.get("covenants", []), conditions_precedent=data.get("conditionsPrecedent", []), valid_until=valid, created_by=request.user)
            app.decision = ""
            app.borrower_acceptance_reference = ""
            app.borrower_accepted_at = None
            app.save(update_fields=["decision", "borrower_acceptance_reference", "borrower_accepted_at", "updated_at"])
            finance_audit(request.user, member.institution, "offer.created", "FinanceOffer", offer, new_value={"version": version, "amount": str(amount)}, role=member.role)
            return Response({"id": str(offer.id), "version": version, "status": offer.status}, status=201)
        if action == "vote":
            offer = get_object_or_404(FinanceOffer, pk=request.data.get("offerId"), application=app)
            if not all(FinanceAssessment.objects.filter(application=app, category=c, status=FinanceAssessment.Status.COMPLETE).exists() for c in ["Commercial", "Financial", "Technical", "Operational", "Legal", "Environmental and social", "Buyer", "Miner", "Collateral", "Insurance", "Repayment"]):
                raise ValidationError({"assessments": "All eleven assessments must be complete before voting."})
            if offer.created_by_id == request.user.id or FinanceAssessment.objects.filter(application=app, reviewer=request.user).exists():
                raise PermissionDenied("Offer creators and assessment reviewers cannot vote on the offer.")
            if request.user.id in app.conflicted_users:
                raise PermissionDenied("A conflicted reviewer cannot vote.")
            if not member.authority_expires_at or member.authority_expires_at <= timezone.now() or member.authority_limit <= 0 or offer.amount > member.authority_limit or offer.amount > app.product.delegated_authority_usd:
                raise PermissionDenied("The offer exceeds your current authority.")
            step_up_error = finance_step_up_error_response(request.user, request.data.get("mfaCode"))
            if step_up_error:
                return step_up_error
            vote = FinanceCommitteeVote.objects.create(offer=offer, voter=request.user, vote=request.data.get("vote"), proposed_result=request.data.get("proposedResult"), reason=request.data.get("reason", ""))
            finance_audit(request.user, member.institution, "committee.voted", "FinanceCommitteeVote", vote, new_value={"vote": vote.vote, "result": vote.proposed_result}, role=member.role)
            return Response({"id": str(vote.id)}, status=201)
        if action == "confirm":
            offer = get_object_or_404(FinanceOffer, pk=request.data.get("offerId"), application=app)
            step_up_error = finance_step_up_error_response(request.user, request.data.get("mfaCode"))
            if step_up_error:
                return step_up_error
            approvals = list(offer.votes.filter(vote="Approve").values_list("voter_id", "proposed_result"))
            consensus = next((result for result in {row[1] for row in approvals} if sum(r == result for _, r in approvals) >= 2), None)
            if not consensus:
                raise ValidationError({"votes": "Two different committee members must approve the same proposed result."})
            app.decision = consensus
            app.decision_reason = str(request.data.get("reason", ""))
            app.save(update_fields=["decision", "decision_reason", "updated_at"])
            offer.status = FinanceOffer.Status.APPROVED if consensus in {"Approved", "Conditional approval"} else FinanceOffer.Status.REJECTED
            offer.save(update_fields=["status", "updated_at"])
            finance_audit(request.user, member.institution, "committee.confirmed", "FinanceTransactionApplication", app, new_value={"decision": consensus}, reason=app.decision_reason, role=member.role)
            return Response({"decision": consensus})
        if action == "accept":
            if app.decision not in {"Approved", "Conditional approval"}:
                raise ValidationError({"decision": "Borrower acceptance requires an approved decision."})
            app.borrower_acceptance_reference = str(request.data.get("acceptanceReference", "")).strip()
            if not app.borrower_acceptance_reference:
                raise ValidationError({"acceptanceReference": "Provide the borrower acceptance reference."})
            app.borrower_accepted_at = timezone.now()
            app.save(update_fields=["borrower_acceptance_reference", "borrower_accepted_at", "updated_at"])
            return Response({"accepted": True, "reference": app.borrower_acceptance_reference})
        if action == "facility_readiness":
            app.security_status = request.data.get("securityStatus", app.security_status)
            app.escrow_status = request.data.get("escrowStatus", app.escrow_status)
            app.security_notes = request.data.get("securityNotes", app.security_notes)
            app.escrow_notes = request.data.get("escrowNotes", app.escrow_notes)
            app.save(update_fields=["security_status", "escrow_status", "security_notes", "escrow_notes", "updated_at"])
            return Response({"securityStatus": app.security_status, "escrowStatus": app.escrow_status})
        if action == "activate":
            offer = app.offers.order_by("-version").first()
            coverage = FinanceInsuranceCover.objects.filter(application=app, status="Verified", expiry__gte=date.today()).exists()
            verified_passport = bool(tx.passport) and all(item.get("status") == "Verified" for item in tx.passport)
            available = member.institution.approved_capital or Decimal("0.00")
            committed = FinanceFacility.objects.filter(application__institution=member.institution, status=FinanceFacility.Status.ACTIVE).aggregate(total=models.Sum("amount"))["total"] or Decimal("0.00")
            reasons = []
            if app.decision not in {"Approved", "Conditional approval"}: reasons.append("No positive committee decision.")
            if not app.borrower_accepted_at: reasons.append("Borrower acceptance is missing.")
            if tx.commercial_commitment != "Binding purchase agreement": reasons.append("A binding purchase agreement is required.")
            if not verified_passport: reasons.append("Passport evidence must all be Verified.")
            if not coverage: reasons.append("Current verified insurance is required.")
            if app.escrow_status != "Ready": reasons.append("Escrow is not ready.")
            if app.security_status != "Recorded": reasons.append("Security interest is not recorded.")
            if not offer or offer.amount > available - committed: reasons.append("Approved capital is insufficient.")
            if app.decision == "Conditional approval" and not app.conditions_reviewed: reasons.append("Conditional approval requirements have not been reviewed.")
            if FinanceFacility.objects.filter(application=app).exists(): reasons.append("A facility already exists.")
            if reasons: raise ValidationError({"activation": reasons})
            facility = FinanceFacility.objects.create(application=app, offer=offer, amount=offer.amount, maturity_date=date.today() + timedelta(days=offer.tenor_days), security_status=app.security_status, escrow_status=app.escrow_status)
            tx.status = FinanceTransaction.Status.EXECUTION
            tx.save(update_fields=["status", "updated_at"])
            return Response({"facilityId": str(facility.id), "status": facility.status}, status=201)
        if action == "reserve":
            facility = get_object_or_404(FinanceFacility, application=app, status=FinanceFacility.Status.ACTIVE)
            amount = Decimal(str(request.data.get("amount", "0")))
            if amount <= 0 or amount > facility.amount:
                raise ValidationError({"amount": "Reserve must be positive and within the facility."})
            facility.reserved_amount = amount
            facility.save(update_fields=["reserved_amount", "updated_at"])
            return Response({"reservedAmount": str(amount)})
        if action == "disbursement_request":
            facility = get_object_or_404(FinanceFacility, application=app, status=FinanceFacility.Status.ACTIVE)
            cover = FinanceInsuranceCover.objects.filter(application=app, status="Verified", expiry__gte=date.today()).exists()
            if not cover or tx.exception or app.security_status == "Shortfall":
                raise ValidationError({"facility": "Valid insurance, sufficient collateral and no open exception are required."})
            sector = str(request.data.get("sector", ""))
            amount = Decimal(str(request.data.get("amount", "0")))
            cost = tx.costs.filter(sector=sector, approved=True).aggregate(total=models.Sum(models.F("quantity") * models.F("unit_cost") * models.F("exchange_rate")))["total"] or Decimal("0")
            existing = facility.disbursements.exclude(status=FinanceDisbursement.Status.REJECTED)
            requested_total = existing.aggregate(total=models.Sum("amount"))["total"] or Decimal("0")
            sector_total = existing.filter(sector=sector).aggregate(total=models.Sum("amount"))["total"] or Decimal("0")
            evidence = next((e for e in tx.passport if e.get("reference") == request.data.get("evidenceReference") and e.get("status") == "Verified"), None)
            if amount <= 0 or requested_total + amount > facility.amount or sector_total + amount > cost or requested_total + amount > facility.reserved_amount or not evidence:
                raise ValidationError({"disbursement": "Amount, sector budget, reserve or evidence is not valid."})
            item = FinanceDisbursement.objects.create(facility=facility, sector=sector, amount=amount, beneficiary=request.data.get("beneficiary", ""), evidence_reference=request.data["evidenceReference"], maker=request.user)
            return Response({"id": str(item.id), "status": item.status}, status=201)
        if action == "disbursement_check":
            item = get_object_or_404(FinanceDisbursement.objects.select_for_update().select_related("facility", "maker"), pk=request.data.get("disbursementId"), facility__application=app)
            decision = request.data.get("decision")
            reviewable_statuses = {FinanceDisbursement.Status.PENDING, FinanceDisbursement.Status.RETURNED, FinanceDisbursement.Status.APPROVED}
            if item.status not in reviewable_statuses:
                raise ValidationError({"disbursement": "Only pending, returned or approved disbursements can be checked."})
            if item.status == FinanceDisbursement.Status.APPROVED and decision not in {"pay", "return", "reject"}:
                raise ValidationError({"decision": "An approved disbursement may be paid, returned or rejected."})
            if item.status == FinanceDisbursement.Status.APPROVED and decision == "pay" and not item.approved_amount:
                raise ValidationError({"disbursement": "The approved payout amount is missing."})
            if decision == "pay" and app.security_status == "Shortfall":
                raise ValidationError({"facility": "A collateral shortfall must be resolved before payout."})
            if item.maker_id == request.user.id:
                raise PermissionDenied("The maker cannot approve their own disbursement.")
            authority_amount = item.approved_amount if item.status == FinanceDisbursement.Status.APPROVED else item.amount
            if not member.authority_expires_at or member.authority_expires_at <= timezone.now() or member.authority_limit < authority_amount:
                raise PermissionDenied("You do not have enough current authority for this disbursement.")
            step_up_error = finance_step_up_error_response(request.user, request.data.get("mfaCode"))
            if step_up_error:
                return step_up_error
            if decision not in {"pay", "reject", "return", "approve_smaller"}:
                raise ValidationError({"decision": "Choose pay, reject, return or approve_smaller."})
            previously_approved = item.status == FinanceDisbursement.Status.APPROVED
            item.checker = request.user
            if decision == "approve_smaller":
                item.approved_amount = Decimal(str(request.data.get("approvedAmount", "0")))
                if item.approved_amount <= 0 or item.approved_amount > item.amount:
                    raise ValidationError({"approvedAmount": "Choose a positive amount no greater than the request."})
            elif decision == "pay" and previously_approved:
                # Preserve the checker's smaller approval; payment settles that amount.
                pass
            else:
                item.approved_amount = item.amount if decision == "pay" else None
            item.status = {"pay": FinanceDisbursement.Status.PAID, "reject": FinanceDisbursement.Status.REJECTED, "return": FinanceDisbursement.Status.RETURNED, "approve_smaller": FinanceDisbursement.Status.APPROVED}[decision]
            item.notes = request.data.get("notes", "")
            item.save(update_fields=["checker", "status", "approved_amount", "notes", "updated_at"])
            return Response({"id": str(item.id), "status": item.status})
        if action == "collateral":
            try:
                valuation = Decimal(str(request.data.get("valuation", "")))
                valuation_date = date.fromisoformat(str(request.data.get("valuationDate", date.today().isoformat())))
            except (InvalidOperation, TypeError, ValueError):
                raise ValidationError({"collateral": "Provide a valid valuation and valuation date."})
            if not valuation.is_finite() or valuation <= 0:
                raise ValidationError({"valuation": "Valuation must be a finite amount above zero."})
            coll = FinanceCollateral.objects.update_or_create(application=app, defaults={"transaction": tx, "asset": request.data.get("asset", ""), "owner": request.data.get("owner", ""), "valuation": valuation, "valuation_date": valuation_date, "security_status": "Pending", "encumbrances": request.data.get("encumbrances", "")})[0]
            facility = FinanceFacility.objects.filter(application=app).first()
            compared = facility.amount if facility else tx.financing_need
            if coll.valuation < compared:
                app.security_status = "Shortfall"
            else:
                app.security_status = "Pending"
            app.save(update_fields=["security_status", "updated_at"])
            return Response({"id": str(coll.id), "loanToValue": str((compared / coll.valuation) if coll.valuation else Decimal("0")), "securityStatus": app.security_status})
        if action == "insurance":
            cover = FinanceInsuranceCover.objects.update_or_create(application=app, defaults={"transaction": tx, "insurer": request.data.get("insurer", ""), "policy": request.data.get("policy", ""), "coverage": request.data.get("coverage", 0), "expiry": request.data.get("expiry", date.today()), "beneficiary": request.data.get("beneficiary", ""), "exclusions": request.data.get("exclusions", ""), "deductible": request.data.get("deductible", 0), "status": "Pending", "submitted_by": request.user, "reviewed_by": None, "reviewed_at": None, "review_reason": ""})[0]
            return Response({"id": str(cover.id), "status": cover.status})
        if action == "insurance_review":
            cover = get_object_or_404(FinanceInsuranceCover.objects.select_for_update(), application=app)
            if cover.status != "Pending":
                raise ValidationError({"insurance": "Only pending insurance evidence can be reviewed."})
            if cover.submitted_by_id == request.user.id:
                raise PermissionDenied("The submitter cannot verify their own insurance evidence.")
            outcome = request.data.get("outcome")
            reason = str(request.data.get("reason", "")).strip()
            if outcome not in {"Verified", "Rejected"} or not reason:
                raise ValidationError({"insurance": "Choose Verified or Rejected and provide a review reason."})
            step_up_error = finance_step_up_error_response(request.user, request.data.get("mfaCode"))
            if step_up_error:
                return step_up_error
            cover.status, cover.reviewed_by, cover.reviewed_at, cover.review_reason = outcome, request.user, timezone.now(), reason
            cover.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_reason", "updated_at"])
            finance_audit(request.user, member.institution, "insurance.cover_reviewed", "FinanceInsuranceCover", cover, new_value={"status": outcome}, reason=reason, role=member.role)
            return Response({"id": str(cover.id), "status": cover.status})
        if action in {"buyer_proceeds", "repayment", "reconcile"}:
            facility = get_object_or_404(FinanceFacility, application=app)
            kind = {"buyer_proceeds": FinanceSettlementRecord.Kind.BUYER_PROCEEDS, "repayment": None, "reconcile": FinanceSettlementRecord.Kind.OTHER}[action]
            amount = Decimal(str(request.data.get("amount", "0")))
            if amount < 0:
                raise ValidationError({"amount": "Amount cannot be negative."})
            if action == "buyer_proceeds":
                if FinanceSettlementRecord.objects.filter(facility=facility, kind=kind).exists() or amount > tx.commercial_value:
                    raise ValidationError({"amount": "Buyer proceeds can be recorded once and cannot exceed commercial value."})
                tx.status = FinanceTransaction.Status.SETTLEMENT
                tx.save(update_fields=["status", "updated_at"])
                item = FinanceSettlementRecord.objects.create(facility=facility, kind=kind, amount=amount, reference=request.data.get("reference", ""), recorded_by=request.user)
            elif action == "reconcile":
                if not request.data.get("contractualBasis"):
                    raise ValidationError({"contractualBasis": "Provide the written contractual basis."})
                item = FinanceSettlementRecord.objects.create(facility=facility, kind=kind, amount=amount, reference=request.data.get("reference", ""), contractual_basis=request.data["contractualBasis"], recorded_by=request.user)
            else:
                principal = Decimal(str(request.data.get("principal", "0")))
                charges = Decimal(str(request.data.get("charges", "0")))
                offer = app.offers.order_by("-version").first()
                charge_due = offer.amount * (offer.annual_pricing_percent * offer.tenor_days / Decimal("36500") + offer.fee_percent / Decimal("100"))
                prev_principal = facility.settlement_records.filter(kind=FinanceSettlementRecord.Kind.PRINCIPAL).aggregate(t=models.Sum("amount"))["t"] or Decimal("0")
                prev_charges = facility.settlement_records.filter(kind=FinanceSettlementRecord.Kind.CHARGES).aggregate(t=models.Sum("amount"))["t"] or Decimal("0")
                proceeds = facility.settlement_records.filter(kind=FinanceSettlementRecord.Kind.BUYER_PROCEEDS).aggregate(t=models.Sum("amount"))["t"] or Decimal("0")
                allocated = facility.settlement_records.exclude(kind=FinanceSettlementRecord.Kind.BUYER_PROCEEDS).aggregate(t=models.Sum("amount"))["t"] or Decimal("0")
                if principal < 0 or charges < 0 or prev_principal + principal > offer.amount or prev_charges + charges > charge_due or allocated + principal + charges > proceeds:
                    raise ValidationError({"repayment": "Repayment exceeds principal, charges due or unallocated proceeds."})
                FinanceSettlementRecord.objects.create(facility=facility, kind=FinanceSettlementRecord.Kind.PRINCIPAL, amount=principal, reference=request.data.get("reference", ""), recorded_by=request.user)
                item = FinanceSettlementRecord.objects.create(facility=facility, kind=FinanceSettlementRecord.Kind.CHARGES, amount=charges, reference=request.data.get("reference", ""), recorded_by=request.user)
            return Response({"id": str(item.id)})
        if action == "close":
            facility = get_object_or_404(FinanceFacility, application=app)
            records = facility.settlement_records.all()
            proceeds = records.filter(kind=FinanceSettlementRecord.Kind.BUYER_PROCEEDS).aggregate(t=models.Sum("amount"))["t"] or Decimal("0")
            allocated = records.exclude(kind=FinanceSettlementRecord.Kind.BUYER_PROCEEDS).aggregate(t=models.Sum("amount"))["t"] or Decimal("0")
            if not proceeds or proceeds != allocated or tx.exception or app.status == FinanceTransactionApplication.Status.FURTHER_INFO:
                raise ValidationError({"closure": "Proceeds must exist and be fully allocated, with no exception or dispute."})
            facility.status = FinanceFacility.Status.CLOSED
            facility.save(update_fields=["status", "updated_at"])
            tx.status = FinanceTransaction.Status.COMPLETED
            tx.save(update_fields=["status", "updated_at"])
            return Response({"status": tx.status})
        raise ValidationError({"action": "Unknown finance transaction action."})


class InvoiceViewSet(viewsets.ModelViewSet):
    serializer_class = InvoiceSerializer
    permission_classes = [IsAuthenticated, IsFinanceParticipant]

    def get_queryset(self):
        user = self.request.user
        qs = Invoice.objects.select_related("seller_organisation", "buyer_organisation").prefetch_related("payments")
        if user.is_staff or user.is_superuser or _is_regulator(user):
            return qs
        org_ids = party_organisation_ids(user)
        return qs.filter(models_q(org_ids))

    def perform_create(self, serializer):
        seller_id = serializer.validated_data["seller_organisation"].id
        if not can_write_for_seller(self.request.user, seller_id):
            raise PermissionDenied("Only seller finance administrators or Beldium staff may issue invoices.")
        serializer.save(created_by=self.request.user, status=InvoiceStatus.ISSUED, issued_at=timezone.now())

    @action(detail=False, methods=["get"], url_path="outstanding")
    def outstanding(self, request):
        """Invoices that still have a balance, oldest first, with balance and age.

        Same visibility as the invoice list. Optional ``?currency=USD``.
        Totals are per currency because balances in different currencies cannot be added.
        """
        qs = self.get_queryset().exclude(
            status__in=[InvoiceStatus.DRAFT, InvoiceStatus.PAID, InvoiceStatus.CANCELLED]
        )
        currency = request.query_params.get("currency")
        if currency:
            qs = qs.filter(currency=currency.upper())
        rows = [inv for inv in qs.order_by("issued_at", "created_at") if inv.balance > 0]
        totals = OrderedDict()
        for inv in rows:
            totals[inv.currency] = totals.get(inv.currency, Decimal("0.00")) + inv.balance
        page = self.paginate_queryset(rows)
        data = self.get_serializer(page if page is not None else rows, many=True).data
        payload = OrderedDict(
            count=len(rows),
            totals_by_currency={cur: str(total) for cur, total in totals.items()},
            results=data,
        )
        return Response(payload)


class PaymentViewSet(viewsets.ModelViewSet):
    serializer_class = PaymentSerializer
    permission_classes = [IsAuthenticated, IsFinanceParticipant]

    def get_queryset(self):
        user = self.request.user
        qs = Payment.objects.select_related("invoice")
        if user.is_staff or user.is_superuser or _is_regulator(user):
            return qs
        org_ids = party_organisation_ids(user)
        return qs.filter(models_q(org_ids, prefix="invoice__"))

    def perform_create(self, serializer):
        invoice = serializer.validated_data["invoice"]
        if not can_write_for_seller(self.request.user, invoice.seller_organisation_id):
            raise PermissionDenied("Only seller finance administrators or Beldium staff may record payments.")
        serializer.save(recorded_by=self.request.user, status="cleared", received_at=timezone.now())


def models_q(org_ids, prefix=""):
    from django.db.models import Q

    return Q(**{f"{prefix}seller_organisation_id__in": org_ids}) | Q(**{f"{prefix}buyer_organisation_id__in": org_ids})


class FinanceComplianceCasesView(FinanceComplianceCaseView):
    http_method_names = ["get", "post", "head", "options"]

    @extend_schema(operation_id="finance_compliance_case_list")
    def get(self, request):
        return super().get(request)

    @extend_schema(operation_id="finance_compliance_case_actions")
    def post(self, request):
        return super().post(request)


class FinanceComplianceCaseDetailView(FinanceComplianceCaseView):
    http_method_names = ["get", "post", "head", "options"]

    @extend_schema(operation_id="finance_compliance_case_retrieve")
    def get(self, request, case_id):
        return super().get(request, case_id)

    @extend_schema(operation_id="finance_compliance_case_action")
    def post(self, request, case_id):
        return super().post(request, case_id)


class FinanceProductListView(FinanceProductView):
    http_method_names = ["get", "post", "head", "options"]

    @extend_schema(operation_id="finance_product_list")
    def get(self, request, institution_id):
        return super().get(request, institution_id)

    @extend_schema(operation_id="finance_product_create")
    def post(self, request, institution_id):
        return super().post(request, institution_id)


class FinanceProductDetailView(FinanceProductView):
    http_method_names = ["get", "patch", "head", "options"]

    @extend_schema(operation_id="finance_product_retrieve")
    def get(self, request, institution_id, product_id):
        institution_id = finance_institution_pk(institution_id)
        finance_member_for(request.user, institution_id, "view")
        product = get_object_or_404(FinanceProduct, pk=product_id, institution_id=institution_id)
        return Response(FinanceProductView.serialize(product))

    @extend_schema(operation_id="finance_product_update")
    def patch(self, request, institution_id, product_id):
        return super().patch(request, institution_id, product_id)


class FinanceTransactionListView(FinanceTransactionsView):
    http_method_names = ["get", "head", "options"]

    @extend_schema(operation_id="finance_transaction_list")
    def get(self, request):
        return super().get(request)


class FinanceTransactionDetailView(FinanceTransactionsView):
    http_method_names = ["get", "head", "options"]

    @extend_schema(operation_id="finance_transaction_retrieve")
    def get(self, request, transaction_id):
        return super().get(request, transaction_id)
