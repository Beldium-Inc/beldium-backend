import secrets
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from manufacturing.models import (
    CLASSIFICATIONS, COMPLIANCE_ROLES, ASSESSMENT_AREAS, AssessmentAssignment,
    ExternalAssessmentInstitution, ManufacturingApplication, ProfessionalAccessRequest,
    ProfessionalApplication, ProfessionalEligibilityRecord, ProfessionalInvitation,
    RegisterRecord,
)
from manufacturing.permissions import (
    active_principal_records, current_role, professional_record, require_role, require_writer,
)
from manufacturing.serializers import (
    ExternalInstitutionSerializer, ProfessionalAccessRequestSerializer,
    ProfessionalApprovalSerializer, ProfessionalDecisionSerializer,
    ProfessionalInvitationCreateSerializer, ProfessionalStageSerializer,
)
from manufacturing.services import REVIEW_GATES, STAGE_FIELDS, audit_action, validate_stage

User = get_user_model()

HEAD = "Head of Manufacturing Compliance"
INTAKE = "Application Intake Officer"
COMPETENCY = "Professional Competency Verification Officer"
APPROVER = "Senior Manufacturing Compliance Approver"
APPEALS = "Appeals and Reconsideration Officer"
ASSESSOR = "Independent industrial assessor"


def _invite_json(row, code=""):
    data = {
        "id": str(row.id), "reference": row.reference, "email": row.email, "name": row.name,
        "role": row.role, "institution": row.institution, "classification": row.classification,
        "jurisdiction": row.jurisdiction, "competency_scope": row.competency_scope,
        "proposed_authority": row.proposed_authority, "expires_at": row.expires_at,
        "status": row.status,
    }
    if code:
        data["code"] = code
    return data


def expire_old_invitations(email):
    """Close invitations for this email whose date has passed, so a new one can be issued."""
    now = timezone.now()
    ProfessionalInvitation.objects.filter(
        email__iexact=email, status="Issued", expires_at__lte=now,
    ).update(status="Expired", updated_at=now)


class ProfessionalApplicationMeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        application = ProfessionalApplication.objects.filter(user=request.user).order_by("-created_at").first()
        record = professional_record(request.user, require_mfa=False)
        return Response({
            "application": {
                "id": str(application.id), "reference": application.reference, "role": application.role,
                "classification": application.classification, "institution": application.institution,
                "jurisdiction": application.jurisdiction, "stages": application.stages,
                "current_stage": application.current_stage, "version": application.version,
                "status": application.status, "submitted_at": application.submitted_at,
            } if application else None,
            "professional_record": {
                "reference": record.reference, "role": record.role, "authority": record.authority,
                "jurisdiction": record.jurisdiction, "status": record.status, "valid_until": record.valid_until,
                "version": record.version,
            } if record else None,
        })

    def post(self, request):
        data = request.data
        if ProfessionalApplication.objects.filter(user=request.user, status__in=["Draft", "Pending assessment", "Awaiting independent approval", "Additional evidence required", "Entitlement required"]).exists():
            raise ValidationError("You already have a manufacturing professional application in progress.")
        role = data.get("role")
        if role not in COMPLIANCE_ROLES:
            raise ValidationError({"role": "Choose a manufacturing compliance role."})
        institution = str(data.get("institution", "")).strip()
        jurisdiction = str(data.get("jurisdiction", "")).strip()
        reason = str(data.get("reason", "")).strip()
        if not institution or not jurisdiction or not reason:
            raise ValidationError("Institution, jurisdiction and reason are required.")
        application = ProfessionalApplication.objects.create(
            user=request.user, role=role, classification=CLASSIFICATIONS[0], institution=institution,
            jurisdiction=jurisdiction, entitlement_requested=True, stages={"entitlement_reason": reason},
        )
        audit_action(request.user, "Sector entitlement application initiated", application.reference, "", application.status, reason)
        return Response({"id": str(application.id), "reference": application.reference, "status": application.status}, status=status.HTTP_201_CREATED)


class ProfessionalBootstrapView(APIView):
    """Let authenticated Beldium staff establish the first desk principals."""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        if not (request.user.is_staff or request.user.is_superuser):
            raise PermissionDenied("Only Beldium staff can bootstrap manufacturing desk principals.")
        role = str(request.data.get("role", "")).strip()
        if role not in {HEAD, APPROVER}:
            raise ValidationError({"role": "Bootstrap is limited to the Head or Senior Manufacturing Compliance Approver."})
        email = str(request.data.get("email", "")).strip().lower()
        jurisdiction = str(request.data.get("jurisdiction", "")).strip()
        if not email or not jurisdiction:
            raise ValidationError("Provide the principal's email and jurisdiction.")
        target = User.objects.filter(email__iexact=email, is_active=True).first()
        if not target:
            raise ValidationError({"email": "Choose an active Beldium user account."})
        if target.pk == request.user.pk:
            raise PermissionDenied("A staff member cannot appoint themselves as a manufacturing desk principal.")
        from accounts import mfa
        if not mfa.is_enabled(target):
            raise ValidationError({"email": "The principal must enable two-step sign-in before appointment."})
        active_principal_roles = {HEAD, APPROVER}
        if any(record.role in active_principal_roles for record in active_principal_records(user=target)):
            raise ValidationError({"email": "This person already holds an active manufacturing desk principal role."})
        if ProfessionalApplication.objects.filter(
            user=target, role__in=active_principal_roles, status="Awaiting independent approval",
            recommendation="Staff bootstrap approval",
        ).exists():
            raise ValidationError({"email": "This person already has a pending desk principal appointment."})
        if active_principal_records(role=role):
            raise ValidationError({"role": "An active principal for this role already exists; use the normal appointment workflow."})
        now = timezone.now()
        application = ProfessionalApplication.objects.create(
            user=target, role=role, classification="Beldium compliance personnel",
            institution="Beldium", jurisdiction=jurisdiction, entitlement_requested=True,
            status="Awaiting independent approval", recommendation="Staff bootstrap approval",
            rationale="Initial manufacturing compliance desk appointment requested by Beldium staff.",
            reviewer=request.user, submitted_at=now,
        )
        audit_action(request.user, "Manufacturing desk principal appointment requested", application.reference,
                     "Unappointed", application.status, application.rationale,
                     {"role": role, "user": str(target.pk), "second_approver_required": True})
        return Response({"id": str(application.id), "reference": application.reference, "user_id": str(target.pk),
                         "role": role, "status": application.status, "second_approver_required": True}, status=status.HTTP_201_CREATED)


class ProfessionalBootstrapCancelView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        if not (request.user.is_staff or request.user.is_superuser):
            raise PermissionDenied("Only Beldium staff can cancel a desk principal request.")
        application = get_object_or_404(ProfessionalApplication.objects.select_for_update(), pk=pk)
        if (application.reviewer_id != request.user.id
                or application.recommendation != "Staff bootstrap approval"
                or application.status != "Awaiting independent approval"):
            raise PermissionDenied("Only the requesting staff member can cancel an open bootstrap request.")
        previous = application.status
        application.status = "Declined"
        application.rationale = "Bootstrap appointment request cancelled by the requesting staff member."
        application.decided_at = timezone.now()
        application.version += 1
        application.save(update_fields=["status", "rationale", "decided_at", "version", "updated_at"])
        audit_action(request.user, "Manufacturing desk principal request cancelled", application.reference,
                     previous, application.status, application.rationale)
        return Response({"reference": application.reference, "status": application.status})


class ProfessionalStageView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, stage):
        application = get_object_or_404(
            ProfessionalApplication.objects.filter(user=request.user, status__in={"Draft", "Additional evidence required"}).order_by("-updated_at"),
        )
        if application.status not in {"Draft", "Additional evidence required"}:
            raise ValidationError("Only a draft or returned application can be changed.")
        index = int(stage) - 1
        serializer = ProfessionalStageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        fields = serializer.validated_data["fields"]
        if any(str(previous) not in application.stages for previous in range(index)):
            raise ValidationError({"stage": "Complete each earlier stage before moving forward."})
        validate_stage(application, index, fields)
        stages = dict(application.stages)
        stages[str(index)] = fields
        application.stages = stages
        application.current_stage = max(application.current_stage, index)
        application.save(update_fields=["stages", "current_stage", "updated_at"])
        audit_action(request.user, "Professional application stage saved", application.reference, "", "Draft", details={"stage": index + 1})
        return Response({"stage": index + 1, "current_stage": application.current_stage + 1, "stages": stages})


class ProfessionalSubmitView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        application = get_object_or_404(
            ProfessionalApplication.objects.filter(user=request.user, status__in={"Draft", "Additional evidence required"}).order_by("-updated_at"),
        )
        if application.status not in {"Draft", "Additional evidence required"}:
            raise ValidationError("This application is not open for submission.")
        confirmed = request.data.get("confirmed") is True or request.data.get("confirmation") is True
        if not confirmed:
            raise ValidationError({"confirmed": "Confirm the declaration before submitting."})
        missing = [str(index + 1) for index in range(15) if str(index) not in application.stages]
        if missing:
            raise ValidationError({"stages": f"Complete stages: {', '.join(missing)}."})
        application.version += 1
        application.status = "Pending assessment"
        application.submitted_at = timezone.now()
        application.jurisdiction = str(application.stages.get("10", {}).get("jurisdiction", application.jurisdiction)).strip()
        application.process_scope = str(application.stages.get("8", {}).get("process", application.process_scope)).strip()
        application.material_scope = str(application.stages.get("8", {}).get("material", application.material_scope)).strip()
        application.save(update_fields=["version", "status", "submitted_at", "jurisdiction", "process_scope", "material_scope", "updated_at"])
        audit_action(request.user, "Professional application submitted", application.reference, "Draft", application.status, details={"version": application.version})
        return Response({"reference": application.reference, "status": application.status, "version": application.version})


class InvitationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        role = current_role(request.user)
        institution = ExternalAssessmentInstitution.objects.filter(administrator=request.user, status="Approved").first()
        if role != HEAD and not institution:
            raise PermissionDenied("Only the Head or an approved external assessment institution administrator may view invitations.")
        rows = ProfessionalInvitation.objects.all() if role == HEAD else ProfessionalInvitation.objects.filter(external_institution=institution)
        return Response([_invite_json(row) for row in rows.order_by("-created_at")])

    def post(self, request):
        role = current_role(request.user)
        institution = ExternalAssessmentInstitution.objects.filter(administrator=request.user, status="Approved").first()
        if role != HEAD and not institution:
            raise PermissionDenied("Only the Head or an approved external institution administrator may issue invitations.")
        serializer = ProfessionalInvitationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        attrs = serializer.validated_data
        email = attrs["email"].lower()
        if User.objects.filter(email__iexact=email).exists():
            raise ValidationError({"email": "This person already has a Beldium identity. Ask them to request entitlement instead."})
        if ProfessionalInvitation.objects.filter(email__iexact=email, status="Issued", expires_at__gt=timezone.now()).exists():
            raise ValidationError({"email": "An active invitation already exists for this email."})
        expire_old_invitations(email)
        if institution:
            attrs.update({"role": "Industrial Facility Inspector", "classification": "External assessment institution", "institution": institution.name, "external_institution": institution})
        code = secrets.token_urlsafe(32)
        row = ProfessionalInvitation.objects.create(**attrs, code_hash=__import__("hashlib").sha256(code.encode()).hexdigest(), issuer=request.user)
        audit_action(request.user, "Professional invitation issued", row.reference, "", row.status, details={"email": row.email})
        return Response(_invite_json(row, code), status=status.HTTP_201_CREATED)

    def patch(self, request, pk=None):
        role = current_role(request.user)
        if role != HEAD:
            raise PermissionDenied("Only the Head of Manufacturing Compliance may revoke an invitation.")
        invitation = get_object_or_404(ProfessionalInvitation, pk=pk)
        if invitation.status != "Issued":
            raise ValidationError("Only an issued invitation can be revoked.")
        invitation.status = "Revoked"
        invitation.save(update_fields=["status", "updated_at"])
        audit_action(request.user, "Professional invitation revoked", invitation.reference, "Issued", "Revoked")
        return Response(_invite_json(invitation))

    def accept(self, request):
        code = str(request.data.get("code", request.data.get("token", ""))).strip()
        email = str(request.data.get("email", request.user.email)).strip().lower()
        if email != request.user.email.lower():
            raise PermissionDenied("Sign in with the invited email address.")
        digest = __import__("hashlib").sha256(code.encode()).hexdigest()
        invitation = ProfessionalInvitation.objects.filter(code_hash=digest).first()
        if not invitation or not invitation.available or invitation.email.lower() != email:
            raise ValidationError("Invitation unavailable, expired, revoked or already used.")
        if ProfessionalApplication.objects.filter(user=request.user, status__in=["Draft", "Pending assessment", "Awaiting independent approval", "Additional evidence required", "Entitlement required"]).exists():
            raise ValidationError("You already have a manufacturing application in progress.")
        with transaction.atomic():
            application = ProfessionalApplication.objects.create(
                user=request.user, role=invitation.role, classification=invitation.classification,
                institution=invitation.institution, jurisdiction=invitation.jurisdiction,
                process_scope=invitation.competency_scope, invitation=invitation,
            )
            invitation.status = "Accepted"
            invitation.accepted_by = request.user
            invitation.save(update_fields=["status", "accepted_by", "updated_at"])
            audit_action(request.user, "Professional invitation accepted", invitation.reference, "Issued", "Accepted", details={"application": application.reference})
        return Response({"application": {"id": str(application.id), "reference": application.reference, "status": application.status, "role": application.role}})


class AccessRequestView(APIView):
    permission_classes = [AllowAny]

    def get_permissions(self):
        return [IsAuthenticated()] if self.request.method == "GET" else [AllowAny()]

    def get(self, request):
        require_role(request.user, {HEAD, COMPETENCY, APPROVER})
        return Response(ProfessionalAccessRequestSerializer(ProfessionalAccessRequest.objects.all(), many=True).data)

    def post(self, request, pk=None):
        if request.method == "POST" and pk is not None:
            require_role(request.user, {HEAD})
            row = get_object_or_404(ProfessionalAccessRequest, pk=pk)
            outcome = request.data.get("outcome")
            reason = str(request.data.get("reason", "")).strip()
            if outcome not in {"Approved for onboarding", "Additional information required", "Deferred", "Declined"} or not reason:
                raise ValidationError("Choose a preliminary outcome and give its reason.")
            row.status, row.decision_reason, row.reviewed_by = outcome, reason, request.user
            if outcome == "Approved for onboarding":
                if User.objects.filter(email__iexact=row.email).exists():
                    raise ValidationError("The requester's email now has an identity. Ask for an entitlement request.")
                if ProfessionalInvitation.objects.filter(email__iexact=row.email, status="Issued", expires_at__gt=timezone.now()).exists():
                    raise ValidationError("An active invitation already exists for this email. Revoke it before approving this request.")
                expire_old_invitations(row.email)
                code = secrets.token_urlsafe(32)
                row.invitation = ProfessionalInvitation.objects.create(
                    code_hash=__import__("hashlib").sha256(code.encode()).hexdigest(), email=row.email,
                    name=row.name, role=row.role, institution=row.institution, classification=row.classification,
                    jurisdiction=row.jurisdiction, competency_scope=row.discipline, proposed_authority="Recommendation only",
                    issuer=request.user,
                )
            row.save()
            audit_action(request.user, "Professional access request reviewed", row.reference, "Pending preliminary review", outcome, reason)
            return Response({"request": ProfessionalAccessRequestSerializer(row).data, "invitation_code": code if outcome == "Approved for onboarding" else None})
        serializer = ProfessionalAccessRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        row = serializer.save()
        audit_action(None, "Professional access request submitted", row.reference, "", row.status)
        return Response(ProfessionalAccessRequestSerializer(row).data, status=status.HTTP_201_CREATED)


class ExternalInstitutionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk=None):
        role = current_role(request.user)
        own = ExternalAssessmentInstitution.objects.filter(administrator=request.user)
        if role != HEAD and not own.exists():
            raise PermissionDenied("External institution access is not active.")
        rows = ExternalAssessmentInstitution.objects.all() if role == HEAD else own
        if pk:
            row = get_object_or_404(rows, pk=pk)
            return Response(ExternalInstitutionSerializer(row).data)
        return Response(ExternalInstitutionSerializer(rows, many=True).data)

    def post(self, request, pk=None):
        serializer = ExternalInstitutionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        row = serializer.save(submitted_by=request.user)
        audit_action(request.user, "External assessment institution submitted", row.reference, "", row.status)
        return Response(ExternalInstitutionSerializer(row).data, status=status.HTTP_201_CREATED)

    def patch(self, request, pk=None):
        row = get_object_or_404(ExternalAssessmentInstitution, pk=pk)
        role = current_role(request.user)
        invite_code = ""
        action = request.data.get("action")
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            raise ValidationError({"reason": "Give the decision rationale."})
        if action == "recommend":
            require_writer(request.user, {HEAD})
            if row.status != "Pending assessment":
                raise PermissionDenied("Only the Head can recommend a pending institution.")
            if not request.data.get("identity_verified") or not request.data.get("scope_verified") or not request.data.get("independence_verified"):
                raise ValidationError("Identity, accreditation scope and independence must be confirmed.")
            row.status, row.recommended_by, row.decision_reason = "Awaiting independent approval", request.user, reason
        elif action == "decide":
            require_writer(request.user, {APPROVER})
            if row.status != "Awaiting independent approval" or row.recommended_by_id == request.user.id:
                raise PermissionDenied("A different senior approver must decide the recommended institution.")
            from accounts import mfa
            mfa.verify(mfa.confirmed_device(request.user), request.data.get("mfa_code"))
            outcome = request.data.get("outcome")
            if outcome not in {"Approved", "Declined"}:
                raise ValidationError({"outcome": "Choose Approved or Declined."})
            row.status, row.decided_by, row.decision_reason = outcome, request.user, reason
            if outcome == "Approved":
                row.eligibility_reference = row.eligibility_reference or f"MIE-{row.reference.removeprefix('EXT-')}"
                invited_admin = User.objects.filter(email__iexact=row.email).first()
                if invited_admin:
                    row.administrator = invited_admin
                else:
                    invite_code = secrets.token_urlsafe(32)
                    row.administrator_invite_hash = __import__("hashlib").sha256(invite_code.encode()).hexdigest()
                    row.administrator_invite_expires_at = timezone.now() + timedelta(days=14)
        else:
            raise ValidationError({"action": "Choose recommend or decide."})
        row.save()
        audit_action(request.user, f"External institution {action}", row.reference, "Pending assessment" if action == "recommend" else "Awaiting independent approval", row.status, reason)
        return Response({"institution": ExternalInstitutionSerializer(row).data, "administrator_invitation_code": invite_code or None})

    def accept_administrator(self, request):
        code = str(request.data.get("code", "")).strip()
        digest = __import__("hashlib").sha256(code.encode()).hexdigest()
        row = ExternalAssessmentInstitution.objects.filter(administrator_invite_hash=digest, status="Approved").first()
        if not row or row.email.lower() != request.user.email.lower() or not row.administrator_invite_expires_at or row.administrator_invite_expires_at <= timezone.now():
            raise ValidationError("Institution invitation unavailable, expired or already used.")
        if row.administrator_id and row.administrator_id != request.user.id:
            raise PermissionDenied("This institution already has an administrator.")
        row.administrator = request.user
        row.administrator_invite_hash = ""
        row.administrator_invite_expires_at = None
        row.save(update_fields=["administrator", "administrator_invite_hash", "administrator_invite_expires_at", "updated_at"])
        audit_action(request.user, "External assessment institution administrator accepted", row.reference, "Invitation issued", "Administrator active")
        return Response(ExternalInstitutionSerializer(row).data)


class ExternalInstitutionPeopleView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        institution = get_object_or_404(ExternalAssessmentInstitution, administrator=request.user, status="Approved")
        invitations = ProfessionalInvitation.objects.filter(external_institution=institution)
        applications = ProfessionalApplication.objects.filter(institution=institution.name).select_related("user")
        return Response({
            "institution": ExternalInstitutionSerializer(institution).data,
            "nominations": [_invite_json(row) for row in invitations],
            "personnel": [{"id": str(row.id), "reference": row.reference, "name": row.user.full_name, "email": row.user.email, "role": row.role, "status": row.status} for row in applications],
        })


class ProfessionalRenewalView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        latest = ProfessionalApplication.objects.filter(user=request.user).order_by("-created_at").first()
        pear = ProfessionalEligibilityRecord.objects.filter(user=request.user).select_related("application").order_by("-created_at", "-version").first()
        # Nothing changes the status on the day an approval runs out, so read the date as well.
        ran_out = bool(
            pear and pear.status in {"Approved", "Conditionally approved"}
            and pear.valid_until and pear.valid_until < timezone.localdate()
        )
        if not latest or not pear or not (ran_out or pear.status in {"Expired", "Suspended"}):
            raise ValidationError("Only an expired or suspended professional may request renewal.")
        if ProfessionalApplication.objects.filter(user=request.user, status__in=["Draft", "Pending assessment", "Awaiting independent approval", "Additional evidence required", "Entitlement required"]).exists():
            raise ValidationError("A manufacturing professional application is already in progress.")
        application = ProfessionalApplication.objects.create(
            user=request.user, role=pear.application.role, classification=pear.application.classification,
            institution=pear.application.institution, jurisdiction=pear.application.jurisdiction,
            process_scope=pear.application.process_scope, material_scope=pear.application.material_scope,
            stages=pear.application.stages, current_stage=11, status="Additional evidence required",
        )
        audit_action(request.user, "Professional renewal requested", application.reference, "Expired" if ran_out else pear.status, application.status)
        return Response({"id": str(application.id), "reference": application.reference, "status": application.status, "resume_stage": 12}, status=status.HTTP_201_CREATED)


class ResumeEvidenceView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        application = get_object_or_404(
            ProfessionalApplication.objects.filter(user=request.user, status="Additional evidence required").order_by("-updated_at"),
        )
        if application.status != "Additional evidence required":
            raise ValidationError("The application is not waiting for additional evidence.")
        application.current_stage = 11
        application.save(update_fields=["current_stage", "updated_at"])
        audit_action(request.user, "Professional application reopened for evidence", application.reference, application.status, application.status)
        return Response({"reference": application.reference, "resume_stage": 12, "status": application.status})


class ProfessionalReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def get_queryset(self, request):
        role = current_role(request.user)
        if role not in {HEAD, COMPETENCY, APPROVER}:
            raise PermissionDenied("Professional access management authority required.")
        return ProfessionalApplication.objects.select_related("user", "reviewer", "supervisor")

    def get(self, request, pk=None):
        qs = self.get_queryset(request)
        if pk:
            row = get_object_or_404(qs, pk=pk)
            return Response(self.serialize(row))
        return Response([self.serialize(row) for row in qs])

    @staticmethod
    def serialize(row):
        return {"id": str(row.id), "reference": row.reference, "user_id": str(row.user_id), "name": row.user.full_name, "email": row.user.email, "role": row.role, "classification": row.classification, "institution": row.institution, "jurisdiction": row.jurisdiction, "status": row.status, "stages": row.stages, "version": row.version, "recommendation": row.recommendation, "reviewer_id": str(row.reviewer_id) if row.reviewer_id else None, "review_gates": row.review_gates, "rationale": row.rationale}

    def post(self, request, pk=None):
        application = get_object_or_404(ProfessionalApplication, pk=pk)
        action = request.data.get("action")
        if action == "bootstrap_approve":
            if not (request.user.is_staff or request.user.is_superuser):
                raise PermissionDenied("Only Beldium staff can confirm a bootstrap appointment.")
            if application.reviewer_id == request.user.id or application.user_id == request.user.id:
                raise PermissionDenied("A different staff member must approve the bootstrap request.")
            if (application.role not in {HEAD, APPROVER} or application.status != "Awaiting independent approval"
                    or application.recommendation != "Staff bootstrap approval"):
                raise ValidationError("This is not an open manufacturing desk bootstrap request.")
            from accounts import mfa
            device = mfa.confirmed_device(request.user)
            if device is None:
                raise PermissionDenied("Set up two-step sign-in before approving a desk principal.")
            mfa.verify(device, request.data.get("mfa_code"))
            with transaction.atomic():
                application = ProfessionalApplication.objects.select_for_update().get(pk=application.pk)
                if application.status != "Awaiting independent approval":
                    raise ValidationError("This bootstrap request has already been decided.")
                active_principal_roles = {HEAD, APPROVER}
                if any(record.role in active_principal_roles for record in active_principal_records(user=application.user)):
                    raise ValidationError("This person already holds an active manufacturing desk principal role.")
                if active_principal_records(role=application.role):
                    raise ValidationError("An active principal for this role already exists.")
                now = timezone.now()
                application.status = "Approved"
                application.rationale = str(request.data.get("reason", "")).strip() or "Initial principal independently approved by Beldium staff."
                application.decided_at = now
                application.version += 1
                application.save(update_fields=["status", "rationale", "decided_at", "version", "updated_at"])
                authority = ["Manufacturing compliance desk administration"] if application.role == HEAD else ["Independent eligibility approval"]
                record = ProfessionalEligibilityRecord.objects.create(
                    application=application, user=application.user, role=application.role, authority=authority,
                    jurisdiction=application.jurisdiction, status="Approved", valid_until=date.today() + timedelta(days=365),
                    approver=request.user, version=application.version, rationale=application.rationale,
                )
                audit_action(request.user, "Manufacturing desk principal bootstrapped", record.reference,
                             "Awaiting independent approval", "Approved", application.rationale,
                             {"role": application.role, "user": str(application.user_id), "requester": str(application.reviewer_id),
                              "valid_until": record.valid_until.isoformat()})
            return Response({"id": str(record.id), "reference": record.reference, "user_id": str(record.user_id),
                             "role": record.role, "status": record.status, "valid_until": record.valid_until})
        if action == "recommend":
            role = require_writer(request.user, {HEAD, COMPETENCY})
            if application.user_id == request.user.id or application.status != "Pending assessment":
                raise PermissionDenied("You cannot review your own application; only pending applications can be reviewed.")
            serializer = ProfessionalDecisionSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            outcome, gates, reason = data["outcome"], set(data["gates"]), data["reason"].strip()
            if outcome.startswith("Recommend"):
                if any(str(i) not in application.stages for i in range(15)) or not REVIEW_GATES.issubset(gates):
                    raise ValidationError("All 15 stages and eight independent review gates are required for a recommendation.")
                if application.stages.get("12", {}).get("conflict") == "Potential conflict declared":
                    raise ValidationError("A declared conflict requires independent reassignment or resolution.")
            application.recommendation, application.reviewer = outcome, request.user
            application.review_gates, application.rationale = sorted(gates), reason
            application.status = "Awaiting independent approval" if outcome.startswith("Recommend") else ("Additional evidence required" if outcome == "Additional evidence required" else "Declined")
            fields = ["recommendation", "reviewer", "review_gates", "rationale", "status", "updated_at"]
            if application.status == "Additional evidence required":
                application.current_stage = 11
                fields.append("current_stage")
            application.save(update_fields=fields)
            audit_action(request.user, "Professional recommendation recorded", application.reference, "Pending assessment", application.status, reason, {"recommendation": outcome})
            return Response(self.serialize(application))
        if action == "approve":
            require_writer(request.user, {APPROVER})
            from accounts import mfa
            mfa.verify(mfa.confirmed_device(request.user), request.data.get("mfa_code"))
            serializer = ProfessionalApprovalSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            outcome, valid_until, reason = data["outcome"], data.get("valid_until"), data["reason"].strip()
            if application.user_id == request.user.id or application.reviewer_id == request.user.id or application.status != "Awaiting independent approval":
                raise PermissionDenied("Independent delegated approval required; self-approval and reviewer approval are prohibited.")
            if application.recommendation == "Recommend conditional approval" and outcome == "Approved":
                raise ValidationError("After a conditional recommendation, full approval is not available.")
            supervisor = ProfessionalEligibilityRecord.objects.filter(user_id=data.get("supervisor_id"), status__in=["Approved", "Conditionally approved"]).order_by("-version").first() if data.get("supervisor_id") else None
            if outcome == "Conditionally approved" and (not supervisor or supervisor.user_id == application.user_id or (supervisor.valid_until and supervisor.valid_until < date.today())):
                raise ValidationError("An active approved supervisor other than the applicant is required.")
            if outcome in {"Approved", "Conditionally approved"} and (not valid_until or valid_until <= date.today()):
                raise ValidationError("Eligibility validity must be in the future.")
            authority = data["authority"]
            if any("eligibility approval" in a.lower() for a in authority) and application.role != APPROVER:
                raise ValidationError("Final approval authority can only be granted to the Senior Manufacturing Compliance Approver role.")
            application.status, application.rationale = outcome, reason
            application.decided_at = timezone.now()
            application.version += 1
            application.save(update_fields=["status", "rationale", "decided_at", "version", "updated_at"])
            if outcome in {"Approved", "Conditionally approved"}:
                ProfessionalEligibilityRecord.objects.create(
                    application=application, user=application.user, role=application.role, authority=authority,
                    jurisdiction=data["jurisdiction"], status=outcome, valid_until=valid_until,
                    approver=request.user, supervisor=supervisor.user if supervisor else None,
                    version=application.version, rationale=reason,
                )
            audit_action(request.user, "Professional eligibility decided", application.reference, "Awaiting independent approval", outcome, reason, {"version": application.version})
            return Response(self.serialize(application))
        if action == "protect":
            require_writer(request.user, {HEAD})
            outcome = request.data.get("outcome")
            reason = str(request.data.get("reason", "")).strip()
            if outcome not in {"Expired", "Suspended", "Revoked", "Additional evidence required"} or not reason:
                raise ValidationError("Choose a protective action and give its reason.")
            if application.user_id == request.user.id or application.status not in {"Approved", "Conditionally approved", "Suspended", "Expired"}:
                raise PermissionDenied("Protective action is only available for an approved professional other than yourself.")
            previous = application.status
            application.status, application.rationale = outcome, reason
            fields = ["status", "rationale", "updated_at"]
            if outcome == "Additional evidence required":
                application.current_stage = 11
                fields.append("current_stage")
            application.save(update_fields=fields)
            latest = application.eligibility_records.order_by("-version").first()
            if latest:
                ProfessionalEligibilityRecord.objects.create(
                    application=application, user=application.user, role=latest.role, authority=latest.authority,
                    jurisdiction=latest.jurisdiction, status=outcome, valid_until=latest.valid_until,
                    approver=request.user, supervisor=latest.supervisor, version=latest.version + 1,
                    rationale=reason,
                )
            for assignment in AssessmentAssignment.objects.filter(professional__application=application, status="Accepted"):
                assignment.status = "Reassignment required"
                assignment.save(update_fields=["status", "updated_at"])
                audit_action(request.user, "Assessment assignment requires reassignment", assignment.reference, "Accepted", assignment.status, reason)
            audit_action(request.user, "Professional protective action", application.reference, previous, outcome, reason)
            return Response(self.serialize(application))
        raise ValidationError({"action": "Choose recommend, approve or protect."})


class AssignmentView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        role = current_role(request.user)
        if role not in {HEAD, "Internal Auditor"}:
            rows = AssessmentAssignment.objects.filter(professional__user=request.user)
        else:
            rows = AssessmentAssignment.objects.all()
        return Response([{"id": str(row.id), "reference": row.reference, "professional": row.professional.reference, "application": row.application.reference, "facility": row.facility_reference, "jurisdiction": row.jurisdiction, "process": row.process_scope, "material": row.material_scope, "status": row.status} for row in rows])

    def post(self, request):
        require_writer(request.user, {HEAD})
        app = get_object_or_404(ProfessionalApplication, pk=request.data.get("professional_application"))
        pear = app.eligibility_records.filter(status__in=["Approved", "Conditionally approved"]).order_by("-version").first()
        if not pear or pear.valid_until and pear.valid_until < date.today():
            raise ValidationError("Professional must have active eligibility before assignment.")
        application = get_object_or_404(ManufacturingApplication, pk=request.data.get("application"))
        facility = str(request.data.get("facility_reference", "")).strip()
        jurisdiction = str(request.data.get("jurisdiction", "")).strip()
        process = str(request.data.get("process_scope", "")).strip()
        material = str(request.data.get("material_scope", "")).strip()
        conflict = request.data.get("conflict_checked") is True
        if not all((facility, jurisdiction, process, material)) or not conflict:
            raise ValidationError("Facility, matching scope and independent conflict clearance are required.")
        if (jurisdiction != app.jurisdiction or process != app.process_scope or material != app.material_scope):
            raise ValidationError("Assignment jurisdiction, process and material must exactly match approved scope.")
        facility_row = RegisterRecord.objects.filter(application=application, kind="facilities", reference=facility).first()
        if not facility_row:
            raise ValidationError("The assigned facility must be a register record for this application.")
        if app.stages.get("12", {}).get("conflict") == "Potential conflict declared":
            raise ValidationError("A declared conflict must be resolved before assignment.")
        if app.status == "Conditionally approved" and (not pear.supervisor_id or not ProfessionalEligibilityRecord.objects.filter(user=pear.supervisor, status__in=["Approved", "Conditionally approved"]).exists()):
            raise ValidationError("An active supervisor is required for conditional approval.")
        if AssessmentAssignment.objects.filter(professional=pear, facility_reference=facility, status="Accepted").exists():
            raise ValidationError("Assignment already exists for this professional and facility.")
        assignment = AssessmentAssignment.objects.create(
            professional=pear, application=application, facility_reference=facility, jurisdiction=jurisdiction,
            process_scope=process, material_scope=material, conflict_checked=True, assigned_by=request.user,
        )
        RegisterRecord.objects.get_or_create(
            reference=f"MAS-{facility}",
            defaults={"kind": "assessments", "application": application, "name": "Facility-specific assessment", "scope": facility, "status": "Under review", "area": "Facility verification", "owning_role": app.role, "data": {"facility_reference": facility}},
        )
        RegisterRecord.objects.get_or_create(
            reference=f"EVD-{facility}",
            defaults={"kind": "evidence", "application": application, "name": "Facility-specific evidence", "scope": facility, "status": "Under review", "data": {"facility_reference": facility}},
        )
        application.status = "Assessment assigned"
        application.save(update_fields=["status", "updated_at"])
        audit_action(request.user, "Assessment assigned", assignment.reference, "Unassigned", "Accepted", details={"application": application.reference, "facility": facility})
        return Response({"id": str(assignment.id), "reference": assignment.reference, "status": assignment.status}, status=status.HTTP_201_CREATED)
