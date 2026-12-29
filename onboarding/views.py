import secrets

from django.conf import settings
from django.db.models import OuterRef, Subquery
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from common.exceptions import ConflictError
from common.files import serve_stored_file
from accounts.portal import sector_site_for_origin
from onboarding import services
from onboarding.models import (
    OnboardingDashboard,
    ParticipantApplication,
    ParticipantDocument,
    RegulatorAccessRequest,
)
from onboarding.participants import ADMIN_SECTIONS, SECTIONS
from onboarding.operator_flow import (
    SECOND_EXPORT_DECLARATION,
    missing_fields,
    assign_facility_ids,
    assign_equipment_ids,
    readiness_catalogue,
    validate_operator_step,
)
from onboarding.serializers import (
    OnboardingOptionSerializer,
    ParticipantApplicationSerializer,
    ParticipantDocumentUploadSerializer,
    ParticipantRegisterSerializer,
    RegulatorAccessRequestSerializer,
    RegulatorApproveSerializer,
    RegulatorRejectSerializer,
    clean_section,
)
from organisations import rights
from organisations.audit import record_event
from organisations.models import ADMIN_ROLES, SECTOR_SLUGS, OrganisationMembership


class OnboardingOptionsView(APIView):
    """What someone can choose on a sector's onboarding screen (BE-O1).

    Open before sign in: the screen is shown before an account exists.
    """

    permission_classes = [AllowAny]

    @extend_schema(
        parameters=[
            OpenApiParameter("sector", OpenApiTypes.STR, required=True, enum=SECTOR_SLUGS),
            OpenApiParameter("dashboard", OpenApiTypes.STR, required=False, enum=["applicant", "partner"]),
        ],
        responses=OpenApiTypes.OBJECT,
    )
    def get(self, request):
        sector = request.query_params.get("sector", "")
        if sector not in SECTOR_SLUGS:
            raise ValidationError({"sector": [f"Choose one of: {', '.join(SECTOR_SLUGS)}."]})
        origin = request.META.get("HTTP_ORIGIN", "").rstrip("/")
        sector_site = sector_site_for_origin(origin)
        dashboards = OnboardingDashboard.objects.filter(sector=sector).prefetch_related("options")
        if sector_site:
            dashboards = dashboards.filter(key="applicant" if sector_site == sector else "__none__")
        elif origin in {settings.FRONTEND_URL.rstrip("/"), "https://compliance.beldium.com"}:
            dashboards = dashboards.filter(key="partner", enabled=True)
        else:
            dashboards = dashboards.filter(enabled=True)
        only = request.query_params.get("dashboard")
        if only:
            dashboards = dashboards.filter(key=only)
        payload = []
        for dashboard in dashboards:
            allowed_site_options = {"register", "join", "professional"} if sector_site == "insurance" else {"register", "join"}
            options = [option for option in dashboard.options.all() if option.enabled and (not sector_site or option.key in allowed_site_options)]
            if sector_site == "export":
                for option in options:
                    option.label = "Register an exporting organisation" if option.key == "register" else "Join your organisation's export team"
            elif sector_site == "processing":
                for option in options:
                    option.label = "Register a processing company" if option.key == "register" else "Join your company's processing team"
            elif sector_site == "warehousing":
                for option in options:
                    option.label = "Register a warehouse operator" if option.key == "register" else "Join your company's warehouse team"
            payload.append({
                "key": dashboard.key,
                "label": dashboard.label,
                "description": dashboard.description,
                "options": OnboardingOptionSerializer(options, many=True).data,
            })
        return Response({"sector": sector, "dashboards": payload})


class OnboardingMeView(APIView):
    """The same body every sector's me/ carries, for a caller who has not
    picked a sector dashboard yet (BE-O6)."""

    permission_classes = [IsAuthenticated]

    @extend_schema(parameters=[OpenApiParameter("sector", OpenApiTypes.STR, required=True, enum=SECTOR_SLUGS)], responses=OpenApiTypes.OBJECT)
    def get(self, request):
        sector = request.query_params.get("sector", "")
        if sector not in SECTOR_SLUGS:
            raise ValidationError({"sector": [f"Choose one of: {', '.join(SECTOR_SLUGS)}."]})
        payload = rights.build_me(request.user, sector)
        if sector == "manufacturing":
            from manufacturing.permissions import professional_record
            manufacturing_professional = professional_record(request.user, require_mfa=False)
            if manufacturing_professional:
                payload.update({
                    "dashboard": "partner",
                    "membership_status": "active",
                    "membership_role": manufacturing_professional.role,
                    "manufacturing_professional": {
                        "reference": manufacturing_professional.reference,
                        "status": manufacturing_professional.status,
                        "authority": manufacturing_professional.authority,
                    },
                })
        # Operator dashboards are sector-specific only after the organisation
        # has been verified. During review, keep the shared applicant view.
        if (
            payload["dashboard"] == "applicant"
            and payload["membership_status"] == "active"
            and (sector in {"insurance", "finance"} or payload.get("organisation", {}).get("verification_status") == "verified")
        ):
            payload["dashboard"] = {"export": "exporter", "processing": "processor", "warehousing": "operator", "insurance": "operator", "finance": "operator", "manufacturing": "operator"}.get(sector, "applicant")
        return Response(payload)


class ParticipantApplicationViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Register one of a sector's own companies and fill in its draft (BE-O3).

    Members of the company see and edit its application; staff of Beldium
    see every application. Anyone else gets 404, so ids cannot be probed.
    """

    serializer_class = ParticipantApplicationSerializer
    permission_classes = [IsAuthenticated]
    queryset = ParticipantApplication.objects.none()

    @extend_schema(parameters=[OpenApiParameter("sector", OpenApiTypes.STR, required=True, enum=["export", "processing", "warehousing"])], responses=OpenApiTypes.OBJECT)
    @action(detail=False, methods=["get"], url_path="readiness-categories", permission_classes=[AllowAny])
    def readiness_categories(self, request):
        sector = request.query_params.get("sector", "")
        if sector not in {"export", "processing", "warehousing"}:
            raise ValidationError({"sector": "Choose export, processing or warehousing."})
        return Response({"sector": sector, "provisional": True, "categories": readiness_catalogue(sector)})

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset
        qs = ParticipantApplication.objects.select_related("organisation").prefetch_related("documents")
        from export.models import ExportApplication
        from processing.models import ProcessingApplication
        from warehousing.models import WarehousingApplication

        export_desk = ExportApplication.objects.filter(exporter__organisation_id=OuterRef("organisation_id")).order_by("-created_at")
        processing_desk = ProcessingApplication.objects.filter(organisation_id=OuterRef("organisation_id")).order_by("-created_at")
        warehouse_desk = WarehousingApplication.objects.filter(warehouse__organisation_id=OuterRef("organisation_id")).order_by("-created_at")
        qs = qs.annotate(
            _export_desk_status=Subquery(export_desk.values("status")[:1]),
            _export_desk_id=Subquery(export_desk.values("pk")[:1]),
            _processing_desk_status=Subquery(processing_desk.values("stage")[:1]),
            _processing_desk_decision=Subquery(processing_desk.values("decision")[:1]),
            _processing_desk_id=Subquery(processing_desk.values("pk")[:1]),
            _warehousing_desk_status=Subquery(warehouse_desk.values("status")[:1]),
            _warehousing_desk_id=Subquery(warehouse_desk.values("pk")[:1]),
        )
        user = self.request.user
        if user.is_staff or user.is_superuser:
            return qs
        return qs.filter(organisation__memberships__user=user, organisation__memberships__is_active=True).distinct()

    def _membership(self, application):
        return OrganisationMembership.objects.filter(
            organisation=application.organisation, user=self.request.user, is_active=True,
        ).first()

    def _locked(self, pk, *, flow_version=1):
        """The application, locked for this transaction, checked against the
        caller's own memberships rather than any id they sent."""
        visible = get_object_or_404(self.get_queryset(), pk=pk)
        application = (
            ParticipantApplication.objects.select_for_update(of=("self",))
            .select_related("organisation").get(pk=visible.pk)
        )
        membership = self._membership(application)
        if membership is None:
            # Beldium staff read every application but do not fill one in.
            raise PermissionDenied("Only members of this company may change its application.")
        if application.status != ParticipantApplication.Status.DRAFT:
            raise ConflictError("This application has been submitted and can no longer be changed.", code="application_submitted")
        if flow_version is not None and application.flow_version != flow_version:
            raise ConflictError("Use the application steps for this company.", code="wrong_application_flow")
        return application, membership

    @extend_schema(request=ParticipantRegisterSerializer, responses={201: ParticipantApplicationSerializer})
    def create(self, request):
        serializer = ParticipantRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        application = services.register_participant(request, **serializer.validated_data)
        return Response(self.get_serializer(application).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
    @action(detail=True, methods=["get", "patch"], url_path=r"steps/(?P<step>[1-8])")
    @transaction.atomic
    def step(self, request, pk=None, step=None):
        """Persist one step of the new operator application across sessions."""
        application = self.get_object()
        if application.flow_version != 2:
            raise ConflictError("This is a legacy application.", code="wrong_application_flow")
        number = int(step)
        if request.method == "GET":
            data = application.steps.get(step, {})
            if not data and number == 1:
                organisation = application.organisation
                data = {"registeredName": organisation.name, "cacNumber": organisation.registration_number,
                        "tin": organisation.tax_identifier, "businessEmail": organisation.email,
                        "businessPhone": organisation.phone_number, "address": organisation.address,
                        "state": organisation.state}
            elif not data and number == 2:
                data = {"fullName": request.user.full_name, "workEmail": request.user.email,
                        "phone": request.user.phone_number}
            payload = {"step": number, "data": data, "last_step": application.last_step}
            if application.sector == "export" and number == 8:
                payload["second_declaration_text"] = SECOND_EXPORT_DECLARATION
            return Response(payload)
        application, membership = self._locked(pk, flow_version=2)
        if number in {1, 2, 8} and membership.role not in ADMIN_ROLES:
            raise PermissionDenied("Only your company admin can save this step.")
        data = request.data
        if not isinstance(data, dict):
            raise ValidationError({"data": "Send a JSON object for this step."})
        if len(str(data)) > 100_000:
            raise ValidationError({"data": "This step is too large."})
        if number == 4 and "facilities" in data:
            data = assign_facility_ids(application, data)
        if number == 5 and application.sector in {"processing", "warehousing"}:
            data = assign_equipment_ids(application, data)
        validate_operator_step(application, number, data)
        if number == 1:
            profile_fields = {
                "registeredName": "legalName", "cacNumber": "rcNumber", "tin": "tin",
                "businessEmail": "email", "businessPhone": "phone", "address": "address", "state": "state",
            }
            company_profile = {target: data[source] for source, target in profile_fields.items() if source in data}
            services.sync_company_profile(application.organisation, company_profile, request.user)
        steps = dict(application.steps)
        steps[step] = data
        application.steps = steps
        application.last_step = max(application.last_step, number)
        application.save(update_fields=["steps", "last_step", "updated_at"])
        if number == 5 and application.sector in {"processing", "warehousing"}:
            equipment_field = "equipment" if application.sector == "processing" else "handlingEquipment"
            services.sync_operator_equipment(application, data.get(equipment_field, []))
        record_event(request, "participant.step_saved", organisation=application.organisation, step=number)
        return Response({"step": number, "data": data, "last_step": application.last_step})

    @extend_schema(request=None, responses=ParticipantApplicationSerializer)
    @action(detail=True, methods=["post"], url_path="submit-operator")
    @transaction.atomic
    def submit_operator(self, request, pk=None):
        application, membership = self._locked(pk, flow_version=2)
        if membership.role not in ADMIN_ROLES:
            raise PermissionDenied("Only your company admin can submit this application.")
        missing = missing_fields(application)
        if missing:
            raise ValidationError({"missing": missing, "detail": "The application is not complete yet."})
        now = timezone.now()
        prefix = {"export": "BEC-EXP", "processing": "BPC-APP", "warehousing": "BWC-APP"}[application.sector]
        application.status = ParticipantApplication.Status.SUBMITTED
        application.submitted_at = now
        application.submitted_by = request.user
        step_eight = application.steps.get("8", {})
        application.declarations = {
            "operator_flow_version": 1,
            "confirmed_by": str(request.user.pk),
            "confirmed_at": now.isoformat(),
            "answers": {key: value for key, value in step_eight.items() if isinstance(value, bool)},
            "export_second_declaration_text": SECOND_EXPORT_DECLARATION if application.sector == "export" else "",
        }
        for attempt in range(10):
            application.reference = f"{prefix}-{now.year}-{secrets.token_hex(5).upper()}"
            try:
                with transaction.atomic():
                    application.save(update_fields=["reference", "status", "submitted_at", "submitted_by", "declarations", "updated_at"])
                break
            except IntegrityError:
                if attempt == 9:
                    raise
        organisation = application.organisation
        organisation.verification_status = "under_review"
        organisation.submitted_at = now
        organisation.save(update_fields=["verification_status", "submitted_at", "updated_at"])
        review = services.create_operator_desk_record(application)
        record_event(request, "operator_application.submitted", organisation=organisation,
                     sector=application.sector, reference=application.reference, desk_application_id=str(review.pk))
        return Response(self.get_serializer(application).data)

    @extend_schema(
        parameters=[OpenApiParameter("section", OpenApiTypes.STR, OpenApiParameter.PATH, enum=SECTIONS)],
        request=OpenApiTypes.OBJECT,
        responses=ParticipantApplicationSerializer,
    )
    @action(detail=True, methods=["put", "patch"], url_path=r"sections/(?P<section>[a-z]+)")
    @transaction.atomic
    def save_section(self, request, pk=None, section=None):
        """Replace one section with the body sent. Company, representative
        and declarations are the admin's; operations and sites any member's."""
        if section not in SECTIONS:
            raise NotFound("No such section.")
        application, membership = self._locked(pk)
        if section in ADMIN_SECTIONS and membership.role not in ADMIN_ROLES:
            raise PermissionDenied("Only your company admin can do this.")
        data = request.data
        if section != "sites" and hasattr(data, "dict"):
            data = data.dict()
        value = clean_section(section, data)
        setattr(application, section, value)
        fields = [section, "updated_at"]
        if section == "operations" and application.sector == "marketplace":
            answer = str(value.get("participantType") or "").strip().lower()
            if answer in {"buyer", "offtaker", "oem"} and answer != application.participant_subtype:
                application.participant_subtype = answer
                application.organisation.participant_subtype = answer
                application.organisation.save(update_fields=["participant_subtype", "updated_at"])
                fields.append("participant_subtype")
        if section == "company":
            services.sync_company_profile(application.organisation, value, request.user)
        application.save(update_fields=fields)
        record_event(request, "participant.section_saved", organisation=application.organisation, section=section)
        return Response(self.get_serializer(application).data)

    @extend_schema(request={"multipart/form-data": ParticipantDocumentUploadSerializer}, responses=ParticipantApplicationSerializer)
    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser, FormParser])
    @transaction.atomic
    def documents(self, request, pk=None):
        """Upload one document under the title the sector asks for. Any
        member may upload; a second upload under a title replaces the first."""
        application, _membership = self._locked(pk, flow_version=None)
        serializer = ParticipantDocumentUploadSerializer(data=request.data, context={"application": application})
        serializer.is_valid(raise_exception=True)
        upload = serializer.validated_data["file"]
        title = serializer.validated_data["title"]
        facility_id = serializer.validated_data.get("facility_id", "")
        current = ParticipantDocument.objects.select_for_update().filter(
            application=application, title=title, facility_id=facility_id, is_current=True,
        ).first()
        if application.flow_version == 2:
            if current:
                current.is_current = False
                current.save(update_fields=["is_current", "updated_at"])
            document = ParticipantDocument.objects.create(
                application=application, title=title, file=upload,
                facility_id=facility_id,
                original_name=upload.name[:255], uploaded_by=request.user,
                version=current.version + 1 if current else 1, previous_version=current,
            )
        elif current:
            current.file = upload
            current.original_name = upload.name[:255]
            current.uploaded_by = request.user
            current.save(update_fields=["file", "original_name", "uploaded_by", "updated_at"])
            document = current
        else:
            document = ParticipantDocument.objects.create(
                application=application, title=title, file=upload,
                original_name=upload.name[:255], uploaded_by=request.user,
            )
        record_event(request, "participant.document_uploaded", organisation=application.organisation, title=document.title)
        application = self.get_queryset().get(pk=application.pk)
        return Response(self.get_serializer(application).data, status=status.HTTP_201_CREATED)

    @extend_schema(parameters=[OpenApiParameter("document_id", OpenApiTypes.UUID, OpenApiParameter.PATH)], responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    @action(detail=True, methods=["get"], url_path=r"documents/(?P<document_id>[0-9a-f-]+)/download")
    def download_document(self, request, pk=None, document_id=None):
        application = self.get_object()
        document = get_object_or_404(application.documents, pk=document_id)
        return serve_stored_file(document.file, document.original_name or document.title)

    @extend_schema(request=None, responses=ParticipantApplicationSerializer)
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def submit(self, request, pk=None):
        """Only an admin may submit, and only a complete application."""
        application, membership = self._locked(pk)
        if membership.role not in ADMIN_ROLES:
            raise PermissionDenied("Only your company admin can do this.")
        missing = self.get_serializer(application).data["missing"]
        if missing:
            raise ValidationError({"missing": missing, "detail": "The application is not complete yet."})
        now = timezone.now()
        application.status = ParticipantApplication.Status.SUBMITTED
        application.submitted_at = now
        application.submitted_by = request.user
        application.save(update_fields=["status", "submitted_at", "submitted_by", "updated_at"])
        organisation = application.organisation
        if organisation.verification_status in {"draft", "rejected"}:
            organisation.verification_status = "under_review"
            organisation.submitted_at = now
            organisation.rejection_reason = ""
            organisation.save(update_fields=["verification_status", "submitted_at", "rejection_reason", "updated_at"])
        record_event(request, "organisation.submitted", organisation=organisation, sector=application.sector)
        return Response(self.get_serializer(application).data)


class RegulatorAccessRequestViewSet(mixins.CreateModelMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Regulator access requests (BE-O5, D9).

    Anyone signed in may ask and read their own requests. Only Beldium
    operators (Django staff) list everyone's, approve or reject.
    """

    serializer_class = RegulatorAccessRequestSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    queryset = RegulatorAccessRequest.objects.none()
    filterset_fields = ["status"]

    def get_permissions(self):
        if self.action in {"list", "approve", "reject"}:
            return [IsAdminUser()]
        return super().get_permissions()

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset
        qs = RegulatorAccessRequest.objects.select_related("requester")
        user = self.request.user
        if user.is_staff and self.action not in {"mine"}:
            return qs
        return qs.filter(requester=user)

    def perform_create(self, serializer):
        user = self.request.user
        if RegulatorAccessRequest.objects.filter(requester=user, status=RegulatorAccessRequest.Status.PENDING).exists():
            raise ConflictError("You already have a request waiting for Beldium.", code="regulator_request_pending")
        instance = serializer.save(requester=user)
        record_event(self.request, "regulator.access_requested", request_id=str(instance.id), sectors=instance.requested_sectors)

    @extend_schema(responses=RegulatorAccessRequestSerializer(many=True))
    @action(detail=False, methods=["get"])
    def mine(self, request):
        return Response(self.get_serializer(self.get_queryset(), many=True).data)

    @extend_schema(request=RegulatorApproveSerializer, responses=RegulatorAccessRequestSerializer)
    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        access_request = self.get_object()
        serializer = RegulatorApproveSerializer(data=request.data, context={"access_request": access_request})
        serializer.is_valid(raise_exception=True)
        access_request = services.approve_regulator_request(request, access_request, serializer.validated_data["sectors"])
        return Response(self.get_serializer(access_request).data)

    @extend_schema(request=RegulatorRejectSerializer, responses=RegulatorAccessRequestSerializer)
    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        access_request = self.get_object()
        serializer = RegulatorRejectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        access_request = services.reject_regulator_request(request, access_request, serializer.validated_data["reason"])
        return Response(self.get_serializer(access_request).data)

    @extend_schema(responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    @action(detail=True, methods=["get"])
    def letter(self, request, pk=None):
        access_request = self.get_object()
        if not access_request.authority_letter:
            raise NotFound("No letter was attached to this request.")
        name = access_request.authority_letter.name.rsplit("/", 1)[-1]
        return serve_stored_file(access_request.authority_letter, name)
