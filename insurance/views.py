from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework import status
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import PermissionDenied
from common.exceptions import AppError
from accounts import mfa
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction, models
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from pathlib import Path
from datetime import date
from decimal import Decimal, InvalidOperation
from datetime import timedelta
import hashlib
import re
import secrets

from common.scanning import inspect_upload, disguised
from insurance.models import (
    InsuranceApplication, InsuranceApplicationDocument, InsuranceApplicationStatus,
    InsuranceInstitutionProfile, InsuranceProfessionalProfile,
)
from organisations.models import Organisation, OrganisationMembership, MembershipRole

from insurance.models import (
    CLASSIFICATION_FAMILY, InsuranceClassification, InsuranceFamily,
    InsuranceInstitutionProfile, InsuranceProfessionalProfile, InsuranceProfession, InsuranceRole,
    InsuranceInstitutionMember, InsuranceInvitation, InsuranceAuthorityProposal,
    InsuranceOpportunity, InsuranceQuote, InsurancePolicy, InsuranceClaim,
    InsuranceComplianceCase, InsuranceReviewerAppointment, InsuranceAuditEvent,
    InsuranceReinsurancePlacement, InsurancePremiumRecord, InsurancePolicyEndorsement,
    InsuranceClaimPayment, InsurancePortfolioSnapshot, InsuranceComplianceAppeal,
    InsuranceMonitoringEvent, InsuranceRuleVersion,
)


INSURANCE_ACTION_ROLES = {
    "invite": {InsuranceRole.ADMIN}, "membership": {InsuranceRole.ADMIN},
    "quote": {InsuranceRole.UNDERWRITER, InsuranceRole.SENIOR_UNDERWRITER, InsuranceRole.BROKER, InsuranceRole.AGENT},
    "bind": {InsuranceRole.SENIOR_UNDERWRITER, InsuranceRole.EXECUTIVE},
    "policy": {InsuranceRole.POLICY_ADMIN, InsuranceRole.SENIOR_UNDERWRITER},
    "claim": {InsuranceRole.CLAIMS, InsuranceRole.LOSS_ADJUSTER},
    "claim_approve": {InsuranceRole.CLAIMS_APPROVER},
    "finance": {InsuranceRole.FINANCE}, "reinsurance": {InsuranceRole.REINSURANCE},
    "view": set(),
}


def insurance_member_for(user, institution_id, action="view"):
    member = InsuranceInstitutionMember.objects.select_related("institution").filter(
        user=user, institution_id=institution_id, status=InsuranceInstitutionMember.Status.ACTIVE,
    ).first()
    if not member:
        raise PermissionDenied("You do not have an active membership in this insurance institution.")
    if action != "view" and member.role not in INSURANCE_ACTION_ROLES.get(action, set()):
        raise PermissionDenied("Your insurance institution role cannot perform this action.")
    if member.institution.status not in {InsuranceInstitutionProfile.Status.APPROVED, InsuranceInstitutionProfile.Status.CONDITIONALLY_APPROVED} and action not in {"view"}:
        raise PermissionDenied("This institution is not currently authorised for operational actions.")
    return member


def insurance_audit(actor, action, record, institution=None, detail=None):
    return InsuranceAuditEvent.objects.create(actor=actor, institution=institution, action=action,
        record_type=record.__class__.__name__, record_id=str(record.pk), detail=detail or {})


INSURANCE_REVIEWER_ROLES = {
    "intake": "Insurance Compliance Intake Officer",
    "reviewer": "Insurance Compliance Reviewer",
    "senior": "Senior Insurance Compliance Approver",
    "appeals": "Insurance Appeals Officer",
    "auditor": "Insurance Compliance Auditor",
}


def _active_insurance_appointments(user, role=None):
    qs = InsuranceReviewerAppointment.objects.filter(reviewer=user, status="Active")
    return qs.filter(role=role) if role else qs


def _insurance_case_in_scope(user, case, roles=None):
    if (user.is_staff or user.is_superuser) and roles is None:
        return True
    appointments = _active_insurance_appointments(user)
    if roles:
        appointments = appointments.filter(role__in=roles)
    for appointment in appointments:
        if appointment.scope_all_cases or str(case.pk) in (appointment.case_ids or []):
            return True
    return False


def _insurance_step_up_error(user, code):
    device = mfa.confirmed_device(user)
    if device is None:
        return Response({"detail": "Set up two-step sign-in before making this decision."}, status=403)
    try:
        mfa.verify(device, code)
    except AppError as exc:
        return Response({"detail": exc.message, "code": exc.code}, status=exc.status_code)
    return None


class InsuranceCatalogueView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({
            "sector": "insurance",
            "classifications": [
                {"name": value, "family": CLASSIFICATION_FAMILY[value]}
                for value, _label in InsuranceClassification.choices
            ],
            "rolesByClassification": {value: permitted_insurance_roles(value) for value, _label in InsuranceClassification.choices},
            "families": [value for value, _label in InsuranceFamily.choices],
            "professions": [value for value, _label in InsuranceProfession.choices],
        })


class InsuranceProfessionalProfileView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = InsuranceProfessionalProfile.objects.filter(user=request.user).first()
        return Response(None if not profile else {"profession": profile.profession, "status": profile.status})

    def post(self, request):
        profession = request.data.get("profession")
        if profession not in InsuranceProfession.values:
            raise serializers.ValidationError({"profession": "Choose a supported insurance profession."})
        profile, created = InsuranceProfessionalProfile.objects.get_or_create(
            user=request.user, defaults={"profession": profession},
        )
        if not created and profile.profession != profession:
            if profile.status != InsuranceProfessionalProfile.Status.DRAFT:
                raise serializers.ValidationError({"profession": "A submitted professional profile cannot be changed."})
            profile.profession = profession
            profile.save(update_fields=["profession", "updated_at"])
        return Response({"profession": profile.profession, "status": profile.status}, status=201 if created else 200)


class InsuranceInstitutionProfileView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = InsuranceInstitutionProfile.objects.filter(
            organisation__memberships__user=request.user, organisation__memberships__is_active=True,
        ).select_related("organisation").first()
        if not profile:
            return Response(None)
        return Response({"organisationId": str(profile.organisation_id), "name": profile.organisation.name,
                         "classification": profile.classification, "family": profile.family, "status": profile.status})


INSTITUTION_STEP_KEYS = ["representative", "classification", "corporate", "regulatory", "scope", "capacity", "technical", "governance", "documents", "personnel", "declarations", "submit"]
PROFESSIONAL_STEP_KEYS = ["profession", "identity", "experience", "documents", "declarations", "submit"]
COMMON_DOCS = [
    "Corporate registration certificate", "Constitutional documents", "Regulatory licence", "Tax registration evidence",
    "Ownership documentation", "Beneficial ownership documentation", "Directors and management register",
    "Authorised representative appointment", "Corporate governance policy", "Risk management policy",
    "Financial crime compliance policy", "Data protection policy", "Business continuity plan", "Institutional experience evidence",
]
FAMILY_DOCS = {
    "insurer": ["Insurance operating licence", "Approved insurance class authorisations", "Audited financial statements", "Capital adequacy reports", "Solvency reports", "Technical reserve reports", "Actuarial reports", "Underwriting policy", "Risk appetite statement", "Delegated underwriting authority framework", "Reinsurance treaty documentation", "Claims management policy", "Claims reserving methodology", "Historical claims performance reports", "Investment policy", "Liquidity management policy", "Regulatory reporting evidence"],
    "reinsurer": ["Reinsurance licence", "Approved reinsurance classes", "Audited financial statements", "Solvency information", "Financial strength reports", "Treaty underwriting policy", "Facultative underwriting policy", "Retrocession agreements", "Retention framework", "Risk accumulation policy", "Counterparty risk policy", "Claims recovery policy", "Delegated authority framework"],
    "broker": ["Insurance broking licence", "Professional qualification certificates", "Professional indemnity policy", "Client mandate procedures", "Insurer relationship agreements", "Placement policy", "Commission disclosure policy", "Client money policy", "Premium handling authorisation", "Complaints management policy", "Relevant professional experience"],
    "agent": ["Agency registration", "Insurer appointment letters", "Approved product schedules", "Delegated distribution authority", "Premium collection authorisation", "Professional training certificates", "Professional indemnity documentation"],
    "mga": ["Regulatory authorisations", "Insurer appointment agreements", "Binding authority agreements", "Delegated authority schedules", "Approved insurance classes", "Territorial authority", "Professional indemnity policy", "Audit procedures", "Reporting requirements", "Termination provisions"],
    "pool": ["Legal constitution", "Participation agreements", "Capacity allocation", "Risk sharing agreements", "Lead insurer appointment", "Reinsurance arrangements"],
    "professional": ["Professional licences", "Professional qualification certificates", "Professional membership evidence", "Professional indemnity policies", "Technical competency records", "Relevant experience evidence", "Professional references", "Technical methodologies", "Sample professional reports", "Quality assurance procedures", "Confidentiality policies", "Conflict of interest policies"],
    "claims": ["Regulatory authorisations", "Insurer appointment agreements", "Claims administration agreements", "Delegated authority schedules", "Professional indemnity policy", "Audit procedures", "Reporting requirements"],
}
PROFESSIONAL_DOCS = ["Identity document", "Professional qualification certificates", "Professional membership certificate", "Practising licence", "Curriculum vitae", "Relevant experience evidence", "Professional references", "Professional indemnity policy", "Continuing professional development records", "Technical competency certificates", "Sample professional reports"]
MANDATORY_CORE = re.compile(r"operating licence|broking licence|Reinsurance licence|Agency registration|Professional licences|Audited financial statements|Binding authority agreements|Claims administration agreements", re.I)


def insurance_doc_requirements(pathway, values):
    if pathway == InsuranceApplication.Pathway.PROFESSIONAL:
        return [{"name": name, "mandatory": i < 5} for i, name in enumerate(PROFESSIONAL_DOCS)]
    classification = values.get("classification", "")
    family = CLASSIFICATION_FAMILY.get(classification)
    if not family:
        return []
    names = list(dict.fromkeys(COMMON_DOCS + FAMILY_DOCS[family] + (["Foreign authorisation evidence"] if values.get("crossBorder") == "Yes" else [])))
    result = []
    for i, name in enumerate(names):
        mandatory = i < 4 or name == "Authorised representative appointment" or bool(MANDATORY_CORE.search(name))
        result.append({"name": name, "mandatory": mandatory})
    return result


def permitted_insurance_roles(classification):
    family = CLASSIFICATION_FAMILY.get(classification)
    base = [InsuranceRole.ADMIN, InsuranceRole.EXECUTIVE, InsuranceRole.COMPLIANCE, InsuranceRole.AUDITOR, InsuranceRole.LEGAL]
    roles = {
        "insurer": list(InsuranceRole.values), "pool": list(InsuranceRole.values),
        "reinsurer": base + [InsuranceRole.REINSURANCE, InsuranceRole.ACTUARIAL, InsuranceRole.PORTFOLIO_RISK, InsuranceRole.FINANCE],
        "broker": base + [InsuranceRole.BROKER, InsuranceRole.RELATIONSHIP, InsuranceRole.FINANCE],
        "agent": base + [InsuranceRole.AGENT, InsuranceRole.RELATIONSHIP],
        "mga": base + [InsuranceRole.UNDERWRITER, InsuranceRole.SENIOR_UNDERWRITER, InsuranceRole.CLAIMS, InsuranceRole.POLICY_ADMIN],
        "professional": base + ([InsuranceRole.LOSS_ADJUSTER] if classification == InsuranceClassification.LOSS_ADJUSTER else [InsuranceRole.SURVEYOR] if classification == InsuranceClassification.SURVEYOR else [InsuranceRole.ACTUARIAL]),
        "claims": base + [InsuranceRole.CLAIMS, InsuranceRole.LOSS_ADJUSTER, InsuranceRole.FINANCE],
    }
    return list(dict.fromkeys(roles.get(family, [])))


def _required_fields(pathway, step, values):
    if pathway == "institution":
        if step == 1:
            return ["full_legal_name", "job_title", "department"]
        if step == 2:
            return ["classification"]
        if step == 3:
            return ["legalName", "registration", "incorporationDate", "incorporationCountry", "address", "corporateEmail"]
        if step == 4:
            return ["regulator", "licenceCategory", "licence", "licenceEffective", "regScope"]
        if step == 5:
            return ["products", "sectors", "territories", "crossBorder"]
        if step in {6, 7, 8}:
            class_fields = {
                6: {"insurer": ["gross_underwriting_capacity", "net_retention", "capital_information"], "reinsurer": ["gross_capacity", "retention", "financial_strength"], "broker": ["professional_indemnity_arrangements", "client_money_arrangements", "premium_handling_authority"], "agent": ["appointing_insurer", "appointment_reference", "distribution_territory"], "mga": ["appointing_insurer", "binding_authority_agreement", "maximum_underwriting_limits"], "pool": ["lead_insurer", "participating_insurers", "capacity_allocations"], "professional": ["professional_indemnity_arrangements", "geographic_service_coverage", "qualified_personnel"], "claims": ["insurer_appointments", "claims_administration_agreement", "claims_authority_limits"]},
                7: {"insurer": ["risk_appetite", "underwriting_methodologies", "claims_management_capability"], "reinsurer": ["proportional_arrangements", "non_proportional_arrangements", "treaty_underwriting_methodology"], "broker": ["professional_qualifications", "client_mandate_procedures", "insurance_class_experience"], "agent": ["professional_qualifications", "training_records", "approved_products"], "mga": ["regulatory_authorisation", "reporting_obligations", "professional_indemnity_arrangements"], "pool": ["legal_constitution", "regulatory_recognition", "participation_agreements"], "professional": ["technical_qualifications", "technical_specialisations", "practising_authority"], "claims": ["claims_processing_procedures", "delegated_claims_functions", "insurance_classes_serviced"]},
            }
            family = CLASSIFICATION_FAMILY.get(values.get("classification", ""), "insurer")
            if step == 8:
                return ["shareholders_and_beneficial_owners", "directors_and_executive_management", "board_structure"]
            return class_fields[step][family]
    else:
        if step == 1:
            return ["profession"]
        if step == 2:
            return ["full_legal_name", "professional_qualification", "professional_registration"]
        if step == 3:
            return ["relevant_insurance_experience", "sector_specialisations", "geographic_service_coverage"]
    return []


class InsuranceApplicationView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def _application(self, request, pathway, create=True):
        if pathway not in InsuranceApplication.Pathway.values:
            raise serializers.ValidationError({"pathway": "Choose institution or professional."})
        app, created = InsuranceApplication.objects.get_or_create(applicant=request.user, pathway=pathway) if create else (InsuranceApplication.objects.filter(applicant=request.user, pathway=pathway).first(), False)
        return app

    def get(self, request):
        pathway = request.query_params.get("pathway", "institution")
        app = self._application(request, pathway)
        return Response(self._serialize(app))

    @transaction.atomic
    def patch(self, request):
        pathway = request.query_params.get("pathway", "institution")
        app = self._application(request, pathway)
        app = InsuranceApplication.objects.select_for_update().get(pk=app.pk)
        if app.status != InsuranceApplicationStatus.DRAFT:
            raise serializers.ValidationError({"status": "A submitted application cannot be edited."})
        try:
            step = int(request.data.get("step"))
        except (TypeError, ValueError):
            raise serializers.ValidationError({"step": "Provide a valid step number."})
        keys = INSTITUTION_STEP_KEYS if pathway == "institution" else PROFESSIONAL_STEP_KEYS
        if step < 1 or step > len(keys) - 1:
            raise serializers.ValidationError({"step": "Use a form step before submission."})
        data = request.data.get("data", {})
        if not isinstance(data, dict):
            raise serializers.ValidationError({"data": "Provide step data as an object."})
        identity_steps = (
            {"classification": 2, "legalName": 3, "registration": 3, "incorporationCountry": 3}
            if pathway == "institution" else
            {"profession": 1, "full_legal_name": 2, "professional_qualification": 2, "professional_registration": 2}
        )
        for field, owner_step in identity_steps.items():
            if field not in data:
                continue
            old, new = app.values.get(field), data[field]
            normalise = lambda value: " ".join(str(value or "").split()).casefold()
            if normalise(old) != normalise(new) and step != owner_step:
                raise serializers.ValidationError({field: "This identity field can only be changed in its application step."})
        if step == 11 and pathway == "institution" or step == 5 and pathway == "professional":
            declarations = request.data.get("declarations", app.declarations)
            if not isinstance(declarations, list) or len(declarations) != 8 or not all(value is True for value in declarations):
                raise serializers.ValidationError({"declarations": "Accept all eight declarations before submission."})
            app.declarations = declarations
        combined = {**app.values, **data}
        missing = [field for field in _required_fields(pathway, step, combined) if combined.get(field) in (None, "", [])]
        if missing:
            raise serializers.ValidationError({"fields": {field: "This field is required." for field in missing}})
        if pathway == "institution" and step == 2 and combined.get("classification") not in InsuranceClassification.values:
            raise serializers.ValidationError({"classification": "Choose a supported insurance classification."})
        if pathway == "professional" and step == 1 and combined.get("profession") not in InsuranceProfession.values:
            raise serializers.ValidationError({"profession": "Choose a supported insurance profession."})
        if pathway == "institution" and step == 3:
            self._refuse_duplicate(app, combined)
        personnel = app.personnel
        if pathway == "institution" and step == 10:
            personnel = request.data.get("personnel", app.personnel)
            if not isinstance(personnel, list):
                raise serializers.ValidationError({"personnel": "Proposed personnel must be a list."})
            allowed_roles = permitted_insurance_roles(combined.get("classification", ""))
            for person in personnel:
                if not isinstance(person, dict) or not all(str(person.get(key, "")).strip() for key in ("name", "email", "role")):
                    raise serializers.ValidationError({"personnel": "Each person needs a name, email and proposed role."})
                if person["role"] not in allowed_roles:
                    raise serializers.ValidationError({"personnel": "The proposed role is not available for this classification."})
        app.values = combined
        app.personnel = personnel
        step_key = keys[step - 1]
        if step_key not in app.completed_steps:
            app.completed_steps = [*app.completed_steps, step_key]
        app.current_step = step
        app.save(update_fields=["values", "personnel", "declarations", "completed_steps", "current_step", "updated_at"])
        return Response(self._serialize(app))

    @staticmethod
    def _refuse_duplicate(app, values):
        name = re.sub(r"\s+", "", str(values.get("legalName", ""))).casefold()
        registration = re.sub(r"\s+", "", str(values.get("registration", ""))).casefold()
        profiles = InsuranceInstitutionProfile.objects.select_related("organisation").exclude(status=InsuranceInstitutionProfile.Status.REJECTED)
        for profile in profiles:
            org = profile.organisation
            if (name and re.sub(r"\s+", "", org.name).casefold() == name) or (registration and re.sub(r"\s+", "", org.registration_number).casefold() == registration):
                raise serializers.ValidationError({"institution": "This institution already has an application. Ask its administrator to invite you instead."})
        for existing in InsuranceApplication.objects.filter(pathway="institution").exclude(pk=app.pk).exclude(status=InsuranceApplicationStatus.REJECTED):
            old = existing.values
            if (name and re.sub(r"\s+", "", str(old.get("legalName", ""))).casefold() == name) or (registration and re.sub(r"\s+", "", str(old.get("registration", ""))).casefold() == registration):
                raise serializers.ValidationError({"institution": "This institution already has an application. Ask its administrator to join instead."})

    @transaction.atomic
    def post(self, request):
        pathway = request.query_params.get("pathway", "institution")
        app = self._application(request, pathway)
        app = InsuranceApplication.objects.select_for_update().get(pk=app.pk)
        if app.status != InsuranceApplicationStatus.DRAFT:
            raise serializers.ValidationError({"status": "This application has already been submitted."})
        last_step = 11 if pathway == "institution" else 5
        keys = INSTITUTION_STEP_KEYS if pathway == "institution" else PROFESSIONAL_STEP_KEYS
        if not all(key in app.completed_steps for key in keys[:-1]):
            raise serializers.ValidationError({"steps": "Complete the application steps before submitting."})
        if len(app.declarations) != 8 or not all(value is True for value in app.declarations):
            raise serializers.ValidationError({"declarations": "Accept all eight declarations before submitting."})
        mandatory = [item["name"] for item in insurance_doc_requirements(pathway, app.values) if item["mandatory"]]
        current_docs = {doc.document_name for doc in app.document_versions.exclude(status__in=["Rejected", "Expired", "Replacement required"]).order_by("document_name", "-version")}
        # Only the latest version can satisfy a requirement.
        latest_docs = set()
        for doc_name in current_docs:
            latest = app.document_versions.filter(document_name=doc_name).order_by("-version").first()
            if latest and latest.status not in {"Rejected", "Expired", "Replacement required", "Superseded"}:
                latest_docs.add(doc_name)
        missing_docs = sorted(set(mandatory) - latest_docs)
        if missing_docs:
            raise serializers.ValidationError({"documents": {name: "Upload a current required document." for name in missing_docs}})
        now = timezone.now()
        if pathway == "institution":
            d = app.values
            org = Organisation.objects.create(
                name=d["legalName"], organisation_type="insurance_institution", registration_number=d.get("registration", ""),
                country=d.get("incorporationCountry", ""), tax_identifier=d.get("tax", ""), email=d.get("corporateEmail", ""),
                website=d.get("website", ""), address=d.get("address", ""), verification_status="under_review", submitted_at=now,
            )
            profile = InsuranceInstitutionProfile.objects.create(
                organisation=org, classification=d["classification"], status=InsuranceInstitutionProfile.Status.SUBMITTED,
            )
            OrganisationMembership.objects.create(organisation=org, user=request.user, role=MembershipRole.ADMIN, is_active=True)
            InsuranceInstitutionMember.objects.create(institution=profile, user=request.user, role=InsuranceRole.ADMIN,
                status=InsuranceInstitutionMember.Status.ACTIVE, appointment_evidence=["Applicant declaration in submitted institution application"])
            app.institution = profile
        else:
            profile, _ = InsuranceProfessionalProfile.objects.get_or_create(
                user=request.user, defaults={"profession": app.values["profession"], "status": InsuranceProfessionalProfile.Status.SUBMITTED},
            )
            if profile.status == InsuranceProfessionalProfile.Status.DRAFT:
                profile.profession = app.values["profession"]
                profile.status = InsuranceProfessionalProfile.Status.SUBMITTED
                profile.save(update_fields=["profession", "status", "updated_at"])
        app.status = InsuranceApplicationStatus.SUBMITTED
        app.reference = app.reference or f"INS-{now.year}-{secrets.token_hex(4).upper()}"
        app.status_history = [*app.status_history, {"status": InsuranceApplicationStatus.SUBMITTED, "at": now.isoformat(), "actor": str(request.user.pk)}]
        app.submitted_at = now
        app.current_step = last_step
        app.save(update_fields=["institution", "status", "status_history", "submitted_at", "reference", "current_step", "updated_at"])
        if request.user.email:
            portal = getattr(settings, "INSURANCE_PORTAL_URL", "https://insurance.beldium.com").rstrip("/")
            transaction.on_commit(lambda: send_mail("Insurance application received", f"Your application {app.reference} has been submitted for independent review.\n\nOpen the Insurance Hub: {portal}", settings.DEFAULT_FROM_EMAIL, [request.user.email], fail_silently=True))
        return Response(self._serialize(app), status=status.HTTP_200_OK)

    @staticmethod
    def _serialize(app):
        docs = {}
        for req in insurance_doc_requirements(app.pathway, app.values):
            versions = list(app.document_versions.filter(document_name=req["name"]).order_by("-version"))
            latest = versions[0] if versions else None
            docs[req["name"]] = {
                "mandatory": req["mandatory"], "version": latest.version if latest else 0,
                "status": latest.status if latest else "Missing",
                "versions": [{"id": str(doc.id), "version": doc.version, "status": doc.status,
                              "fileName": Path(doc.file.name).name, "fileSize": doc.file_size,
                              "mimeType": doc.mime_type, "sha256": doc.sha256, "uploadedAt": doc.created_at,
                              "downloadPath": f"/api/v1/insurance/applications/documents/{doc.id}/download/"}
                             for doc in versions],
            }
        return {"id": str(app.id), "pathway": app.pathway, "reference": app.reference, "step": app.current_step,
                "values": app.values, "documents": docs, "personnel": app.personnel, "declarations": app.declarations,
                "status": app.status, "statusHistory": app.status_history, "submittedAt": app.submitted_at,
                "institutionId": str(app.institution.organisation_id) if app.institution_id else None}


class InsuranceApplicationDocumentsView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    @transaction.atomic
    def post(self, request):
        pathway = request.query_params.get("pathway", "institution")
        app = get_object_or_404(InsuranceApplication.objects.select_for_update(), applicant=request.user, pathway=pathway)
        if app.status != InsuranceApplicationStatus.DRAFT:
            raise serializers.ValidationError({"status": "Documents on a submitted application require a desk request."})
        name = str(request.data.get("documentName", "")).strip()
        requirement = next((item for item in insurance_doc_requirements(pathway, app.values) if item["name"] == name), None)
        if not requirement:
            raise serializers.ValidationError({"documentName": "This document is not required for the application."})
        upload = request.FILES.get("file")
        if not upload:
            raise serializers.ValidationError({"file": "Choose a document to upload."})
        if upload.size < 1 or upload.size > 5 * 1024 * 1024:
            raise serializers.ValidationError({"file": "Files must be between 1 byte and 5 MB."})
        allowed = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
        extension = Path(upload.name).suffix.lower()
        inspection = inspect_upload(upload)
        if extension not in allowed or inspection["sniffed_type"] != allowed[extension] or disguised(upload.name, inspection["sniffed_type"]):
            raise serializers.ValidationError({"file": "Only matching PDF, JPEG, PNG or WebP files are supported."})
        if inspection["scan_status"] != "clean":
            raise serializers.ValidationError({"file": "Uploads are unavailable until malware scanning is connected."})
        upload.seek(0)
        previous = app.document_versions.filter(document_name=name).order_by("-version").first()
        if previous:
            previous.status = InsuranceApplicationDocument.Status.SUPERSEDED
            previous.save(update_fields=["status", "updated_at"])
        doc = InsuranceApplicationDocument.objects.create(
            application=app, document_name=name, version=(previous.version + 1 if previous else 1), file=upload,
            file_size=inspection["size"], mime_type=inspection["sniffed_type"], sha256=inspection["sha256"],
            uploaded_by=request.user, status=InsuranceApplicationDocument.Status.UPLOADED,
        )
        return Response({"id": str(doc.id), "documentName": name, "version": doc.version, "status": doc.status}, status=201)


class InsuranceApplicationDocumentDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, document_id):
        doc = get_object_or_404(InsuranceApplicationDocument.objects.select_related("application"), pk=document_id)
        if doc.application.applicant_id != request.user.id and not request.user.is_staff and not request.user.is_superuser:
            raise PermissionDenied("You cannot access this insurance evidence file.")
        return FileResponse(doc.file.open("rb"), as_attachment=True, filename=Path(doc.file.name).name, content_type=doc.mime_type)


class InsuranceInstitutionInvitationsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, institution_id):
        insurance_member_for(request.user, institution_id)
        return Response([{"id": str(x.id), "email": x.email, "role": x.role, "status": x.status, "expiresAt": x.expires_at}
                         for x in InsuranceInvitation.objects.filter(institution_id=institution_id)])

    def post(self, request, institution_id):
        member = insurance_member_for(request.user, institution_id, "invite")
        email, role = str(request.data.get("email", "")).strip().casefold(), request.data.get("role")
        if not email or role not in permitted_insurance_roles(member.institution.classification):
            raise serializers.ValidationError({"invitation": "Provide an email and a role permitted for this institution."})
        token = secrets.token_urlsafe(32)
        invitation = InsuranceInvitation.objects.create(institution=member.institution, email=email, role=role,
            token_hash=hashlib.sha256(token.encode()).hexdigest(), expires_at=timezone.now()+timedelta(days=7), invited_by=request.user)
        link = f"{settings.INSURANCE_PORTAL_URL.rstrip('/')}/onboarding?invitation={token}"
        send_mail("Insurance institution invitation", f"You have been invited as {role}. Accept using this link: {link}", settings.DEFAULT_FROM_EMAIL, [email], fail_silently=True)
        insurance_audit(request.user, "invitation.created", invitation, member.institution, {"role": role})
        return Response({"id": str(invitation.id), "status": invitation.status, "expiresAt": invitation.expires_at}, status=201)


class InsuranceInvitationAcceptView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        digest = hashlib.sha256(str(request.data.get("token", "")).encode()).hexdigest()
        invite = get_object_or_404(InsuranceInvitation.objects.select_for_update().select_related("institution"), token_hash=digest)
        if invite.status != InsuranceInvitation.Status.PENDING or invite.expires_at <= timezone.now():
            raise serializers.ValidationError({"invitation": "This invitation is no longer valid."})
        if not request.user.email_verified_at or request.user.email.casefold() != invite.email.casefold():
            raise PermissionDenied("Accept using the invited, verified email address.")
        evidence = request.data.get("appointmentEvidence", [])
        if not isinstance(evidence, list) or not evidence:
            raise serializers.ValidationError({"appointmentEvidence": "Provide appointment evidence before accepting the institutional role."})
        org_membership, _ = OrganisationMembership.objects.get_or_create(organisation=invite.institution.organisation, user=request.user,
            defaults={"role": MembershipRole.MEMBER, "is_active": True})
        member, created = InsuranceInstitutionMember.objects.get_or_create(institution=invite.institution, user=request.user,
            defaults={"role": invite.role, "status": InsuranceInstitutionMember.Status.PENDING, "appointment_evidence": evidence})
        if not created:
            raise serializers.ValidationError({"membership": "You already have a membership record for this institution."})
        invite.status, invite.accepted_by = InsuranceInvitation.Status.ACCEPTED, request.user
        invite.save(update_fields=["status", "accepted_by", "updated_at"])
        insurance_audit(request.user, "invitation.accepted", invite, invite.institution)
        return Response({"membershipId": str(member.id), "status": member.status}, status=201)


class InsuranceMembershipDecisionView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, member_id):
        member = get_object_or_404(InsuranceInstitutionMember.objects.select_for_update().select_related("institution"), pk=member_id)
        actor = insurance_member_for(request.user, member.institution_id, "membership")
        if request.user.id == member.user_id or member.status != InsuranceInstitutionMember.Status.PENDING:
            raise PermissionDenied("A pending member cannot approve their own membership.")
        if not member.appointment_evidence:
            raise serializers.ValidationError({"appointmentEvidence": "Attach appointment evidence before activating membership."})
        decision = request.data.get("decision")
        if decision not in {"approve", "reject"}:
            raise serializers.ValidationError({"decision": "Choose approve or reject."})
        member.status = InsuranceInstitutionMember.Status.ACTIVE if decision == "approve" else InsuranceInstitutionMember.Status.REVOKED
        member.save(update_fields=["status", "updated_at"])
        insurance_audit(request.user, "membership.decided", member, member.institution, {"status": member.status, "reason": request.data.get("reason", "")})
        return Response({"id": str(member.id), "status": member.status, "decidedByRole": actor.role})


class InsuranceAuthorityView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, institution_id):
        actor = insurance_member_for(request.user, institution_id, "membership")
        target = get_object_or_404(InsuranceInstitutionMember, pk=request.data.get("memberId"), institution_id=institution_id, status=InsuranceInstitutionMember.Status.ACTIVE)
        if target.user_id == request.user.id:
            raise PermissionDenied("You cannot propose delegated authority for yourself.")
        try:
            amount = Decimal(str(request.data.get("amount")))
            expiry = date.fromisoformat(str(request.data.get("expiresAt"))[:10])
        except (TypeError, ValueError, InvalidOperation):
            raise serializers.ValidationError({"authority": "Provide a valid amount and expiry date."})
        if amount <= 0 or expiry <= timezone.localdate() or not str(request.data.get("reason", "")).strip():
            raise serializers.ValidationError({"authority": "Provide positive authority, a future expiry and a reason."})
        proposal = InsuranceAuthorityProposal.objects.create(institution_id=institution_id, recipient=target, amount=amount,
            expires_at=timezone.make_aware(__import__("datetime").datetime.combine(expiry, __import__("datetime").time.min)),
            reason=request.data["reason"], proposed_by=request.user)
        insurance_audit(request.user, "authority.proposed", proposal, actor.institution)
        return Response({"id": str(proposal.id), "status": proposal.status}, status=201)


class InsuranceOpportunityView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profiles = InsuranceInstitutionProfile.objects.filter(members__user=request.user, members__status=InsuranceInstitutionMember.Status.ACTIVE)
        qs = InsuranceOpportunity.objects.filter(status=InsuranceOpportunity.Status.OPEN)
        if not request.user.is_staff and not request.user.is_superuser:
            qs = qs.filter(models.Q(invited_institutions__in=profiles) | models.Q(invited_institutions__isnull=True)).distinct()
        return Response([{"id": str(o.id), "reference": o.transaction_reference, "payload": o.payload, "status": o.status}
                         for o in qs.order_by("created_at")])

    def post(self, request):
        if not request.user.is_staff and not request.user.is_superuser:
            raise PermissionDenied("Only the authorised sector integration can publish insurance opportunities.")
        event_id, reference = str(request.data.get("sourceEventId", "")).strip(), str(request.data.get("transactionReference", "")).strip()
        payload = request.data.get("transaction")
        if not event_id or not reference or not isinstance(payload, dict):
            raise serializers.ValidationError({"event": "Provide a source event id, transaction reference and payload."})
        opportunity, created = InsuranceOpportunity.objects.get_or_create(source_event_id=event_id,
            defaults={"transaction_reference": reference, "payload": payload})
        if not created and opportunity.transaction_reference != reference:
            raise serializers.ValidationError({"sourceEventId": "An event id cannot be reused for a different transaction."})
        return Response({"id": str(opportunity.id), "status": opportunity.status}, status=201 if created else 200)


class InsuranceQuoteView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, opportunity_id):
        opportunity = get_object_or_404(InsuranceOpportunity, pk=opportunity_id)
        members = InsuranceInstitutionMember.objects.filter(user=request.user, status=InsuranceInstitutionMember.Status.ACTIVE, institution__in=opportunity.invited_institutions.all())
        if not members.exists() and not request.user.is_staff and not request.user.is_superuser:
            raise PermissionDenied("This opportunity is not available to your institution.")
        qs = opportunity.quotes.all() if request.user.is_staff or request.user.is_superuser else opportunity.quotes.filter(institution__in=members.values("institution_id"))
        return Response([{"id": str(q.id), "institutionId": str(q.institution_id), "currency": q.currency, "premium": str(q.premium), "limit": str(q.limit), "deductible": str(q.deductible), "status": q.status, "validUntil": q.valid_until} for q in qs])

    def post(self, request, opportunity_id):
        institution_id = request.data.get("institutionId")
        actor = insurance_member_for(request.user, institution_id, "quote")
        opportunity = get_object_or_404(InsuranceOpportunity, pk=opportunity_id, status=InsuranceOpportunity.Status.OPEN)
        if opportunity.invited_institutions.exists() and not opportunity.invited_institutions.filter(pk=institution_id).exists():
            raise PermissionDenied("Your institution was not invited to quote this opportunity.")
        try:
            premium, limit, deductible = (Decimal(str(request.data.get(k, 0))) for k in ("premium", "limit", "deductible"))
            valid_until = date.fromisoformat(str(request.data.get("validUntil")))
        except (TypeError, ValueError, InvalidOperation):
            raise serializers.ValidationError({"quote": "Provide valid amounts and a validity date."})
        currency = str(request.data.get("currency", "")).upper()
        if currency not in {"USD", "NGN"} or min(premium, limit, deductible) < 0 or premium <= 0 or limit <= 0 or valid_until < timezone.localdate():
            raise serializers.ValidationError({"quote": "Quote terms must use USD or NGN, positive premium/limit and a future validity date."})
        quote = InsuranceQuote.objects.create(opportunity=opportunity, institution=actor.institution, currency=currency,
            premium=premium, limit=limit, deductible=deductible, terms=request.data.get("terms", {}), valid_until=valid_until,
            status=InsuranceQuote.Status.SUBMITTED, created_by=request.user)
        opportunity.status = InsuranceOpportunity.Status.QUOTED
        opportunity.save(update_fields=["status", "updated_at"])
        insurance_audit(request.user, "quote.submitted", quote, actor.institution)
        return Response({"id": str(quote.id), "status": quote.status}, status=201)


class InsurancePolicyView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, quote_id):
        quote = get_object_or_404(InsuranceQuote.objects.select_related("institution", "opportunity"), pk=quote_id)
        actor = insurance_member_for(request.user, quote.institution_id, "bind")
        if quote.status != InsuranceQuote.Status.SUBMITTED or quote.valid_until < timezone.localdate():
            raise serializers.ValidationError({"quote": "Only a current submitted quote can be bound."})
        if InsurancePolicy.objects.filter(quote__opportunity=quote.opportunity, status__in=[InsurancePolicy.Status.ISSUED, InsurancePolicy.Status.ACTIVE]).exists():
            raise serializers.ValidationError({"policy": "This opportunity already has a bound policy."})
        try:
            starts, ends = date.fromisoformat(str(request.data.get("startsOn"))), date.fromisoformat(str(request.data.get("endsOn")))
        except (TypeError, ValueError):
            raise serializers.ValidationError({"policy": "Provide valid coverage dates."})
        if ends <= starts or starts < timezone.localdate():
            raise serializers.ValidationError({"policy": "Coverage dates must be current and end after they start."})
        number = str(request.data.get("policyNumber", "")).strip()
        if not number:
            raise serializers.ValidationError({"policyNumber": "A policy number is required."})
        with transaction.atomic():
            policy = InsurancePolicy.objects.create(quote=quote, policy_number=number, currency=quote.currency, premium=quote.premium,
                limit=quote.limit, starts_on=starts, ends_on=ends, details=request.data.get("details", {}))
            InsurancePremiumRecord.objects.create(policy=policy, kind=InsurancePremiumRecord.Kind.DUE, amount=policy.premium,
                currency=policy.currency, reference=f"DUE-{policy.policy_number}", recorded_by=request.user)
            quote.status = InsuranceQuote.Status.ACCEPTED
            quote.save(update_fields=["status", "updated_at"])
            quote.opportunity.status = InsuranceOpportunity.Status.BOUND
            quote.opportunity.save(update_fields=["status", "updated_at"])
        insurance_audit(request.user, "policy.issued", policy, actor.institution)
        return Response({"id": str(policy.id), "policyNumber": policy.policy_number, "status": policy.status}, status=201)

    def patch(self, request, quote_id=None, policy_id=None):
        policy = get_object_or_404(InsurancePolicy.objects.select_related("quote__institution"), pk=policy_id)
        actor = insurance_member_for(request.user, policy.quote.institution_id, "policy")
        action = request.data.get("action")
        if action == "activate" and policy.status == InsurancePolicy.Status.ISSUED:
            if policy.starts_on > timezone.localdate():
                raise serializers.ValidationError({"policy": "A policy cannot activate before its coverage start date."})
            received = policy.premium_records.filter(kind=InsurancePremiumRecord.Kind.RECEIVED).aggregate(total=models.Sum("amount"))["total"] or Decimal("0")
            if received < policy.premium:
                raise serializers.ValidationError({"premium": "Record cleared premium payment before activating the policy."})
            policy.status = InsurancePolicy.Status.ACTIVE
        elif action == "suspend" and policy.status == InsurancePolicy.Status.ACTIVE:
            policy.status = InsurancePolicy.Status.SUSPENDED
        elif action == "cancel" and policy.status in {InsurancePolicy.Status.ISSUED, InsurancePolicy.Status.ACTIVE, InsurancePolicy.Status.SUSPENDED}:
            policy.status = InsurancePolicy.Status.CANCELLED
        else:
            raise serializers.ValidationError({"action": "This policy state transition is not available."})
        policy.save(update_fields=["status", "updated_at"])
        insurance_audit(request.user, f"policy.{action}", policy, actor.institution)
        return Response({"id": str(policy.id), "status": policy.status})


class InsuranceClaimView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, policy_id):
        policy = get_object_or_404(InsurancePolicy.objects.select_related("quote__institution"), pk=policy_id)
        insurance_member_for(request.user, policy.quote.institution_id)
        return Response([{"id": str(c.id), "reference": c.reference, "status": c.status, "amountClaimed": str(c.amount_claimed), "amountApproved": str(c.amount_approved) if c.amount_approved is not None else None, "reserve": str(c.reserve)} for c in policy.claims.all()])

    def post(self, request, policy_id):
        policy = get_object_or_404(InsurancePolicy.objects.select_related("quote__institution"), pk=policy_id)
        actor = insurance_member_for(request.user, policy.quote.institution_id, "claim")
        if policy.status != InsurancePolicy.Status.ACTIVE or not (policy.starts_on <= timezone.localdate() <= policy.ends_on):
            raise serializers.ValidationError({"policy": "Claims can only be notified against an active policy in its coverage period."})
        try:
            amount = Decimal(str(request.data.get("amountClaimed")))
        except (TypeError, InvalidOperation):
            raise serializers.ValidationError({"amountClaimed": "Provide a valid claim amount."})
        if amount <= 0:
            raise serializers.ValidationError({"amountClaimed": "Claim amount must be positive."})
        reference = str(request.data.get("reference", "")).strip() or f"CLM-{secrets.token_hex(6).upper()}"
        claim = InsuranceClaim.objects.create(policy=policy, reference=reference,
            amount_claimed=amount, currency=policy.currency, incident=request.data.get("incident", {}), created_by=request.user)
        insurance_audit(request.user, "claim.notified", claim, actor.institution)
        return Response({"id": str(claim.id), "status": claim.status}, status=201)


class InsuranceClaimDecisionView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, claim_id):
        claim = get_object_or_404(InsuranceClaim.objects.select_for_update().select_related("policy__quote__institution"), pk=claim_id)
        actor = insurance_member_for(request.user, claim.policy.quote.institution_id, "claim_approve")
        if claim.created_by_id == request.user.id or claim.status not in {InsuranceClaim.Status.NOTIFIED, InsuranceClaim.Status.ASSESSING, InsuranceClaim.Status.INFORMATION}:
            raise PermissionDenied("Claims require an independent authorised approver and an open claim.")
        decision = request.data.get("decision")
        if decision not in {"approve", "decline", "request_information"}:
            raise serializers.ValidationError({"decision": "Choose approve, decline or request_information."})
        if decision == "approve":
            try:
                amount = Decimal(str(request.data.get("amountApproved")))
            except (TypeError, InvalidOperation):
                raise serializers.ValidationError({"amountApproved": "Provide a valid approved amount."})
            if amount <= 0 or amount > claim.amount_claimed or amount > claim.policy.limit:
                raise serializers.ValidationError({"amountApproved": "Approved amount exceeds the claim or policy limit."})
            claim.amount_approved, claim.reserve, claim.status = amount, amount, InsuranceClaim.Status.APPROVED
        elif decision == "decline":
            claim.status, claim.reserve = InsuranceClaim.Status.DECLINED, Decimal("0")
        else:
            claim.status = InsuranceClaim.Status.INFORMATION
        claim.save(update_fields=["amount_approved", "reserve", "status", "updated_at"])
        insurance_audit(request.user, "claim.decision", claim, actor.institution, {"decision": decision, "reason": request.data.get("reason", "")})
        return Response({"id": str(claim.id), "status": claim.status})


class InsuranceComplianceCaseView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, case_id=None):
        if not (request.user.is_staff or request.user.is_superuser or _active_insurance_appointments(request.user).exists()):
            raise PermissionDenied("Insurance compliance access requires an active reviewer appointment.")
        cases = InsuranceComplianceCase.objects.select_related("application", "application__institution")
        if case_id:
            case = get_object_or_404(cases, pk=case_id)
            if not _insurance_case_in_scope(request.user, case):
                raise PermissionDenied("This case is outside your appointment scope.")
            return Response({"id": str(case.id), "applicationId": str(case.application_id), "status": case.status, "riskRating": case.risk_rating,
                             "conflicts": case.conflicts, "evidenceReviews": case.evidence_reviews, "assessments": case.assessments, "requests": case.requests, "decision": case.decision, "audit": case.audit})
        if not request.user.is_staff and not request.user.is_superuser:
            cases = [case for case in cases if _insurance_case_in_scope(request.user, case)]
        return Response([{"id": str(c.id), "applicationId": str(c.application_id), "status": c.status, "riskRating": c.risk_rating,
                          "conflicts": c.conflicts, "assessments": c.assessments, "requests": c.requests, "decision": c.decision} for c in cases])

    @transaction.atomic
    def post(self, request, case_id=None):
        if case_id is None:
            if not (request.user.is_staff or request.user.is_superuser):
                raise PermissionDenied("Only Beldium staff can open a compliance case.")
            application_id = request.data.get("applicationId")
            app = get_object_or_404(InsuranceApplication, pk=application_id, status__in=[InsuranceApplicationStatus.SUBMITTED, InsuranceApplicationStatus.INTAKE])
            case, created = InsuranceComplianceCase.objects.get_or_create(application=app)
            if created:
                app.status = InsuranceApplicationStatus.INTAKE
                app.save(update_fields=["status", "updated_at"])
            return Response({"id": str(case.id), "status": case.status}, status=201 if created else 200)
        case = get_object_or_404(InsuranceComplianceCase.objects.select_for_update(of=("self",)).select_related("application__institution"), pk=case_id)
        action = request.data.get("action")
        if action == "assign":
            if not (request.user.is_staff or request.user.is_superuser):
                raise PermissionDenied("Only Beldium staff can assign a case.")
            reviewer_id = request.data.get("reviewerId")
            appointment = InsuranceReviewerAppointment.objects.filter(
                reviewer_id=reviewer_id, status="Active", role__in=[INSURANCE_REVIEWER_ROLES["intake"], INSURANCE_REVIEWER_ROLES["reviewer"]],
            ).first()
            if not appointment or not _insurance_case_in_scope(appointment.reviewer, case):
                raise serializers.ValidationError({"reviewerId": "Choose an active, scoped intake officer or compliance reviewer."})
            case.assigned_reviewer_id, case.status = reviewer_id, "Assessment in progress"
        elif action == "conflict":
            if not _insurance_case_in_scope(request.user, case, [INSURANCE_REVIEWER_ROLES["reviewer"]]) or case.assigned_reviewer_id != request.user.id:
                raise PermissionDenied("Only the scoped assigned reviewer can record a conflict.")
            conflict = {"reviewerId": str(request.user.id), "reason": str(request.data.get("reason", "")).strip(), "createdAt": timezone.now().isoformat()}
            if not conflict["reason"]:
                raise serializers.ValidationError({"reason": "Provide the conflict reason."})
            case.conflicts = [*case.conflicts, conflict]
            if case.assigned_reviewer_id == request.user.id:
                case.assigned_reviewer = None
        elif action == "evidence_review":
            if not _insurance_case_in_scope(request.user, case, [INSURANCE_REVIEWER_ROLES["reviewer"]]) or case.assigned_reviewer_id != request.user.id:
                raise PermissionDenied("Only the scoped assigned reviewer can review evidence.")
            if any(x.get("reviewerId") == str(request.user.id) for x in case.conflicts):
                raise PermissionDenied("A conflicted reviewer cannot review this case.")
            item = {"documentId": str(request.data.get("documentId", "")), "status": request.data.get("status"), "note": request.data.get("note", ""), "reviewerId": str(request.user.id)}
            if item["status"] not in {"Verified", "Additional information required", "Discrepancy identified", "Rejected"}:
                raise serializers.ValidationError({"status": "Choose a supported evidence review outcome."})
            case.evidence_reviews = [*case.evidence_reviews, item]
        elif action == "assessment":
            if not _insurance_case_in_scope(request.user, case, [INSURANCE_REVIEWER_ROLES["reviewer"]]) or case.assigned_reviewer_id != request.user.id:
                raise PermissionDenied("Only the scoped assigned reviewer can assess this case.")
            if any(x.get("reviewerId") == str(request.user.id) for x in case.conflicts):
                raise PermissionDenied("A conflicted reviewer cannot assess this case.")
            item = {"type": request.data.get("type"), "result": request.data.get("result"), "rating": request.data.get("rating"), "note": request.data.get("note", ""), "reviewerId": str(request.user.id)}
            if not item["type"] or not item["result"]:
                raise serializers.ValidationError({"assessment": "Provide the assessment type and result."})
            case.assessments = [*case.assessments, item]
        elif action == "request":
            if not _insurance_case_in_scope(request.user, case, [INSURANCE_REVIEWER_ROLES["reviewer"]]) or case.assigned_reviewer_id != request.user.id:
                raise PermissionDenied("Only the scoped assigned reviewer can request information.")
            if any(x.get("reviewerId") == str(request.user.id) for x in case.conflicts):
                raise PermissionDenied("A conflicted reviewer cannot act on this case.")
            item = {"id": secrets.token_hex(10), "subject": request.data.get("subject"), "detail": request.data.get("detail"), "deadline": request.data.get("deadline"), "status": "Pending", "createdBy": str(request.user.id)}
            if not item["subject"] or not item["detail"]:
                raise serializers.ValidationError({"request": "Provide a subject and detail."})
            case.requests = [*case.requests, item]
            case.status = InsuranceApplicationStatus.INFORMATION
            case.application.status = InsuranceApplicationStatus.INFORMATION
            case.application.save(update_fields=["status", "updated_at"])
        elif action == "appeal_decision":
            if not _insurance_case_in_scope(request.user, case, [INSURANCE_REVIEWER_ROLES["appeals"]]):
                raise PermissionDenied("An appeal must be decided by an appointed, scoped appeals officer.")
            previous_decider = str(case.decision.get("decidedBy", ""))
            prior_reviewers = {str(case.assigned_reviewer_id or ""), previous_decider}
            prior_reviewers.update(str(x.get("reviewerId", "")) for x in case.evidence_reviews)
            prior_reviewers.update(str(x.get("reviewerId", "")) for x in case.assessments)
            if str(request.user.id) in prior_reviewers or any(x.get("reviewerId") == str(request.user.id) for x in case.conflicts):
                raise PermissionDenied("An appeal must be decided by someone who did not review or decide the original case.")
            appeal = get_object_or_404(InsuranceComplianceAppeal, pk=request.data.get("appealId"), application=case.application, status="Submitted")
            outcome = request.data.get("outcome")
            if outcome not in {"Upheld", "Overturned", "Remanded"}:
                raise serializers.ValidationError({"outcome": "Choose Upheld, Overturned or Remanded."})
            if not str(request.data.get("reason", "")).strip():
                raise serializers.ValidationError({"reason": "Provide the appeal decision reason."})
            step_up_error = _insurance_step_up_error(request.user, request.data.get("mfaCode"))
            if step_up_error:
                return step_up_error
            appeal.status, appeal.decided_by = outcome, request.user
            appeal.outcome = {"decision": outcome, "reason": request.data.get("reason", ""), "decidedAt": timezone.now().isoformat()}
            appeal.save(update_fields=["status", "decided_by", "outcome", "updated_at"])
            if outcome == "Overturned":
                new_status = request.data.get("applicationStatus", InsuranceApplicationStatus.APPROVED)
                if new_status not in {InsuranceApplicationStatus.APPROVED, InsuranceApplicationStatus.CONDITIONAL}:
                    raise serializers.ValidationError({"applicationStatus": "An overturned decision must approve or conditionally approve the application."})
                case.application.status = new_status
                case.application.save(update_fields=["status", "updated_at"])
                if case.application.institution_id:
                    case.application.institution.status = InsuranceInstitutionProfile.Status.APPROVED if new_status == InsuranceApplicationStatus.APPROVED else InsuranceInstitutionProfile.Status.CONDITIONALLY_APPROVED
                    case.application.institution.save(update_fields=["status", "updated_at"])
                elif case.application.pathway == InsuranceApplication.Pathway.PROFESSIONAL:
                    profile = InsuranceProfessionalProfile.objects.filter(user=case.application.applicant).first()
                    if profile:
                        profile.status = InsuranceProfessionalProfile.Status.APPROVED if new_status == InsuranceApplicationStatus.APPROVED else InsuranceProfessionalProfile.Status.UNDER_REVIEW
                        profile.save(update_fields=["status", "updated_at"])
            case.decision = {**case.decision, "appealId": str(appeal.id), "appealOutcome": outcome,
                             "appealDecidedBy": str(request.user.id), "appealReason": str(request.data.get("reason", "")).strip()}
        elif action == "decision":
            if not _insurance_case_in_scope(request.user, case, [INSURANCE_REVIEWER_ROLES["senior"]]):
                raise PermissionDenied("Only a scoped Senior Insurance Compliance Approver can decide this application.")
            if not case.evidence_reviews:
                raise serializers.ValidationError({"evidenceReviews": "Complete at least one evidence review before a final decision."})
            if not case.assessments:
                raise serializers.ValidationError({"assessments": "Complete at least one assessment before a final decision."})
            prior_reviewers = {str(case.assigned_reviewer_id or "")}
            prior_reviewers.update(str(x.get("reviewerId", "")) for x in case.evidence_reviews)
            prior_reviewers.update(str(x.get("reviewerId", "")) for x in case.assessments)
            if str(request.user.id) in prior_reviewers or any(x.get("reviewerId") == str(request.user.id) for x in case.conflicts):
                raise PermissionDenied("The final approver must be independent of the assigned and reviewing officers.")
            outcome = request.data.get("outcome")
            if outcome not in {"Approved", "Conditionally approved", "Restricted", "Rejected"}:
                raise serializers.ValidationError({"outcome": "Choose a final decision outcome."})
            if not str(request.data.get("reason", "")).strip():
                raise serializers.ValidationError({"reason": "Provide the decision reason."})
            step_up_error = _insurance_step_up_error(request.user, request.data.get("mfaCode"))
            if step_up_error:
                return step_up_error
            case.decision = {"outcome": outcome, "reason": str(request.data.get("reason", "")).strip(), "decidedBy": str(request.user.id), "decidedAt": timezone.now().isoformat()}
            case.status = outcome
            case.application.status = {"Approved": InsuranceApplicationStatus.APPROVED, "Conditionally approved": InsuranceApplicationStatus.CONDITIONAL, "Restricted": InsuranceApplicationStatus.RESTRICTED, "Rejected": InsuranceApplicationStatus.REJECTED}[outcome]
            case.application.save(update_fields=["status", "updated_at"])
            if case.application.institution_id:
                case.application.institution.status = outcome
                case.application.institution.save(update_fields=["status", "updated_at"])
            elif case.application.pathway == InsuranceApplication.Pathway.PROFESSIONAL:
                profile = InsuranceProfessionalProfile.objects.filter(user=case.application.applicant).first()
                if profile and outcome in {InsuranceProfessionalProfile.Status.APPROVED, InsuranceProfessionalProfile.Status.RESTRICTED, InsuranceProfessionalProfile.Status.REJECTED}:
                    profile.status = outcome
                    profile.save(update_fields=["status", "updated_at"])
        else:
            raise serializers.ValidationError({"action": "Choose a supported compliance case action."})
        case.audit = [*case.audit, {"actor": str(request.user.id), "action": action, "at": timezone.now().isoformat()}]
        case.save()
        insurance_audit(request.user, f"case.{action}", case, case.application.institution)
        return Response({"id": str(case.id), "status": case.status, "decision": case.decision})


class InsuranceReviewerAppointmentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not (request.user.is_staff or request.user.is_superuser):
            raise PermissionDenied("Only Beldium staff can appoint insurance compliance reviewers.")
        reviewer_id, role = request.data.get("reviewerId"), str(request.data.get("role", "")).strip()
        if not reviewer_id or not role:
            raise serializers.ValidationError({"appointment": "Provide a reviewer and reviewer role."})
        if role not in INSURANCE_REVIEWER_ROLES.values():
            raise serializers.ValidationError({"role": "Choose a supported insurance compliance reviewer role."})
        scope_all = request.data.get("scopeAllCases", False)
        case_ids = request.data.get("caseIds", [])
        if not isinstance(scope_all, bool) or not isinstance(case_ids, list):
            raise serializers.ValidationError({"scope": "Provide scopeAllCases as a boolean and caseIds as a list."})
        valid_ids = {str(value) for value in InsuranceComplianceCase.objects.filter(pk__in=case_ids).values_list("pk", flat=True)}
        if len(valid_ids) != len(set(map(str, case_ids))):
            raise serializers.ValidationError({"caseIds": "Every scoped case must exist."})
        if not scope_all and not valid_ids:
            raise serializers.ValidationError({"scope": "Choose all cases or at least one case for this appointment."})
        appointment, created = InsuranceReviewerAppointment.objects.update_or_create(
            reviewer_id=reviewer_id, role=role,
            defaults={"status": "Active", "invited_by": request.user, "scope_all_cases": scope_all, "case_ids": sorted(valid_ids)},
        )
        insurance_audit(request.user, "reviewer.appointed", appointment, detail={"role": role})
        return Response({"id": str(appointment.id), "reviewerId": str(appointment.reviewer_id), "role": role, "status": appointment.status,
                         "scopeAllCases": appointment.scope_all_cases, "caseIds": appointment.case_ids}, status=201 if created else 200)


class InsurancePremiumView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, policy_id):
        policy = get_object_or_404(InsurancePolicy.objects.select_related("quote__institution"), pk=policy_id)
        insurance_member_for(request.user, policy.quote.institution_id, "view")
        rows = policy.premium_records.order_by("created_at")
        return Response([{"id": str(x.id), "kind": x.kind, "amount": str(x.amount), "currency": x.currency, "reference": x.reference} for x in rows])

    @transaction.atomic
    def post(self, request, policy_id):
        policy = get_object_or_404(InsurancePolicy.objects.select_for_update().select_related("quote__institution"), pk=policy_id)
        actor = insurance_member_for(request.user, policy.quote.institution_id, "finance")
        kind = request.data.get("kind")
        try:
            amount = Decimal(str(request.data.get("amount")))
        except (TypeError, InvalidOperation):
            raise serializers.ValidationError({"amount": "Provide a valid premium amount."})
        reference = str(request.data.get("reference", "")).strip()
        if kind not in {InsurancePremiumRecord.Kind.RECEIVED, InsurancePremiumRecord.Kind.REFUNDED} or amount <= 0 or not reference:
            raise serializers.ValidationError({"premium": "Provide a received or refunded record, positive amount and reference."})
        due = policy.premium_records.filter(kind=InsurancePremiumRecord.Kind.DUE).aggregate(total=models.Sum("amount"))["total"] or Decimal("0")
        received = policy.premium_records.filter(kind=InsurancePremiumRecord.Kind.RECEIVED).aggregate(total=models.Sum("amount"))["total"] or Decimal("0")
        refunded = policy.premium_records.filter(kind=InsurancePremiumRecord.Kind.REFUNDED).aggregate(total=models.Sum("amount"))["total"] or Decimal("0")
        if kind == InsurancePremiumRecord.Kind.RECEIVED and received + amount > due:
            raise serializers.ValidationError({"amount": "Premium receipt cannot exceed the amount due."})
        if kind == InsurancePremiumRecord.Kind.REFUNDED and refunded + amount > received:
            raise serializers.ValidationError({"amount": "Refund cannot exceed premium received."})
        record = InsurancePremiumRecord.objects.create(policy=policy, kind=kind, amount=amount, currency=policy.currency, reference=reference, recorded_by=request.user)
        insurance_audit(request.user, f"premium.{kind.casefold()}", record, actor.institution)
        return Response({"id": str(record.id), "kind": record.kind}, status=201)


class InsuranceEndorsementView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, policy_id):
        policy = get_object_or_404(InsurancePolicy.objects.select_related("quote__institution"), pk=policy_id)
        actor = insurance_member_for(request.user, policy.quote.institution_id, "policy")
        reference, changes = str(request.data.get("reference", "")).strip(), request.data.get("changes")
        try:
            effective = date.fromisoformat(str(request.data.get("effectiveOn")))
        except (TypeError, ValueError):
            raise serializers.ValidationError({"effectiveOn": "Provide a valid effective date."})
        if not reference or not isinstance(changes, dict) or not changes or effective < policy.starts_on or effective > policy.ends_on:
            raise serializers.ValidationError({"endorsement": "Provide a reference, changes and an effective date within the policy period."})
        endorsement = InsurancePolicyEndorsement.objects.create(policy=policy, reference=reference, changes=changes, effective_on=effective, approved_by=request.user)
        policy.details = {**policy.details, "endorsements": [*policy.details.get("endorsements", []), {"reference": reference, "changes": changes, "effectiveOn": str(effective)}]}
        policy.save(update_fields=["details", "updated_at"])
        insurance_audit(request.user, "policy.endorsed", endorsement, actor.institution)
        return Response({"id": str(endorsement.id), "reference": reference}, status=201)


class InsuranceReinsuranceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, policy_id):
        policy = get_object_or_404(InsurancePolicy.objects.select_related("quote__institution"), pk=policy_id)
        insurer_member = InsuranceInstitutionMember.objects.filter(user=request.user, institution_id=policy.quote.institution_id, status=InsuranceInstitutionMember.Status.ACTIVE).exists()
        re_member_ids = InsuranceInstitutionMember.objects.filter(user=request.user, status=InsuranceInstitutionMember.Status.ACTIVE, role=InsuranceRole.REINSURANCE).values_list("institution_id", flat=True)
        rows = policy.reinsurance_placements.all()
        if not insurer_member:
            rows = rows.filter(reinsurer_id__in=re_member_ids)
        if not insurer_member and not re_member_ids.exists():
            raise PermissionDenied("Reinsurance placement access requires the insurer or an appointed reinsurer member.")
        return Response([{"id": str(x.id), "reinsurerId": str(x.reinsurer_id), "reference": x.treaty_reference, "sharePercent": str(x.share_percent), "cededLimit": str(x.ceded_limit), "currency": x.currency, "status": x.status, "terms": x.terms} for x in rows])

    @transaction.atomic
    def post(self, request, policy_id):
        policy = get_object_or_404(InsurancePolicy.objects.select_for_update().select_related("quote__institution"), pk=policy_id)
        action = request.data.get("action", "propose")
        if action == "propose":
            actor = insurance_member_for(request.user, policy.quote.institution_id, "reinsurance")
            reinsurer = get_object_or_404(InsuranceInstitutionProfile, pk=request.data.get("reinsurerId"), family=InsuranceFamily.REINSURER, status=InsuranceInstitutionProfile.Status.APPROVED)
            try:
                share, limit = Decimal(str(request.data.get("sharePercent"))), Decimal(str(request.data.get("cededLimit")))
            except (TypeError, InvalidOperation):
                raise serializers.ValidationError({"placement": "Provide valid share and ceded limit."})
            currency, ref = str(request.data.get("currency", "")).upper(), str(request.data.get("treatyReference", "")).strip()
            if currency not in {"USD", "NGN"} or share <= 0 or share > 100 or limit <= 0 or limit > policy.limit or not ref:
                raise serializers.ValidationError({"placement": "Placement must use USD or NGN, share 0–100, a positive limit within policy capacity and a treaty reference."})
            current = policy.reinsurance_placements.exclude(status=InsuranceReinsurancePlacement.Status.DECLINED).aggregate(total=models.Sum("share_percent"))["total"] or Decimal("0")
            if current + share > 100:
                raise serializers.ValidationError({"sharePercent": "Total proposed and accepted shares cannot exceed 100 percent."})
            placement = InsuranceReinsurancePlacement.objects.create(policy=policy, reinsurer=reinsurer, treaty_reference=ref, share_percent=share, ceded_limit=limit, currency=currency, terms=request.data.get("terms", {}), status=InsuranceReinsurancePlacement.Status.SUBMITTED, created_by=request.user)
            insurance_audit(request.user, "reinsurance.submitted", placement, actor.institution)
            return Response({"id": str(placement.id), "status": placement.status}, status=201)
        placement = get_object_or_404(InsuranceReinsurancePlacement.objects.select_for_update(), pk=request.data.get("placementId"), policy=policy)
        actor = insurance_member_for(request.user, placement.reinsurer_id, "reinsurance")
        if placement.status != InsuranceReinsurancePlacement.Status.SUBMITTED or action not in {"accept", "decline"}:
            raise serializers.ValidationError({"action": "Only a submitted placement can be accepted or declined."})
        placement.status = InsuranceReinsurancePlacement.Status.ACCEPTED if action == "accept" else InsuranceReinsurancePlacement.Status.DECLINED
        placement.save(update_fields=["status", "updated_at"])
        insurance_audit(request.user, f"reinsurance.{action}ed", placement, actor.institution)
        return Response({"id": str(placement.id), "status": placement.status})


class InsuranceClaimPaymentView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, claim_id):
        claim = get_object_or_404(InsuranceClaim.objects.select_for_update().select_related("policy__quote__institution"), pk=claim_id)
        actor = insurance_member_for(request.user, claim.policy.quote.institution_id, "finance")
        try:
            amount = Decimal(str(request.data.get("amount")))
        except (TypeError, InvalidOperation):
            raise serializers.ValidationError({"amount": "Provide a valid payment amount."})
        reference = str(request.data.get("reference", "")).strip()
        if claim.status not in {InsuranceClaim.Status.APPROVED, InsuranceClaim.Status.SETTLED} or amount <= 0 or not reference:
            raise serializers.ValidationError({"payment": "Only approved claims can be paid; provide a positive amount and reference."})
        paid = claim.payments.aggregate(total=models.Sum("amount"))["total"] or Decimal("0")
        if paid + amount > claim.amount_approved:
            raise serializers.ValidationError({"amount": "Claim payments cannot exceed the approved amount."})
        payment = InsuranceClaimPayment.objects.create(claim=claim, amount=amount, currency=claim.currency, reference=reference, paid_at=timezone.now(), recorded_by=request.user)
        paid += amount
        claim.reserve = max(Decimal("0"), claim.reserve - amount)
        if paid == claim.amount_approved:
            claim.status = InsuranceClaim.Status.SETTLED
        claim.save(update_fields=["reserve", "status", "updated_at"])
        insurance_audit(request.user, "claim.payment", payment, actor.institution)
        return Response({"id": str(payment.id), "claimStatus": claim.status, "paidTotal": str(paid)}, status=201)


class InsurancePortfolioView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, institution_id):
        member = insurance_member_for(request.user, institution_id, "view")
        currency = str(request.query_params.get("currency", "USD")).upper()
        if currency not in {"USD", "NGN"}:
            raise serializers.ValidationError({"currency": "Use USD or NGN."})
        latest = InsurancePortfolioSnapshot.objects.filter(institution=member.institution, currency=currency).order_by("-as_of").first()
        if latest:
            return Response({"asOf": latest.as_of, "currency": currency, "inForceLimit": str(latest.in_force_limit), "grossPremium": str(latest.gross_premium), "claimsIncurred": str(latest.claims_incurred), "openReserve": str(latest.open_reserve), "exposureByClass": latest.exposure_by_class, "exposureByCountry": latest.exposure_by_country})
        policies = InsurancePolicy.objects.filter(quote__institution=member.institution, currency=currency, status__in=[InsurancePolicy.Status.ISSUED, InsurancePolicy.Status.ACTIVE])
        claims = InsuranceClaim.objects.filter(policy__in=policies)
        return Response({"asOf": timezone.localdate(), "currency": currency,
            "inForceLimit": str(policies.aggregate(total=models.Sum("limit"))["total"] or 0),
            "grossPremium": str(policies.aggregate(total=models.Sum("premium"))["total"] or 0),
            "claimsIncurred": str(claims.exclude(status=InsuranceClaim.Status.DECLINED).aggregate(total=models.Sum("amount_approved"))["total"] or 0),
            "openReserve": str(claims.exclude(status__in=[InsuranceClaim.Status.DECLINED, InsuranceClaim.Status.SETTLED]).aggregate(total=models.Sum("reserve"))["total"] or 0)})

    def post(self, request, institution_id):
        member = insurance_member_for(request.user, institution_id, "view")
        if member.role not in {InsuranceRole.PORTFOLIO_RISK, InsuranceRole.EXECUTIVE, InsuranceRole.AUDITOR}:
            raise PermissionDenied("Portfolio snapshots require a portfolio risk, executive or auditor role.")
        currency = str(request.data.get("currency", "USD")).upper()
        if currency not in {"USD", "NGN"}:
            raise serializers.ValidationError({"currency": "Use USD or NGN."})
        policies = InsurancePolicy.objects.filter(quote__institution=member.institution, currency=currency, status__in=[InsurancePolicy.Status.ISSUED, InsurancePolicy.Status.ACTIVE])
        claims = InsuranceClaim.objects.filter(policy__in=policies)
        snapshot, _ = InsurancePortfolioSnapshot.objects.update_or_create(institution=member.institution, as_of=timezone.localdate(), currency=currency,
            defaults={"in_force_limit": policies.aggregate(total=models.Sum("limit"))["total"] or 0,
                "gross_premium": policies.aggregate(total=models.Sum("premium"))["total"] or 0,
                "claims_incurred": claims.exclude(status=InsuranceClaim.Status.DECLINED).aggregate(total=models.Sum("amount_approved"))["total"] or 0,
                "open_reserve": claims.exclude(status__in=[InsuranceClaim.Status.DECLINED, InsuranceClaim.Status.SETTLED]).aggregate(total=models.Sum("reserve"))["total"] or 0})
        insurance_audit(request.user, "portfolio.snapshot", snapshot, member.institution)
        return Response({"id": str(snapshot.id), "asOf": snapshot.as_of, "currency": currency}, status=201)


class InsuranceAppealView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        rows = InsuranceComplianceAppeal.objects.filter(appellant=request.user)
        return Response([{"id": str(x.id), "applicationId": str(x.application_id), "reason": x.reason, "status": x.status, "outcome": x.outcome} for x in rows])

    def post(self, request):
        app = get_object_or_404(InsuranceApplication, pk=request.data.get("applicationId"), applicant=request.user)
        if app.status not in {InsuranceApplicationStatus.REJECTED, InsuranceApplicationStatus.RESTRICTED, InsuranceApplicationStatus.CONDITIONAL}:
            raise serializers.ValidationError({"application": "Only a final adverse or conditional decision can be appealed."})
        if app.appeals.filter(status="Submitted").exists():
            raise serializers.ValidationError({"appeal": "An appeal is already open for this application."})
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            raise serializers.ValidationError({"reason": "Provide appeal grounds."})
        appeal = InsuranceComplianceAppeal.objects.create(application=app, appellant=request.user, reason=reason, evidence=request.data.get("evidence", []))
        insurance_audit(request.user, "appeal.submitted", appeal, app.institution)
        return Response({"id": str(appeal.id), "status": appeal.status}, status=201)


class InsuranceComplianceResponseView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        case = get_object_or_404(InsuranceComplianceCase.objects.select_for_update().select_related("application"), pk=request.data.get("caseId"), application__applicant=request.user)
        request_id = str(request.data.get("requestId", ""))
        response_text = str(request.data.get("response", "")).strip()
        if not request_id or not response_text:
            raise serializers.ValidationError({"response": "Provide the request id and response."})
        target = next((x for x in case.requests if str(x.get("id")) == request_id and x.get("status") == "Pending"), None)
        if not target:
            raise serializers.ValidationError({"requestId": "This request is not open for response."})
        target["status"], target["response"], target["respondedAt"] = "Responded", response_text, timezone.now().isoformat()
        case.save(update_fields=["requests", "updated_at"])
        return Response({"requestId": request_id, "status": target["status"]})


class InsuranceMonitoringView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, institution_id):
        member = insurance_member_for(request.user, institution_id)
        if member.role not in {InsuranceRole.COMPLIANCE, InsuranceRole.AUDITOR, InsuranceRole.EXECUTIVE}:
            raise PermissionDenied("Monitoring history requires an institutional compliance, auditor or executive role.")
        rows = InsuranceMonitoringEvent.objects.filter(institution=member.institution).order_by("-created_at")
        return Response([{"id": str(x.id), "category": x.category, "severity": x.severity, "detail": x.detail, "sourceReference": x.source_reference, "createdAt": x.created_at} for x in rows])

    def post(self, request, institution_id):
        member = insurance_member_for(request.user, institution_id, "view")
        if member.role not in {InsuranceRole.COMPLIANCE, InsuranceRole.EXECUTIVE}:
            raise PermissionDenied("Only compliance or executive members may record monitoring events.")
        category, detail = str(request.data.get("category", "")).strip(), request.data.get("detail")
        if not category or not isinstance(detail, dict):
            raise serializers.ValidationError({"event": "Provide a category and structured event detail."})
        event = InsuranceMonitoringEvent.objects.create(institution=member.institution, category=category, severity=request.data.get("severity", "Info"), detail=detail, source_reference=request.data.get("sourceReference", ""), recorded_by=request.user)
        insurance_audit(request.user, "monitoring.recorded", event, member.institution)
        return Response({"id": str(event.id)}, status=201)


class InsuranceRegulatoryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not (request.user.is_staff or request.user.is_superuser):
            raise PermissionDenied("Regulatory views require an authorised regulator account.")
        return Response({"institutions": [{"id": str(x.organisation_id), "name": x.organisation.name, "classification": x.classification, "status": x.status} for x in InsuranceInstitutionProfile.objects.select_related("organisation")],
            "cases": [{"id": str(x.id), "applicationId": str(x.application_id), "status": x.status, "riskRating": x.risk_rating, "decision": x.decision} for x in InsuranceComplianceCase.objects.all()],
            "rules": [{"key": x.key, "version": x.version, "effectiveAt": x.effective_at, "rules": x.rules} for x in InsuranceRuleVersion.objects.filter(retired_at__isnull=True)]})

    def post(self, request):
        if not (request.user.is_staff or request.user.is_superuser):
            raise PermissionDenied("Only authorised regulator staff can publish rule versions.")
        key = str(request.data.get("key", "")).strip()
        rules = request.data.get("rules")
        if not key or not isinstance(rules, dict):
            raise serializers.ValidationError({"rules": "Provide a rule key and object."})
        latest = InsuranceRuleVersion.objects.filter(key=key).order_by("-version").first()
        if latest:
            latest.retired_at = timezone.now()
            latest.save(update_fields=["retired_at", "updated_at"])
        version = (latest.version + 1) if latest else 1
        rule = InsuranceRuleVersion.objects.create(key=key, version=version, rules=rules, effective_at=timezone.now(), created_by=request.user)
        insurance_audit(request.user, "regulatory.rule_published", rule, detail={"version": version})
        return Response({"id": str(rule.id), "key": key, "version": version}, status=201)


class InsuranceAuthorityDecisionView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, proposal_id):
        proposal = get_object_or_404(InsuranceAuthorityProposal.objects.select_for_update().select_related("institution", "recipient"), pk=proposal_id)
        approver = insurance_member_for(request.user, proposal.institution_id, "view")
        if approver.role != InsuranceRole.EXECUTIVE or request.user.id in {proposal.proposed_by_id, proposal.recipient.user_id}:
            raise PermissionDenied("Only an independent executive can decide delegated authority.")
        if proposal.status != "Pending":
            raise serializers.ValidationError({"status": "This proposal was already decided."})
        decision = request.data.get("decision")
        if decision not in {"approve", "reject"}:
            raise serializers.ValidationError({"decision": "Choose approve or reject."})
        proposal.status = "Approved" if decision == "approve" else "Rejected"
        proposal.decided_by = request.user
        proposal.save(update_fields=["status", "decided_by", "updated_at"])
        if decision == "approve":
            proposal.recipient.authority_limit = proposal.amount
            proposal.recipient.authority_expires_at = proposal.expires_at
            proposal.recipient.save(update_fields=["authority_limit", "authority_expires_at", "updated_at"])
        insurance_audit(request.user, f"authority.{decision}", proposal, approver.institution)
        return Response({"id": str(proposal.id), "status": proposal.status})


class InsuranceComplianceCasesView(InsuranceComplianceCaseView):
    http_method_names = ["get", "post", "head", "options"]

    @extend_schema(operation_id="insurance_compliance_case_list")
    def get(self, request):
        return super().get(request)

    @extend_schema(operation_id="insurance_compliance_case_create")
    def post(self, request):
        return super().post(request)


class InsuranceComplianceCaseDetailView(InsuranceComplianceCaseView):
    http_method_names = ["get", "post", "head", "options"]

    @extend_schema(operation_id="insurance_compliance_case_retrieve")
    def get(self, request, case_id):
        return super().get(request, case_id)

    @extend_schema(operation_id="insurance_compliance_case_action")
    def post(self, request, case_id):
        return super().post(request, case_id)
