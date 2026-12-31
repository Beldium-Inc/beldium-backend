import hashlib
import json
import secrets
import uuid
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from manufacturing_hub.models import (
    CLASSIFICATIONS, HUB_ROLES, PARTICIPATION_MODELS, HubAppointment,
    HubAuditEvent, HubBid, HubContext, HubCostRecord, HubDecision,
    HubDiscrepancy, HubDraftRecord, HubFacility, HubIntegrationInbox,
    HubInvitation, HubJourney, HubOutboxEvent, HubRequirement,
    InstitutionApplication, ManufacturingInstitution, ProfessionalApplication,
    RELEASE_ROLES,
)
from manufacturing_hub.services import (
    INSTITUTION_DOCUMENTS, INSTITUTION_STAGES, PROFESSIONAL_STAGES,
    active_appointments, available_capacity, canonical_json, current_context, eligible,
    facility_scope, integration_signature, lce, number, open_discrepancy,
    participation_flags, ready, record_action, require_participation,
    require_role, recovered_lce, set_context, settings_tab_allowed,
    step_refusal, verify_signature,
)

User = get_user_model()
# Outcomes that decide an institution's eligibility. The other statuses the desk
# sends only say how far the application has come.
ELIGIBILITY_DECISIONS = {
    "Approved": "Verified", "Verified": "Verified",
    "Conditionally approved": "Conditional",
    "Restricted": "Restricted", "Deferred": "Restricted", "Declined": "Restricted",
}
ADMIN_ROLES = {"owner", "admin"}
PROFESSIONAL_DOCS = {
    "quality": {"Appointment", "Identity", "Quality competency", "Release authority"},
    "technical": {"Appointment", "Identity", "Technical qualification", "Competency evidence"},
    "other": {"Appointment", "Identity", "Delegated authority"},
}


def application_data(row):
    if not row:
        return None
    return {"id": str(row.id), "reference": row.reference, "institution_id": str(row.institution_id), "path": row.path, "stage": row.stage, "answers": row.answers, "documents": row.documents, "declared": row.declared, "status": row.status, "version": row.version, "submitted_at": row.submitted_at}


def professional_data(row):
    return {"id": str(row.id), "reference": row.reference, "institution_id": str(row.institution_id), "role": row.role, "facility": row.facility.reference if row.facility_id else None, "line": row.line_reference, "stage": row.stage, "answers": row.answers, "documents": row.documents, "status": row.status, "version": row.version, "submitted_at": row.submitted_at}


def context_payload(appointment):
    service, buyer = participation_flags(appointment.institution.confirmed_model or appointment.institution.requested_model)
    return {
        "appointment_id": str(appointment.id), "organisation_id": str(appointment.institution.organisation_id),
        "organisation_name": appointment.institution.organisation.name,
        "role": appointment.role, "participation_model": appointment.institution.confirmed_model or appointment.institution.requested_model,
        "facility": appointment.facility.reference if appointment.facility_id else None,
        "facility_name": appointment.facility.name if appointment.facility_id else "",
        "service_provider": service, "buyer": buyer,
        "decisions": {"eligibility": appointment.institution.eligibility, "buyer": appointment.institution.buyer_eligibility,
                      "finance": appointment.institution.purchasing_capacity, "insurance": appointment.institution.insurance_coverage},
    }


def institution_for_appointment(appointment):
    return appointment.institution


def editable_application(row):
    if row.status not in {"Draft", "Additional information required"}:
        raise ValidationError("Only a draft or returned application can be changed.")


def check_stage_fields(fields, required, stage_label):
    if not isinstance(fields, dict):
        raise ValidationError({"fields": "Stage answers must be an object."})
    missing = [key for key in required if key not in fields or fields[key] in (None, "")]
    if missing:
        raise ValidationError({"fields": {key: f"{stage_label}: this field is required." for key in missing}})
    if len(fields) > 60:
        raise ValidationError({"fields": "Too many fields in this stage."})
    for key, value in fields.items():
        if isinstance(value, str) and len(value) > 4000:
            raise ValidationError({"fields": {key: "This field is too long."}})


def required_professional_documents(role):
    if "Quality" in role:
        return PROFESSIONAL_DOCS["quality"]
    if any(part in role for part in ("Engineer", "Production", "Plant", "Maintenance")):
        return PROFESSIONAL_DOCS["technical"]
    return PROFESSIONAL_DOCS["other"]


def professional_audit(row, actor, action, previous="", new="", details=None):
    appointment = active_appointments(actor).filter(institution=row.institution).first()
    if appointment:
        return record_action(appointment, actor, action, row.reference, previous, new, details)
    return HubAuditEvent.objects.create(
        institution=row.institution, actor=actor, role="Applicant", action=action,
        record_reference=row.reference, previous=str(previous or ""), new=str(new or ""),
        details=details or {},
    )


def current_institution_application(institution):
    return InstitutionApplication.objects.filter(
        institution=institution,
        status__in=["Draft", "Pending independent assessment", "Additional information required"],
    ).order_by("-created_at").first()


class HubContextView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        return Response({**context_payload(appointment), "appointments": [
            {"id": str(row.id), "role": row.role, "facility": row.facility.reference if row.facility_id else None, "institution": row.institution.organisation.name}
            for row in active_appointments(request.user).select_related("institution__organisation", "facility")
        ]})

    def post(self, request):
        appointment = set_context(request.user, request.data.get("appointment_id"))
        return Response(context_payload(appointment))


class InstitutionApplicationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        row = appointment.institution.applications.order_by("-created_at").first()
        return Response({"application": application_data(row), "institution": {
            "id": str(appointment.institution.id), "organisation_id": str(appointment.institution.organisation_id),
            "name": appointment.institution.organisation.name, "type": appointment.institution.organisation.organisation_type,
            "classification": appointment.institution.classification, "participation_requested": appointment.institution.requested_model,
            "participation_confirmed": appointment.institution.confirmed_model,
        }})

    def post(self, request):
        if request.user.portal != "manufacturing":
            raise PermissionDenied("Register or sign in through manufacturing.beldium.com to open the Manufacturing Hub.")
        path = str(request.data.get("path", "")).lower()
        if path not in {"new", "existing", "join"}:
            raise ValidationError({"path": "Choose new, existing or join."})
        if path == "join":
            from organisations.models import JoinRequest, MembershipRole, Organisation, normalise_join_code
            hub_role = str(request.data.get("hub_role", request.data.get("job_title", ""))).strip()
            code = normalise_join_code(request.data.get("join_code", ""))
            organisation = Organisation.objects.filter(join_code__iexact=code).first()
            if not code or not organisation or not (organisation.organisation_type == "manufacturing_institution" or hasattr(organisation, "manufacturing_hub_profile")):
                raise ValidationError({"join_code": "This is not an active Manufacturing Hub institution join code."})
            if organisation.memberships.filter(user=request.user, is_active=True).exists():
                raise ValidationError("You already belong to this institution.")
            if hub_role not in HUB_ROLES:
                raise ValidationError({"hub_role": "Choose your Manufacturing Hub role so the institution can review your access request."})
            row, created = JoinRequest.objects.get_or_create(
                organisation=organisation, requester=request.user, status="pending",
                defaults={"requested_role": MembershipRole.MEMBER, "job_title": hub_role, "justification": "Manufacturing Hub membership request"},
            )
            if not created and row.job_title != hub_role:
                row.job_title = hub_role
                row.save(update_fields=["job_title", "updated_at"])
            return Response({"join_request_id": str(row.id), "status": row.status}, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

        from organisations.models import MembershipRole, Organisation, OrganisationMembership, OrganisationType
        with transaction.atomic():
            if path == "new":
                name = str(request.data.get("name", request.data.get("legal_name", ""))).strip()
                country = str(request.data.get("country", "Nigeria")).strip() or "Nigeria"
                registration = str(request.data.get("registration_number", "")).strip()
                if not name or not registration:
                    raise ValidationError("Institution name and corporate registration number are required.")
                if Organisation.objects.filter(name__iexact=name).exists():
                    raise ValidationError({"name": "An institution with this name already exists. Choose the existing institution path or contact its administrator."})
                try:
                    with transaction.atomic():
                        org = Organisation.objects.create(
                            name=name, organisation_type=OrganisationType.MANUFACTURING_INSTITUTION,
                            country=country, registration_number=registration,
                            address=str(request.data.get("address", "")).strip(),
                        )
                except IntegrityError:
                    raise ValidationError({"name": "An institution with this name or registration number already exists. Choose the existing institution path or contact its administrator."})
                membership = OrganisationMembership.objects.create(
                    organisation=org, user=request.user, role=MembershipRole.OWNER, is_active=True,
                    approved_by=request.user, approved_at=timezone.now(),
                )
            else:
                organisation = get_object_or_404(Organisation.objects.select_related("manufacturing_hub_profile"), pk=request.data.get("organisation_id"))
                membership = organisation.memberships.filter(user=request.user, is_active=True).first()
                if not membership or membership.role not in ADMIN_ROLES:
                    raise PermissionDenied("An active institution administrator must request the manufacturing sector extension.")
                org = organisation
            institution, _ = ManufacturingInstitution.objects.get_or_create(organisation=org)
            application = current_institution_application(institution)
            started = application is None
            if started:
                # The desk holds one open application per institution name until it is
                # Declined or Withdrawn. Say so here, not after all 18 stages.
                from manufacturing.models import ManufacturingApplication
                held = ManufacturingApplication.objects.filter(
                    institution_name__iexact=org.name,
                ).exclude(status__in=["Declined", "Withdrawn"]).first()
                closed = institution.applications.order_by("-created_at").first()
                has_appointment = active_appointments(request.user).filter(
                    institution=institution, role="Institutional Administrator",
                ).exists()
                if held and path == "new":
                    # This person has no link to that application yet, so give nothing away about it.
                    raise ValidationError({"name": "The compliance desk already holds an application under this name. Contact the desk before registering."})
                if held and (has_appointment or not closed):
                    raise ValidationError(
                        f"The compliance desk already holds an application for this institution, {held.reference}, "
                        f"with the status {held.status}. Contact the desk about that application. "
                        "A new one can start after it is declined or withdrawn."
                    )
                if held:
                    # Another administrator still needs to get in, so show them what is there.
                    application, started = closed, False
                else:
                    application = InstitutionApplication.objects.create(institution=institution, applicant=request.user, path=path)
            if not HubAppointment.objects.filter(institution=institution, user=request.user, role="Institutional Administrator", status="Approved").exists():
                appointment = HubAppointment.objects.create(
                    institution=institution, user=request.user, role="Institutional Administrator", status="Approved",
                    approved_by=request.user, approved_at=timezone.now(),
                )
            else:
                appointment = HubAppointment.objects.filter(institution=institution, user=request.user, role="Institutional Administrator", status="Approved").first()
            HubContext.objects.update_or_create(user=request.user, defaults={"appointment": appointment})
            if started:
                record_action(appointment, request.user, "Manufacturing institution application started", application.reference, "", application.status, {"path": path})
        return Response({"institution": {"id": str(institution.id), "organisation_id": str(org.id), "name": org.name}, "application": application_data(application), "context": context_payload(appointment)}, status=status.HTTP_201_CREATED)

    def patch(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator"})
        row = current_institution_application(appointment.institution)
        if not row:
            raise NotFound("No open institution application was found.")
        editable_application(row)
        stage_number = request.data.get("stage")
        try:
            index = int(stage_number) - 1
        except (TypeError, ValueError):
            raise ValidationError({"stage": "Choose a stage from 1 to 18."})
        if index < 0 or index >= 18 or index == 17:
            raise ValidationError({"stage": "Stage 18 is the review and submission screen."})
        answers = request.data.get("fields", request.data.get("answers", {}))
        updated = dict(row.answers)
        if index < 16:
            check_stage_fields(answers, INSTITUTION_STAGES[index], f"Stage {index + 1}")
            if index == 1 and answers.get("classification") not in CLASSIFICATIONS:
                raise ValidationError({"fields": {"classification": "Choose a manufacturing classification."}})
            if index == 4 and answers.get("model") not in PARTICIPATION_MODELS:
                raise ValidationError({"fields": {"model": "Choose a participation model."}})
            if index == 10:
                capacity = number(answers.get("capacity"), "capacity")
                if capacity < 0:
                    raise ValidationError({"fields": {"capacity": "Enter zero or more tonnes."}})
            updated[str(index)] = answers
            if index == 1:
                appointment.institution.classification = answers["classification"]
                appointment.institution.save(update_fields=["classification", "updated_at"])
            if index == 4:
                appointment.institution.requested_model = answers["model"]
                appointment.institution.save(update_fields=["requested_model", "updated_at"])
        else:
            categories = {doc.get("category") for doc in row.documents}
            missing = sorted(INSTITUTION_DOCUMENTS - categories)
            if missing:
                raise ValidationError({"documents": f"Add evidence for: {', '.join(missing)}."})
            updated[str(index)] = {"documents": len(row.documents)}
        for previous in range(index):
            if str(previous) not in updated:
                raise ValidationError({"stage": f"Complete stage {previous + 1} first."})
        if index > row.stage:
            raise ValidationError({"stage": "Complete the current stage before moving forward."})
        row.answers, row.stage = updated, max(row.stage, min(index + 1, 17))
        row.save(update_fields=["answers", "stage", "updated_at"])
        record_action(appointment, request.user, "Institutional application stage saved", row.reference, "Draft", "Draft", {"stage": index + 1})
        return Response(application_data(row))

    def add_document(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator"})
        row = current_institution_application(appointment.institution)
        if not row:
            raise NotFound("No open institution application was found.")
        editable_application(row)
        category = str(request.data.get("category", "")).strip()
        document_ref = str(request.data.get("reference", "")).strip()
        issuer = str(request.data.get("issuer", "")).strip()
        issued = parse_date(str(request.data.get("issued", "")))
        expiry = parse_date(str(request.data.get("expiry", "")))
        if category not in INSTITUTION_DOCUMENTS or not document_ref or not issuer or not issued or not expiry:
            raise ValidationError("Choose a document category and provide reference, issuer, issue date and expiry.")
        if expiry < issued:
            raise ValidationError({"expiry": "Expiry cannot be before issue date."})
        version = sum(1 for doc in row.documents if doc.get("category") == category) + 1
        row.documents = [*row.documents, {"id": str(uuid.uuid4()), "category": category, "reference": document_ref, "issuer": issuer, "issued": issued.isoformat(), "expiry": expiry.isoformat(), "version": version}]
        row.save(update_fields=["documents", "updated_at"])
        record_action(appointment, request.user, "Institutional evidence recorded", row.reference, "", category, {"document_reference": document_ref, "version": version})
        return Response(application_data(row), status=status.HTTP_201_CREATED)

    def submit(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator"})
        row = current_institution_application(appointment.institution)
        if not row:
            raise NotFound("No open institution application was found.")
        editable_application(row)
        if request.data.get("declared") is not True:
            raise ValidationError({"declared": "Tick the declaration before submission."})
        missing = [str(i + 1) for i in range(17) if str(i) not in row.answers]
        if missing:
            raise ValidationError({"stages": f"Complete stages: {', '.join(missing)}."})
        if not INSTITUTION_DOCUMENTS.issubset({item.get("category") for item in row.documents}):
            raise ValidationError({"documents": "All six supporting document categories are required."})
        with transaction.atomic():
            row.status, row.declared = "Pending independent assessment", True
            row.version += 1
            row.submitted_at = timezone.now()
            row.save(update_fields=["status", "declared", "version", "submitted_at", "updated_at"])
            institution = appointment.institution
            institution.eligibility = "Pending independent assessment"
            institution.save(update_fields=["eligibility", "updated_at"])
            org = institution.organisation
            facility_data = row.answers.get("6", {})
            capacity_data = row.answers.get("10", {})
            facility_name = str(facility_data.get("facility", "")).strip()
            if facility_name:
                HubFacility.objects.get_or_create(
                    institution=institution, name=facility_name,
                    location=str(facility_data.get("location", "")).strip(),
                    defaults={"status": "Pending review", "declared_capacity": Decimal(str(capacity_data.get("capacity", "0"))), "evidence_reference": str(facility_data.get("evidence", ""))},
                )
            from manufacturing.models import ManufacturingApplication
            try:
                desk_app = ManufacturingApplication.objects.get(source_hub_application=row.id)
            except ManufacturingApplication.DoesNotExist:
                desk_app = ManufacturingApplication.objects.create(
                    organisation=org, institution_name=org.name,
                    location=str(org.address or facility_data.get("location", "")).strip() or str(facility_data.get("location", "")),
                    classification=institution.classification or str(row.answers.get("1", {}).get("classification", "")),
                    status="Submitted", owner=request.user, source_hub_application=row.id,
                    requested_scope={"facilities": [f.reference for f in institution.facilities.all()]},
                )
            else:
                # The desk returned this application, so put it back in front of the desk.
                if desk_app.status == "Additional information required":
                    from manufacturing.services import audit_action
                    desk_app.status = "Intake review"
                    desk_app.version += 1
                    desk_app.save(update_fields=["status", "version", "updated_at"])
                    audit_action(
                        request.user, "Manufacturing application submitted again", desk_app.reference,
                        "Additional information required", desk_app.status, details={"version": desk_app.version},
                    )
            record_action(appointment, request.user, "Institutional application submitted", row.reference, "Draft", row.status, {"version": row.version, "compliance_application": desk_app.reference})
        return Response({"application": application_data(row), "compliance_application_reference": desk_app.reference})

    def reopen(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator"})
        row = current_institution_application(appointment.institution)
        if not row:
            raise NotFound("No open institution application was found.")
        if row.status != "Additional information required":
            raise ValidationError("Only a returned application can be reopened.")
        row.status, row.stage = "Draft", 16
        row.save(update_fields=["status", "stage", "updated_at"])
        record_action(appointment, request.user, "Institutional application reopened for evidence", row.reference, "Additional information required", "Draft")
        return Response(application_data(row))

    def withdraw(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator"})
        row = current_institution_application(appointment.institution)
        if not row:
            raise NotFound("No open institution application was found.")
        if row.status != "Draft":
            raise ValidationError("Only a draft application can be withdrawn.")
        row.status = "Withdrawn"
        row.save(update_fields=["status", "updated_at"])
        from manufacturing.models import ManufacturingApplication
        desk_application = ManufacturingApplication.objects.filter(source_hub_application=row.id).first()
        if desk_application and desk_application.status not in {"Declined", "Withdrawn"}:
            desk_application.status = "Withdrawn"
            desk_application.version += 1
            desk_application.save(update_fields=["status", "version", "updated_at"])
        record_action(appointment, request.user, "Institutional application withdrawn", row.reference, "Draft", "Withdrawn")
        return Response(application_data(row))


class HubInvitationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        rows = HubInvitation.objects.filter(institution=appointment.institution).select_related("facility", "issued_by")
        if appointment.role != "Institutional Administrator":
            rows = rows.filter(email__iexact=request.user.email)
        return Response([{"id": str(row.id), "email": row.email, "role": row.role, "facility": row.facility.reference if row.facility_id else None, "expires_at": row.expires_at, "used": bool(row.used_at)} for row in rows])

    def post(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator"})
        email = str(request.data.get("email", "")).strip().lower()
        role = request.data.get("role")
        if not email or role not in HUB_ROLES:
            raise ValidationError("A valid email and manufacturing role are required.")
        facility = None
        if request.data.get("facility"):
            facility = get_object_or_404(HubFacility, institution=appointment.institution, reference=request.data["facility"])
        expiry = request.data.get("expires_at")
        if expiry:
            from django.utils.dateparse import parse_datetime
            expiry = parse_datetime(str(expiry))
        else:
            expiry = timezone.now() + timedelta(days=14)
        if not expiry or expiry <= timezone.now():
            raise ValidationError({"expires_at": "Choose an expiry in the future."})
        existing = HubInvitation.objects.filter(institution=appointment.institution, email__iexact=email, used_at__isnull=True, expires_at__gt=timezone.now()).first()
        if existing:
            raise ValidationError({"email": "An active invitation already exists for this email."})
        code = secrets.token_urlsafe(32)
        row = HubInvitation.objects.create(
            code_hash=hashlib.sha256(code.encode()).hexdigest(), institution=appointment.institution,
            email=email, role=role, facility=facility, expires_at=expiry, issued_by=request.user,
        )
        invitation_url = f"{settings.MANUFACTURING_PORTAL_URL.rstrip('/')}/onboarding?{urlencode({'invitation': code})}"
        send_mail(
            "Manufacturing Hub invitation",
            f"You have been invited to join {appointment.institution.organisation.name} as {role}. Open this link to continue: {invitation_url}",
            settings.DEFAULT_FROM_EMAIL, [email], fail_silently=True,
        )
        record_action(appointment, request.user, "Manufacturing Hub invitation issued", str(row.id), "", "Issued", {"email": email, "role": role})
        return Response({"id": str(row.id), "email": row.email, "role": row.role, "facility": row.facility.reference if row.facility_id else None, "expires_at": row.expires_at, "status": "Issued"}, status=status.HTTP_201_CREATED)

    def accept(self, request):
        code = str(request.data.get("code", "")).strip()
        digest = hashlib.sha256(code.encode()).hexdigest()
        row = HubInvitation.objects.filter(code_hash=digest).select_related("institution", "facility").first()
        if not row or row.used_at or row.expires_at <= timezone.now() or row.email.lower() != request.user.email.lower():
            raise ValidationError("Invitation not found, expired or already used.")
        with transaction.atomic():
            app = ProfessionalApplication.objects.create(
                institution=row.institution, user=request.user, invitation=row, role=row.role,
                facility=row.facility, status="Draft",
            )
            row.used_at = timezone.now()
            row.save(update_fields=["used_at", "updated_at"])
            HubAuditEvent.objects.create(
                institution=row.institution, actor=request.user, role="Applicant",
                action="Manufacturing Hub invitation accepted", record_reference=app.reference,
                previous="Issued", new="Draft", details={"invitation_id": str(row.id)},
            )
        return Response(professional_data(app), status=status.HTTP_201_CREATED)


class HubProfessionalApplicationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        rows = ProfessionalApplication.objects.filter(user=request.user).select_related("user", "facility", "institution__organisation")
        appointment = active_appointments(request.user).filter(role="Institutional Administrator").first()
        if appointment:
            rows = ProfessionalApplication.objects.filter(institution=appointment.institution).select_related("user", "facility")
        return Response([professional_data(row) for row in rows])

    def post(self, request):
        path = str(request.data.get("path", "invite")).lower()
        if path == "invite":
            return HubInvitationView().accept(request)
        if path == "join":
            return InstitutionApplicationView().post(request)
        appointment = current_context(request.user)
        role = request.data.get("role")
        if path not in {"new", "existing"} or role not in HUB_ROLES:
            raise ValidationError("Choose a supported access path and professional role.")
        facility = get_object_or_404(HubFacility, institution=appointment.institution, reference=request.data.get("facility")) if request.data.get("facility") else None
        row = ProfessionalApplication.objects.create(
            institution=appointment.institution, user=request.user, role=role, facility=facility,
            line_reference=str(request.data.get("line", "")).strip(),
        )
        professional_audit(row, request.user, "Manufacturing professional application started", "", row.status, {"path": path, "role": role})
        return Response(professional_data(row), status=status.HTTP_201_CREATED)

    def patch(self, request, stage=None):
        row = get_object_or_404(ProfessionalApplication, user=request.user, status__in=["Draft", "Additional information required"], pk=request.data.get("application") or ProfessionalApplication.objects.filter(user=request.user, status__in=["Draft", "Additional information required"]).order_by("-created_at").values_list("pk", flat=True).first())
        try:
            index = int(stage) - 1
        except (TypeError, ValueError):
            raise ValidationError({"stage": "Choose a professional stage from 1 to 12."})
        if index < 0 or index >= 12 or index in {11}:
            raise ValidationError({"stage": "Stage 12 is the review and submission screen."})
        answers = request.data.get("fields", request.data.get("answers", {}))
        updated = dict(row.answers)
        if index < 9:
            check_stage_fields(answers, PROFESSIONAL_STAGES[index], f"Stage {index + 1}")
            if index == 2 and answers.get("role") != row.role:
                raise ValidationError({"fields": {"role": "The requested role comes from the invitation or application."}})
            if index == 7:
                if row.facility_id and answers.get("facility") != row.facility.reference:
                    raise ValidationError({"fields": {"facility": "Facility must match the invitation or approved appointment scope."}})
                if answers.get("facility") and not HubFacility.objects.filter(institution=row.institution, reference=answers["facility"]).exists():
                    raise ValidationError({"fields": {"facility": "Choose one of this institution's facilities."}})
                row.line_reference = str(answers.get("line", "")).strip()
            if index == 5:
                if number(answers.get("years"), "years") < 0:
                    raise ValidationError({"fields": {"years": "Enter zero or more years."}})
            updated[str(index)] = answers
        elif index == 9:
            needed = required_professional_documents(row.role)
            missing = sorted(needed - {doc.get("category") for doc in row.documents})
            if missing:
                raise ValidationError({"documents": f"Add evidence for: {', '.join(missing)}."})
            updated[str(index)] = {"documents": len(row.documents)}
        else:
            if request.data.get("declared") is not True:
                raise ValidationError({"declared": "Complete the professional declarations before continuing."})
            updated[str(index)] = {"declared": True}
        if any(str(previous) not in updated for previous in range(index)):
            raise ValidationError({"stage": "Complete each earlier stage before moving forward."})
        if index > row.stage:
            raise ValidationError({"stage": "Complete the current stage before moving forward."})
        row.answers, row.stage = updated, max(row.stage, min(index + 1, 11))
        row.save(update_fields=["answers", "stage", "line_reference", "updated_at"])
        professional_audit(row, request.user, "Manufacturing professional stage saved", "Draft", "Draft", {"stage": index + 1})
        return Response(professional_data(row))

    def add_document(self, request):
        row = get_object_or_404(ProfessionalApplication, user=request.user, status__in=["Draft", "Additional information required"], pk=request.data.get("application") or ProfessionalApplication.objects.filter(user=request.user, status__in=["Draft", "Additional information required"]).order_by("-created_at").values_list("pk", flat=True).first())
        category = str(request.data.get("category", "")).strip()
        document_ref = str(request.data.get("reference", "")).strip()
        issuer = str(request.data.get("issuer", "")).strip()
        issued, expiry = parse_date(str(request.data.get("issued", ""))), parse_date(str(request.data.get("expiry", "")))
        if category not in required_professional_documents(row.role) or not document_ref or not issuer or not issued or not expiry:
            raise ValidationError("Choose a required evidence category and provide reference, issuer, issue date and expiry.")
        if expiry < issued:
            raise ValidationError({"expiry": "Expiry cannot be before issue date."})
        version = sum(1 for doc in row.documents if doc.get("category") == category) + 1
        row.documents = [*row.documents, {"id": str(uuid.uuid4()), "category": category, "reference": document_ref, "issuer": issuer, "issued": issued.isoformat(), "expiry": expiry.isoformat(), "version": version}]
        row.save(update_fields=["documents", "updated_at"])
        professional_audit(row, request.user, "Manufacturing professional evidence recorded", "", category, {"document_reference": document_ref, "version": version})
        return Response(professional_data(row), status=status.HTTP_201_CREATED)

    def submit(self, request):
        row = get_object_or_404(ProfessionalApplication, user=request.user, pk=request.data.get("application") or ProfessionalApplication.objects.filter(user=request.user).order_by("-created_at").values_list("pk", flat=True).first())
        if row.status not in {"Draft", "Additional information required"}:
            raise ValidationError("This professional application is not open for submission.")
        if request.data.get("declared") is not True:
            raise ValidationError({"declared": "Tick the professional declarations before submission."})
        missing = [str(i + 1) for i in range(11) if str(i) not in row.answers]
        if missing:
            raise ValidationError({"stages": f"Complete stages: {', '.join(missing)}."})
        with transaction.atomic():
            row.status, row.declared, row.version, row.submitted_at = "Pending administrator approval", True, row.version + 1, timezone.now()
            row.save(update_fields=["status", "declared", "version", "submitted_at", "updated_at"])
            professional_audit(row, request.user, "Manufacturing professional application submitted", "Draft", row.status, {"version": row.version})
        return Response(professional_data(row))

    def decide(self, request, pk):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator"})
        row = get_object_or_404(ProfessionalApplication, institution=appointment.institution, pk=pk)
        if row.user_id == request.user.id or row.status != "Pending administrator approval":
            raise PermissionDenied("The institution administrator cannot approve their own appointment or a non-pending application.")
        outcome = request.data.get("outcome")
        reason = str(request.data.get("reason", "")).strip()
        if outcome not in {"Approved", "Declined", "Additional information required"} or not reason:
            raise ValidationError("Choose an appointment outcome and provide a reason.")
        if outcome == "Approved" and appointment.institution.organisation.memberships.filter(user=row.user, is_active=False).exists():
            raise ValidationError("This person's membership of the institution is suspended. Activate it before approving the appointment.")
        previous = row.status
        row.status, row.admin_approved_by, row.admin_approved_at = outcome, request.user, timezone.now()
        if outcome == "Additional information required":
            row.stage = 9
        row.save(update_fields=["status", "admin_approved_by", "admin_approved_at", "stage", "updated_at"])
        if outcome == "Approved":
            appointment_row, _ = HubAppointment.objects.update_or_create(
                institution=appointment.institution, user=row.user, professional_application=row, role=row.role,
                defaults={"facility": row.facility, "line_reference": row.line_reference,
                "delegated_authority": row.answers.get("8", {}).get("activities", "").split(","),
                "status": "Approved", "approved_by": request.user, "approved_at": timezone.now()},
            )
            from organisations.models import MembershipRole, OrganisationMembership
            OrganisationMembership.objects.get_or_create(
                organisation=appointment.institution.organisation, user=row.user,
                defaults={"role": MembershipRole.MEMBER, "title": row.role,
                          "is_active": True, "suspended_at": None,
                          "approved_by": request.user, "approved_at": timezone.now()},
            )
            HubContext.objects.update_or_create(user=row.user, defaults={"appointment": appointment_row})
        record_action(appointment, request.user, "Manufacturing Hub appointment decided", row.reference, previous, outcome, {"reason": reason, "role": row.role})
        return Response(professional_data(row))


class HubAppointmentView(APIView):
    """Let an institution's administrator see its appointments and end one."""
    permission_classes = [IsAuthenticated]

    @staticmethod
    def serialize(row):
        return {
            "id": str(row.id), "user_id": str(row.user_id), "name": row.user.full_name, "email": row.user.email,
            "role": row.role, "facility": row.facility.reference if row.facility_id else None,
            "line": row.line_reference, "status": row.status, "approved_at": row.approved_at,
        }

    def get(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator"})
        rows = appointment.institution.appointments.select_related("user", "facility").order_by("created_at")
        return Response([self.serialize(row) for row in rows])

    @transaction.atomic
    def end(self, request, pk):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator"})
        row = get_object_or_404(
            HubAppointment.objects.select_for_update(of=("self",)).select_related("user", "facility"),
            institution=appointment.institution, pk=pk,
        )
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            raise ValidationError({"reason": "Give the reason for ending this appointment."})
        if row.user_id == request.user.id:
            raise PermissionDenied("Another administrator must end your own appointment.")
        if row.status != "Approved":
            raise ValidationError("Only an approved appointment can be ended.")
        # An organisation administrator can open the hub again by themselves, so
        # ending this appointment alone would not take their access away.
        if row.role == "Institutional Administrator" and appointment.institution.organisation.memberships.filter(
            user=row.user, is_active=True, role__in=ADMIN_ROLES,
        ).exists():
            raise ValidationError("This person is still an administrator of the organisation. Change their membership first.")
        row.status = "Ended"
        row.save(update_fields=["status", "updated_at"])
        record_action(
            appointment, request.user, "Manufacturing Hub appointment ended", str(row.id),
            "Approved", row.status, {"reason": reason, "role": row.role, "user": str(row.user_id)},
        )
        return Response(self.serialize(row))


class HubFacilityView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        rows = appointment.institution.facilities.all().order_by("name")
        return Response([{
            "id": str(row.id), "reference": row.reference, "name": row.name,
            "location": row.location, "status": row.status,
            "declared_capacity": row.declared_capacity, "verified_capacity": row.verified_capacity,
            "compliance_record": row.compliance_record, "verified_at": row.verified_at,
            "evidence_reference": row.evidence_reference,
        } for row in rows])

    def post(self, request):
        appointment = current_context(request.user)
        require_participation(appointment, "service")
        require_role(appointment, {"Institutional Administrator", "Managing Director", "Facility Manager"})
        name = str(request.data.get("name", "")).strip()
        location = str(request.data.get("location", "")).strip()
        capacity = number(request.data.get("declared_capacity", 0), "declared_capacity")
        evidence = str(request.data.get("evidence_reference", "")).strip()
        if not name or not location or capacity < 0 or not evidence:
            raise ValidationError("Facility name, location, non-negative capacity and evidence reference are required.")
        row, created = HubFacility.objects.get_or_create(
            institution=appointment.institution, name=name, location=location,
            defaults={"declared_capacity": capacity, "evidence_reference": evidence},
        )
        if not created:
            if row.status == "Operational":
                raise ValidationError("An operational facility cannot be overwritten. Submit a new version for review.")
            row.declared_capacity, row.evidence_reference = capacity, evidence
            row.status = "Pending review"
            row.save(update_fields=["declared_capacity", "evidence_reference", "status", "updated_at"])
        record_action(appointment, request.user, "Manufacturing facility submitted", row.reference, "", row.status, {"capacity": str(capacity), "evidence": evidence})
        return Response({"id": str(row.id), "reference": row.reference, "status": row.status}, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class HubJourneyView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        rows = HubJourney.objects.filter(institution=appointment.institution).select_related("facility")
        return Response([self.serialize(row) for row in rows])

    @staticmethod
    def serialize(row):
        return {
            "id": str(row.id), "reference": row.reference, "facility": row.facility.reference if row.facility_id else None,
            "demand": row.demand, "grade_percent": row.grade_percent, "recovery_percent": row.recovery_percent,
            "rfq": row.rfq_status, "commitment": row.commitment_status, "received": row.received,
            "allocated": row.allocated, "consumed": row.consumed, "output": row.output,
            "quality": row.quality, "released": row.released, "dispatched": row.dispatched,
            "delivered": row.delivered, "settled": row.settled, "order_status": row.order_status,
            "delivered_quantity": row.delivered_quantity,
            "hold": row.hold, "planned": row.planned, "reserved": row.reserved,
            "references": {key: getattr(row, key) for key in (
                "demand_reference", "rfq_reference", "commitment_reference", "lot_reference",
                "order_reference", "batch_reference", "release_reference", "dispatch_reference",
                "delivery_reference", "settlement_reference",
            )},
        }

    def post(self, request):
        appointment = current_context(request.user)
        require_participation(appointment, "buyer")
        demand = number(request.data.get("demand"), "demand")
        grade = number(request.data.get("grade_percent", 0), "grade_percent")
        recovery = number(request.data.get("recovery_percent", 0), "recovery_percent")
        if demand <= 0 or not Decimal("0") <= grade <= Decimal("100") or not Decimal("0") <= recovery <= Decimal("100"):
            raise ValidationError("Demand must be above zero and grade and recovery must be between 0 and 100 percent.")
        facility = None
        if request.data.get("facility"):
            facility = get_object_or_404(HubFacility, institution=appointment.institution, reference=request.data["facility"])
        row = HubJourney.objects.create(
            institution=appointment.institution, facility=facility, demand=demand,
            grade_percent=grade, recovery_percent=recovery,
            origin_material=str(request.data.get("material", "")).strip(),
        )
        record_action(appointment, request.user, "Manufacturing demand created", row.reference, "", "Draft", {"quantity": str(demand), "facility": facility.reference if facility else None})
        return Response(self.serialize(row), status=status.HTTP_201_CREATED)

    @transaction.atomic
    def step(self, request, reference_value):
        appointment = current_context(request.user)
        ManufacturingInstitution.objects.select_for_update().get(pk=appointment.institution_id)
        row = get_object_or_404(HubJourney.objects.select_for_update(), institution=appointment.institution, reference=reference_value)
        step = str(request.data.get("step", ""))
        output = number(request.data.get("output"), "output") if request.data.get("output") is not None else None
        refusal = step_refusal(appointment, row, step, output)
        if refusal:
            raise ValidationError({"step": refusal})
        previous = row.order_status if step in {"releaseOrder", "start", "hold", "complete"} else row.commitment_status
        outbound = step in {"rfq", "commit", "receive", "qualityRelease", "dispatch", "delivery", "settle"}
        if step == "rfq":
            row.rfq_status, row.rfq_reference = "Submitted", row.rfq_reference or "RFQ-" + row.reference
        elif step == "commit":
            row.commitment_status, row.reserved = "Accepted", row.demand
            row.commitment_reference = row.commitment_reference or "COM-" + row.reference
        elif step == "receive":
            received = number(request.data.get("received", row.demand - row.received), "received")
            remaining = row.demand - row.received
            if received <= 0 or received > remaining:
                raise ValidationError({"received": f"Received quantity must be positive and cannot exceed the remaining {remaining} tonnes."})
            row.received += received
            row.lot_reference = row.lot_reference or "LOT-" + row.reference
        elif step == "plan":
            row.planned, row.order_status = True, "Planned"
            row.order_reference = row.order_reference or "ORD-" + row.reference
        elif step == "allocate":
            allocated = number(request.data.get("allocated", row.demand), "allocated")
            if allocated <= 0 or allocated > row.received:
                raise ValidationError({"allocated": "Allocation must be positive and no greater than received material."})
            row.allocated = allocated
        elif step == "releaseOrder":
            row.order_status = "Released"
        elif step == "start":
            row.order_status, row.batch_reference = "In production", row.batch_reference or "BAT-" + row.reference
            row.consumed = row.allocated
        elif step == "hold":
            row.hold = not row.hold
        elif step == "complete":
            row.output, row.order_status = output, "Completed"
        elif step == "qualityRelease":
            row.released, row.release_reference = row.output, row.release_reference or "REL-" + row.reference
        elif step == "dispatch":
            row.dispatched, row.dispatch_reference = row.released, row.dispatch_reference or "DSP-" + row.reference
        elif step == "delivery":
            remaining = row.dispatched - row.delivered_quantity
            quantity = number(request.data.get("quantity", remaining), "quantity")
            if quantity <= 0 or quantity > remaining:
                raise ValidationError({"quantity": f"Enter a delivery quantity above zero and no greater than the remaining {remaining} tonnes."})
            row.delivered_quantity += quantity
            row.delivered = row.delivered_quantity >= row.dispatched
            row.delivery_reference = row.delivery_reference or "DEL-" + row.reference
        elif step == "settle":
            row.settled, row.settlement_reference = True, row.settlement_reference or "SET-" + row.reference
        update_fields = [f.name for f in row._meta.fields if f.name not in {"id", "created_at", "updated_at", "institution", "facility"}]
        row.save(update_fields=[*update_fields, "updated_at"])
        details = {"step": step, "output": str(output) if output is not None else None, "demand": str(row.demand), "journey": row.reference}
        record_action(appointment, request.user, f"Manufacturing journey {step}", row.reference, str(previous), str(getattr(row, {"rfq": "rfq_status", "commit": "commitment_status", "receive": "received", "plan": "order_status", "allocate": "allocated", "releaseOrder": "order_status", "start": "order_status", "hold": "hold", "complete": "output", "qualityRelease": "released", "dispatch": "dispatched", "delivery": "delivered", "settle": "settled"}.get(step, "order_status"))), details, outbound=outbound)
        return Response(self.serialize(row))


class HubBidView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        return Response([{"reference": row.reference, "opportunity": row.opportunity_reference, "facility": row.facility.reference if row.facility_id else None, "quantity": row.quantity, "price": row.price, "currency": row.currency, "status": row.status} for row in HubBid.objects.filter(institution=appointment.institution).select_related("facility")])

    @transaction.atomic
    def post(self, request):
        appointment = current_context(request.user)
        ManufacturingInstitution.objects.select_for_update().get(pk=appointment.institution_id)
        require_participation(appointment, "service")
        require_role(appointment, {"Institutional Administrator", "Managing Director", "Commercial Manager", "Authorised Commercial Signatory"})
        quantity, price = number(request.data.get("quantity"), "quantity"), number(request.data.get("price"), "price")
        opportunity = str(request.data.get("opportunity_reference", "")).strip()
        if quantity <= 0 or price < 0 or not opportunity:
            raise ValidationError("Opportunity reference, positive capacity and non-negative price are required.")
        facility = appointment.facility if appointment.facility_id else get_object_or_404(HubFacility, institution=appointment.institution, reference=request.data.get("facility"), status="Operational")
        facility_scope(appointment, facility)
        used = sum((x.quantity for x in appointment.institution.bids.filter(facility=facility, status="Selected")), Decimal("0"))
        reserved = sum((x.reserved for x in appointment.institution.journeys.filter(facility=facility)), Decimal("0"))
        available = facility.verified_capacity - used - reserved
        if appointment.institution.eligibility != "Verified" or quantity > available:
            raise ValidationError({"quantity": "Bid exceeds verified operational capacity or institution eligibility is restricted."})
        row = HubBid.objects.create(institution=appointment.institution, facility=facility, opportunity_reference=opportunity, quantity=quantity, price=price, currency=str(request.data.get("currency", "USD")).upper(), status="Submitted", created_by=request.user)
        record_action(appointment, request.user, "Manufacturing service bid submitted", row.reference, "Draft", "Submitted", {"opportunity": opportunity, "quantity": str(quantity)}, outbound=True)
        return Response({"reference": row.reference, "status": row.status}, status=status.HTTP_201_CREATED)


class HubRequirementView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        return Response([{"id": str(row.id), "kind": row.kind, "payload": row.payload, "status": row.status, "created_at": row.created_at} for row in appointment.institution.requirements.all()])

    def post(self, request):
        appointment = current_context(request.user)
        kind = str(request.data.get("kind", ""))
        allowed = {"Finance": {"Institutional Administrator", "Finance Director", "Finance Manager", "Cost Accountant", "Treasury Officer", "Financial Controller"}, "Insurance": {"Institutional Administrator", "Managing Director", "Finance Director", "Finance Manager"}}
        if kind not in allowed:
            raise ValidationError({"kind": "Choose Finance or Insurance."})
        require_role(appointment, allowed[kind])
        payload = request.data.get("payload")
        if not isinstance(payload, dict) or not payload:
            raise ValidationError({"payload": "Provide the requirement details."})
        row = HubRequirement.objects.create(institution=appointment.institution, kind=kind, payload=payload, submitted_by=request.user)
        _, event = record_action(appointment, request.user, f"Manufacturing {kind.lower()} requirement submitted", str(row.id), "", "Submitted", {"requirement_id": str(row.id), "kind": kind, "payload": payload}, outbound=True)
        row.outbound_event_id = event.event_id if event else None
        row.save(update_fields=["outbound_event_id", "updated_at"])
        return Response({"id": str(row.id), "kind": row.kind, "status": row.status, "event_id": row.outbound_event_id}, status=status.HTTP_201_CREATED)


class HubDraftRecordView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        rows = appointment.institution.draft_records.all()
        tab = request.query_params.get("tab")
        if tab:
            rows = rows.filter(tab=tab)
        return Response([{"reference": row.reference, "section": row.section, "tab": row.tab, "name": row.name, "details": row.details, "status": row.status} for row in rows])

    def post(self, request):
        appointment = current_context(request.user)
        section, tab = str(request.data.get("section", "")).strip(), str(request.data.get("tab", "")).strip()
        name, details = str(request.data.get("name", "")).strip(), str(request.data.get("details", "")).strip()
        if not section or not tab or not name or not details:
            raise ValidationError("Section, tab, name and details are required.")
        if not settings_tab_allowed(appointment.role, tab):
            raise PermissionDenied("Your manufacturing role cannot update this settings tab.")
        row = HubDraftRecord.objects.create(institution=appointment.institution, section=section, tab=tab, name=name, details=details, created_by=request.user)
        record_action(appointment, request.user, "Manufacturing Hub register entry created", row.reference, "", "Draft", {"section": section, "tab": tab})
        return Response({"reference": row.reference, "status": row.status}, status=status.HTTP_201_CREATED)


class HubCostView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        rows = appointment.institution.cost_records.all()
        return Response([{"id": str(row.id), "journey": row.journey.reference if row.journey_id else None, "name": row.name, "amount_usd": row.amount_usd} for row in rows])

    def post(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator", "Finance Director", "Finance Manager", "Cost Accountant", "Financial Controller"})
        name, amount = str(request.data.get("name", "")).strip(), number(request.data.get("amount_usd"), "amount_usd")
        if not name or amount < 0:
            raise ValidationError("Cost name and non-negative USD amount are required.")
        journey = get_object_or_404(HubJourney, institution=appointment.institution, reference=request.data["journey"]) if request.data.get("journey") else None
        row = HubCostRecord.objects.create(institution=appointment.institution, journey=journey, name=name, amount_usd=amount, recorded_by=request.user)
        if journey:
            journey.costs_total += amount
            journey.save(update_fields=["costs_total", "updated_at"])
        record_action(appointment, request.user, "Manufacturing cost recorded", journey.reference if journey else str(row.id), "", str(amount), {"cost": name})
        return Response({"id": str(row.id), "name": row.name, "amount_usd": row.amount_usd}, status=status.HTTP_201_CREATED)


class HubDiscrepancyView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        rows = HubDiscrepancy.objects.filter(journey__institution=appointment.institution).select_related("journey")
        return Response([{"reference": row.reference, "journey": row.journey.reference, "quantity": row.quantity, "status": row.status, "resolution_reference": row.resolution_reference, "rationale": row.rationale} for row in rows])

    def post(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator", "Plant Manager", "Production Manager", "Inventory Manager", "Materials Controller", "Quality Control Officer", "Internal Auditor"})
        journey = get_object_or_404(HubJourney, institution=appointment.institution, reference=request.data.get("journey"))
        quantity = number(request.data.get("quantity"), "quantity")
        reason = str(request.data.get("rationale", "")).strip()
        if quantity == 0 or not reason:
            raise ValidationError("A non-zero variance and written rationale are required.")
        row = HubDiscrepancy.objects.create(journey=journey, quantity=quantity, rationale=reason, created_by=request.user)
        record_action(appointment, request.user, "Manufacturing journey discrepancy raised", row.reference, "", "Open", {"journey": journey.reference, "quantity": str(quantity), "rationale": reason})
        return Response({"reference": row.reference, "status": row.status}, status=status.HTTP_201_CREATED)

    def patch(self, request, reference_value):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator", "Plant Manager", "Production Manager", "Quality Control Officer", "Internal Auditor"})
        row = get_object_or_404(HubDiscrepancy, reference=reference_value, journey__institution=appointment.institution)
        if row.status != "Open":
            raise ValidationError("Only an open discrepancy can be resolved.")
        resolution = str(request.data.get("resolution_reference", "")).strip()
        reason = str(request.data.get("rationale", "")).strip()
        if not resolution or not reason:
            raise ValidationError("Resolution reference and rationale are required.")
        row.status, row.resolution_reference, row.rationale, row.resolved_by = "Resolved", resolution, reason, request.user
        row.save(update_fields=["status", "resolution_reference", "rationale", "resolved_by", "updated_at"])
        record_action(appointment, request.user, "Manufacturing journey discrepancy resolved", row.reference, "Open", "Resolved", {"resolution_reference": resolution, "rationale": reason})
        return Response({"reference": row.reference, "status": row.status})


class HubAuditView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator", "Internal Auditor"})
        rows = appointment.institution.audit_events.order_by("created_at")
        return Response([{"id": str(row.id), "time": row.created_at, "actor": str(row.actor_id) if row.actor_id else None, "role": row.role, "action": row.action, "record": row.record_reference, "previous": row.previous, "new": row.new, "details": row.details} for row in rows])


class HubIntegrationView(APIView):
    """Accept signed, idempotent decisions from Beldium's internal services."""
    permission_classes = [AllowAny]

    def post(self, request, kind):
        raw_body = request.body
        if not verify_signature(raw_body, request.headers.get("X-Beldium-Signature", "")):
            raise PermissionDenied("A valid Beldium integration signature is required.")
        try:
            envelope = json.loads(raw_body)
        except (TypeError, ValueError):
            raise ValidationError("The integration event must be valid JSON.")
        event_id = envelope.get("eventId")
        source, key = envelope.get("source"), envelope.get("idempotencyKey")
        schema = envelope.get("schemaVersion")
        payload = envelope.get("payload")
        required_source = {"eligibility": "manufacturing-compliance", "buyer": "marketplace", "finance": "finance", "insurance": "insurance", "facility": "manufacturing-compliance", "quality": "quality-control", "commitment": "marketplace", "bid": "marketplace"}
        if kind not in required_source or source != required_source[kind] or not event_id or not key or schema != 1 or not isinstance(payload, dict):
            raise ValidationError("The integration event source or envelope is invalid.")
        try:
            event_id = uuid.UUID(str(event_id))
        except (TypeError, ValueError, AttributeError):
            raise ValidationError({"eventId": "Provide a valid event UUID."})
        if not isinstance(key, str) or len(key) > 100:
            raise ValidationError({"idempotencyKey": "Provide an idempotency key of no more than 100 characters."})
        from organisations.models import Organisation
        org_id = envelope.get("institution")
        try:
            org_id = uuid.UUID(str(org_id))
        except (TypeError, ValueError, AttributeError):
            raise ValidationError({"institution": "Provide a valid institution identifier."})
        organisation = get_object_or_404(Organisation, pk=org_id)
        institution = get_object_or_404(ManufacturingInstitution, organisation=organisation)
        payload_hash = hashlib.sha256(raw_body).hexdigest()
        with transaction.atomic():
            institution = ManufacturingInstitution.objects.select_for_update().get(pk=institution.pk)
            prior = HubIntegrationInbox.objects.filter(event_id=event_id).first()
            if prior:
                if prior.payload_hash != payload_hash:
                    raise ValidationError("An event identifier cannot be reused with different content.")
                # An eligibility event that left no decision in the history was ignored
                # the first time. Say so again, in case the first answer was lost.
                ignored = kind == "eligibility" and not institution.decision_history.filter(event_id=event_id).exists()
                return Response({"accepted": True, "duplicate": True, **({"superseded": True} if ignored else {})})
            if HubIntegrationInbox.objects.filter(source=source, idempotency_key=key).exists():
                raise ValidationError("The idempotency key was already used by another event.")
            HubIntegrationInbox.objects.create(event_id=event_id, source=source, idempotency_key=key, schema_version=schema, payload_hash=payload_hash)
            if kind in {"eligibility", "buyer", "finance", "insurance"}:
                value = str(payload.get("value", "")).strip()
                allowed = {"eligibility": {"Approved", "Conditionally approved", "Restricted", "Deferred", "Declined", "Verified", "Additional information required", "Awaiting independent approval", "Accepted", "Intake review", "Assessment assigned", "Assessment in progress", "Withdrawn"}, "buyer": {"Verified", "Restricted"}, "finance": {"Approved", "Restricted"}, "insurance": {"Covered", "Restricted"}}[kind]
                if value not in allowed:
                    raise ValidationError({"payload.value": "The decision value is not supported."})
                source_application = ""
                source_version = None
                newest = True
                if kind == "eligibility":
                    source_application = str(envelope.get("record", "")).strip()
                    try:
                        source_version = int(envelope.get("recordVersion"))
                    except (TypeError, ValueError):
                        raise ValidationError({"recordVersion": "Eligibility events require a positive source version."})
                    if not source_application or source_version < 1:
                        raise ValidationError({"recordVersion": "Eligibility events require an application reference and positive source version."})
                    prior = [
                        (str(decision.payload.get("value", "")).strip(), int(decision.payload.get("_source_version", 0)))
                        for decision in institution.decision_history.filter(kind=kind).only("payload")
                        if decision.payload.get("_source_application") == source_application
                    ]
                    newest = all(source_version > version for _, version in prior)
                    # Only a newer decision puts a decision out of date. A request for
                    # information sent after it must not make the hub drop a restriction.
                    if value in ELIGIBILITY_DECISIONS:
                        current = all(source_version > version for earlier, version in prior if earlier in ELIGIBILITY_DECISIONS)
                    else:
                        current = newest
                    if not current:
                        return Response({"accepted": True, "superseded": True})
                raw_value = value
                if kind == "eligibility":
                    from manufacturing.models import ManufacturingApplication
                    desk_application = get_object_or_404(ManufacturingApplication, reference=source_application, organisation=institution.organisation)
                    # A decision that arrives late keeps the newer status of the application.
                    if desk_application.source_hub_application and newest:
                        app = get_object_or_404(InstitutionApplication, pk=desk_application.source_hub_application, institution=institution)
                        app_status = {
                            "Approved": "Approved",
                            "Verified": "Approved",
                            "Accepted": "Pending independent assessment",
                            "Intake review": "Pending independent assessment",
                            "Assessment assigned": "Pending independent assessment",
                            "Assessment in progress": "Pending independent assessment",
                            "Conditionally approved": "Conditionally approved",
                            "Restricted": "Suspended",
                            "Deferred": "Deferred",
                            "Declined": "Declined",
                            "Additional information required": "Additional information required",
                            "Awaiting independent approval": "Pending independent assessment",
                            "Withdrawn": "Withdrawn",
                        }[raw_value]
                        app.status = app_status
                        app.version += 1
                        app.save(update_fields=["status", "version", "updated_at"])
                    eligibility_value = ELIGIBILITY_DECISIONS.get(raw_value)
                    value = eligibility_value or raw_value
                    if eligibility_value:
                        institution.eligibility = eligibility_value
                        if eligibility_value == "Verified":
                            institution.confirmed_model = institution.requested_model
                elif kind == "buyer": institution.buyer_eligibility = value
                elif kind == "finance": institution.purchasing_capacity = value
                else: institution.insurance_coverage = value
                if kind == "eligibility":
                    update_fields = ["updated_at"]
                    if eligibility_value:
                        update_fields.append("eligibility")
                        if eligibility_value == "Verified":
                            update_fields.append("confirmed_model")
                else:
                    update_fields = [{"buyer": "buyer_eligibility", "finance": "purchasing_capacity", "insurance": "insurance_coverage"}[kind], "updated_at"]
                institution.save(update_fields=update_fields)
                version = (institution.decision_history.filter(kind=kind).order_by("-version").values_list("version", flat=True).first() or 0) + 1
                history_payload = dict(payload)
                if kind == "eligibility":
                    history_payload["_source_application"] = source_application
                    history_payload["_source_version"] = source_version
                HubDecision.objects.create(institution=institution, kind=kind, value=value, source=source, source_record=str(payload.get("record", "")), version=version, event_id=event_id, actor=str(envelope.get("actor", source)), event_time=parse_datetime(str(envelope.get("time", ""))) or timezone.now(), payload=history_payload)
            elif kind == "facility":
                facility = get_object_or_404(HubFacility, institution=institution, reference=payload.get("facility"))
                value = str(payload.get("status", ""))
                if value not in {"Operational", "Restricted", "Suspended"}:
                    raise ValidationError({"payload.status": "Choose Operational, Restricted or Suspended."})
                facility.status, facility.verified_capacity = value, number(payload.get("verified_capacity", 0), "verified_capacity")
                facility.compliance_record = str(payload.get("record", ""))
                facility.verified_by, facility.verified_at = source, timezone.now()
                facility.save(update_fields=["status", "verified_capacity", "compliance_record", "verified_by", "verified_at", "updated_at"])
            elif kind == "quality":
                journey = get_object_or_404(HubJourney, institution=institution, reference=payload.get("journey"))
                if journey.output <= 0 or journey.released:
                    raise ValidationError("Quality results require a completed, unreleased output.")
                result = str(payload.get("result", ""))
                if result not in {"Passed", "Failed", "Conditional"}:
                    raise ValidationError({"payload.result": "Choose Passed, Failed or Conditional."})
                journey.quality, journey.source_quality = result, str(payload.get("record", ""))
                journey.save(update_fields=["quality", "source_quality", "updated_at"])
            elif kind == "commitment":
                journey = get_object_or_404(HubJourney, institution=institution, reference=payload.get("journey"))
                if journey.commitment_status != "Not accepted":
                    raise ValidationError("A manufacturing journey can receive only one marketplace commitment decision.")
                outcome = str(payload.get("status", ""))
                if outcome not in {"Accepted", "Declined"}:
                    raise ValidationError({"payload.status": "Choose Accepted or Declined."})
                journey.commitment_status = outcome
                if outcome == "Accepted":
                    journey.reserved = journey.demand
                    journey.commitment_reference = str(payload.get("record", ""))
                journey.save(update_fields=["commitment_status", "reserved", "commitment_reference", "updated_at"])
            else:
                bid = get_object_or_404(HubBid, institution=institution, reference=payload.get("bid"))
                outcome = str(payload.get("status", ""))
                if bid.status != "Submitted" or outcome not in {"Selected", "Declined"}:
                    raise ValidationError("Only a submitted bid can receive a Selected or Declined marketplace decision.")
                if outcome == "Selected":
                    facility = bid.facility
                    reserved = sum((x.reserved for x in institution.journeys.filter(facility=facility)), Decimal("0"))
                    selected = sum((x.quantity for x in institution.bids.filter(facility=facility, status="Selected")), Decimal("0"))
                    if institution.eligibility != "Verified" or not facility or facility.status != "Operational" or bid.quantity > facility.verified_capacity - reserved - selected:
                        raise ValidationError("Selected bid exceeds verified operational capacity or eligibility.")
                bid.status = outcome
                bid.save(update_fields=["status", "updated_at"])
            return Response({"accepted": True, "event_id": str(event_id)})


class HubIntegrationEventOutboxView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        appointment = current_context(request.user)
        require_role(appointment, {"Institutional Administrator", "Internal Auditor"})
        rows = appointment.institution.outbox_events.order_by("created_at")
        return Response([{"event_id": str(row.event_id), "type": row.event_type, "record": row.record_reference, "version": row.record_version, "payload": row.payload, "signature": row.signature, "status": row.delivery_status} for row in rows])
