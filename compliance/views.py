from django.db import transaction
from rest_framework.generics import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import MethodNotAllowed, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser, JSONParser
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema

from pathlib import Path


from accounts.audit import record_account_event
from accounts.models import AccountAuditEvent
from compliance.logistics_documents import LOGISTICS_DOCUMENT_CONDITIONS, LOGISTICS_DOCUMENT_TITLES, LOGISTICS_DOCUMENTS, is_logistics_application
from compliance import direct_uploads
from compliance.models import ApprovalCondition, MessageReadReceipt, ApplicationMessage, ApplicationStatus, ComplianceApplication, ComplianceDocument, PendingDocumentUpload, Personnel, REQUIRED_DOCUMENTS
from compliance.permissions import IsApplicationMember
from compliance.serializers import (
    ApplicationActivitySerializer,
    ApprovalConditionSerializer, ConditionEvidenceSerializer,
    ApplicationDecisionSerializer, ApplicationMessageSerializer, ComplianceApplicationSerializer,
    ComplianceDocumentSerializer, ComplianceDocumentUploadSerializer, DirectUploadStartSerializer, DocumentReviewSerializer, PersonnelSerializer,
    MAX_UPLOAD_SIZE,
    RequestedDocumentSerializer, application_progress,
    DashboardResponseSerializer,
    OrganisationSectionSerializer,
    RepresentativeSectionSerializer, ServicesSectionSerializer,
    ProfessionalCapabilitySectionSerializer, InspectionCapabilitySectionSerializer,
    ConflictDeclarationSectionSerializer, DeclarationSectionSerializer,
)
from compliance.quality_sections import (
    QUALITY_DOCUMENTS, QUALITY_DOCUMENT_TITLES, QUALITY_ORGANISATION_TYPES, QUALITY_SECTIONS,
    is_quality_application, quality_section_serializer,
)
from compliance.workflow import picked_up, require_review, transition
from compliance.signatory import mismatch_message, names_match
from common.exceptions import AppError, ConflictError
from common.files import serve_stored_file
from organisations.models import MembershipRole
from organisations.identity_lock import refuse_verified_change


EDIT_ROLES = {MembershipRole.OWNER, MembershipRole.ADMIN, MembershipRole.COMPLIANCE_MANAGER}


def signatory_error(application, signed):
    """An organisation declaration is signed by the representative named on it."""
    full_name = (application.representative or {}).get("full_name", "")
    if names_match(signed, full_name):
        return ""
    return mismatch_message(full_name, "the representative's full name")


def quality_signature_error(user, signed):
    """A Q&C declaration is signed by the account holder who submits it."""
    if names_match(signed, user.full_name):
        return ""
    if not user.full_name:
        return "Add your first and last name to your account before signing. The signature must match it exactly."
    return mismatch_message(user.full_name, "your full name")


def submission_signature_error(application, user):
    """Re-check a saved signature at submit: the name it must match may have changed since."""
    if is_quality_application(application):
        declaration = application.quality_profile.get("declaration")
        return quality_signature_error(user, declaration["signature"]) if declaration else ""
    if application.declaration:
        return signatory_error(application, application.declaration.get("signatory_name"))
    return ""

class ComplianceApplicationViewSet(viewsets.ModelViewSet):
    queryset = ComplianceApplication.objects.none()
    serializer_class = ComplianceApplicationSerializer
    permission_classes = [IsApplicationMember]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    # Without these the project's DjangoFilterBackend has nothing to act on and
    # ?status= / ?organisation= are accepted but silently ignored.
    filterset_fields = {
        "status": ["exact"],
        "organisation": ["exact"],
        # ?organisation__organisation_type__in=compliance_partner,inspection_body
        # lets the staff vetting desk ask for partner applications server-side
        # instead of filtering one page of every vertical's applications.
        "organisation__organisation_type": ["exact", "in"],
        "sector": ["exact", "in"],
    }
    ordering_fields = ["created_at", "submitted_at"]
    # Newest first, so a just-created application is on page one rather than
    # wherever an unordered queryset happens to put it.
    ordering = ["-created_at"]

    @extend_schema(exclude=True)
    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed("DELETE")

    @transaction.atomic
    def dispatch(self, request, *args, **kwargs):
        # DRF turns exceptions into responses; explicitly roll back failed actions.
        response = super().dispatch(request, *args, **kwargs)
        if response.status_code >= 400:
            transaction.set_rollback(True)
        return response

    def get_object(self):
        obj = super().get_object()
        if self.request.method not in {"GET", "HEAD", "OPTIONS"}:
            obj = ComplianceApplication.objects.select_for_update().get(pk=obj.pk)
        return obj

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset
        qs = ComplianceApplication.objects.select_related("organisation", "created_by").prefetch_related("personnel", "documents", "conditions__evidence")
        if self.request.user.is_staff:
            return qs
        return qs.filter(organisation__memberships__user=self.request.user, organisation__memberships__is_active=True).distinct()

    def _record(self, application, event, **metadata):
        """Every compliance event is filed against both the organisation and the
        application, so the organisation audit and the per-application activity
        feed can each find it with one indexed lookup."""
        record_account_event(
            self.request, f"compliance.{event}",
            organisation_id=str(application.organisation_id),
            application_id=str(application.id),
            **metadata,
        )

    def _assert_editor(self, application):
        if self.request.user.is_staff:
            return
        if not application.organisation.memberships.filter(user=self.request.user, is_active=True, role__in=EDIT_ROLES).exists():
            raise PermissionDenied("Your organisation role cannot edit this application.")

    def _assert_editable(self, application):
        """The onboarding form itself. Locked once the desk has it, so a
        reviewer's verdict is never against content that changed underneath."""
        if application.status not in {ApplicationStatus.DRAFT, ApplicationStatus.ACTION_REQUIRED, ApplicationStatus.REJECTED}:
            raise ConflictError("This application cannot currently be edited.", code="application_locked")

    def _assert_evidence_editable(self, application):
        """Documents and personnel, which stay open for longer.

        An incomplete application may be submitted, so the applicant has to be
        able to supply what was missing without waiting for the desk to request
        each item individually. Adding evidence cannot invalidate a review the
        way an edited declaration would. Only a verified application is closed.
        """
        if application.status == ApplicationStatus.VERIFIED:
            raise ConflictError("This application has been verified and can no longer be changed.", code="application_locked")

    def _save_section(self, request, application, serializer_class, model_field, check=None):
        self._assert_editor(application)
        self._assert_editable(application)
        serializer = serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        if check is not None:
            check(serializer.validated_data["data"])
        setattr(application, model_field, serializer.data["data"])
        application.save(update_fields=[model_field, "updated_at"])
        self._record(application, "section_saved", section=model_field)
        return Response(self.get_serializer(application).data)

    def perform_create(self, serializer):
        organisation = serializer.validated_data["organisation"]
        if not self.request.user.is_staff and not organisation.memberships.filter(user=self.request.user, is_active=True, role__in=EDIT_ROLES).exists():
            raise PermissionDenied("Your organisation role cannot create an application.")
        application = serializer.save(created_by=self.request.user)
        record_account_event(self.request, "compliance.application_created", organisation_id=str(application.organisation_id), application_id=str(application.id))

    @extend_schema(request=OrganisationSectionSerializer, responses={status.HTTP_200_OK: ComplianceApplicationSerializer})
    @action(detail=True, methods=["patch"], url_path="sections/organisation", url_name="organisation-section")
    def organisation_section(self, request, pk=None):
        application = self.get_object()
        self._assert_editor(application)
        self._assert_editable(application)
        serializer = OrganisationSectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.data["data"]
        # A verified company's identity is what the vetting desk checked; a
        # new draft application must not rewrite it (same rule as the
        # organisation update endpoint).
        refuse_verified_change(application.organisation, request.user, {
            "name": data["name"],
            "registration_number": data["registration_number"],
            "tax_identifier": data["tax_identifier"],
            "address": data["registered_address"],
            "country": data["country"],
            "state": data["state"],
        })
        application.organisation_profile = data
        application.organisation_profile["year_established"] = data["year_established"]
        application.save(update_fields=["organisation_profile", "updated_at"])

        organisation = application.organisation
        organisation.name = data["name"]
        # organisation_type drives desk/oversight access across every vertical
        # (see organisations.access.audience), so once it is set, only the
        # platform may change it — matching the rule OrganisationSerializer
        # enforces on the regular organisation-update endpoint. Without this,
        # an applicant could flip their own mining-company organisation to
        # compliance_partner through this form and end up holding both a
        # miner and a compliance-desk dashboard on the same organisation.
        if organisation.organisation_type and organisation.organisation_type != data["organisation_type"] and not self.request.user.is_staff:
            raise PermissionDenied("An organisation's type can only be changed by the platform.")
        organisation.organisation_type = data["organisation_type"]
        organisation.registration_number = data["registration_number"]
        organisation.tax_identifier = data["tax_identifier"]
        organisation.website = data.get("website", "")
        organisation.address = data["registered_address"]
        organisation.country = data["country"]
        organisation.state = data["state"]
        organisation.save(update_fields=[
            "name", "organisation_type", "registration_number", "tax_identifier", "website",
            "address", "country", "state", "updated_at",
        ])
        self._record(application, "section_saved", section="organisation_profile")
        return Response(self.get_serializer(application).data)

    @extend_schema(request=RepresentativeSectionSerializer, responses={status.HTTP_200_OK: ComplianceApplicationSerializer})
    @action(detail=True, methods=["patch"], url_path="sections/representative", url_name="representative-section")
    def representative_section(self, request, pk=None):
        return self._save_section(request, self.get_object(), RepresentativeSectionSerializer, "representative")

    @extend_schema(request=ServicesSectionSerializer, responses={status.HTTP_200_OK: ComplianceApplicationSerializer})
    @action(detail=True, methods=["patch"], url_path="sections/services", url_name="services-section")
    def services_section(self, request, pk=None):
        return self._save_section(request, self.get_object(), ServicesSectionSerializer, "services")

    @extend_schema(request=ProfessionalCapabilitySectionSerializer, responses={status.HTTP_200_OK: ComplianceApplicationSerializer})
    @action(detail=True, methods=["patch"], url_path="sections/professional-capability", url_name="professional-capability-section")
    def professional_capability_section(self, request, pk=None):
        return self._save_section(request, self.get_object(), ProfessionalCapabilitySectionSerializer, "professional_capability")

    @extend_schema(request=InspectionCapabilitySectionSerializer, responses={status.HTTP_200_OK: ComplianceApplicationSerializer})
    @action(detail=True, methods=["patch"], url_path="sections/inspection-capability", url_name="inspection-capability-section")
    def inspection_capability_section(self, request, pk=None):
        return self._save_section(request, self.get_object(), InspectionCapabilitySectionSerializer, "inspection_capability")

    @extend_schema(request=ConflictDeclarationSectionSerializer, responses={status.HTTP_200_OK: ComplianceApplicationSerializer})
    @action(detail=True, methods=["patch"], url_path="sections/conflict-declaration", url_name="conflict-declaration-section")
    def conflict_declaration_section(self, request, pk=None):
        return self._save_section(request, self.get_object(), ConflictDeclarationSectionSerializer, "conflict_declaration")

    @extend_schema(request=DeclarationSectionSerializer, responses={status.HTTP_200_OK: ComplianceApplicationSerializer})
    @action(detail=True, methods=["patch"], url_path="sections/declaration", url_name="declaration-section")
    def declaration_section(self, request, pk=None):
        application = self.get_object()

        def signed_by_representative(data):
            error = signatory_error(application, data.get("signatory_name"))
            if error:
                raise ValidationError({"data": {"signatory_name": [error]}})

        return self._save_section(request, application, DeclarationSectionSerializer, "declaration", check=signed_by_representative)

    @extend_schema(request=OpenApiTypes.OBJECT, responses={status.HTTP_200_OK: ComplianceApplicationSerializer})
    @action(
        detail=True, methods=["patch"],
        url_path=r"sections/quality-(?P<section>[a-z-]+)", url_name="quality-section",
    )
    def quality_section(self, request, pk=None, section=None):
        """Save one Quality & Control section into `quality_profile`."""
        if section not in QUALITY_SECTIONS:
            raise AppError("Unknown Quality & Control section.", code="not_found", status_code=404)
        application = self.get_object()
        self._assert_editor(application)
        self._assert_editable(application)
        serializer = quality_section_serializer(section)(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data["data"]
        if section == "declaration":
            error = quality_signature_error(request.user, data["signature"])
            if error:
                raise ValidationError({"data": {"signature": [error]}})
        application.quality_profile = {**application.quality_profile, section: data}
        fields = ["quality_profile", "updated_at"]
        if section == "organisation":
            self._apply_quality_organisation(application, data)
            fields.append("organisation_profile")
        application.save(update_fields=fields)
        self._record(application, "section_saved", section=f"quality {section}")
        return Response(self.get_serializer(application).data)

    def _apply_quality_organisation(self, application, data):
        """Write the Q&C organisation details through to the Organisation record."""
        organisation = application.organisation
        refuse_verified_change(organisation, self.request.user, {
            "name": data["legal_name"],
            "registration_number": data["registration_number"],
            "tax_identifier": data["tax_identifier"],
            "address": data["registered_address"],
            "country": data["country"],
        })
        registers_as = QUALITY_ORGANISATION_TYPES[data["organisation_type"]]
        # Only the platform may change an organisation's type once it is set
        # (see organisation_section); a later edit of the Q&C type keeps the
        # platform type the organisation was registered with.
        if not organisation.organisation_type or self.request.user.is_staff:
            organisation.organisation_type = registers_as
        organisation.name = data["legal_name"]
        organisation.registration_number = data["registration_number"]
        organisation.tax_identifier = data["tax_identifier"]
        organisation.website = data.get("website", "")
        organisation.address = data["registered_address"]
        organisation.country = data["country"]
        organisation.save(update_fields=[
            "name", "organisation_type", "registration_number", "tax_identifier", "website",
            "address", "country", "updated_at",
        ])
        # Everything that lists applications reads the name from here.
        application.organisation_profile = {
            **application.organisation_profile,
            "name": data["legal_name"],
            "organisation_type": organisation.organisation_type,
            "registration_number": data["registration_number"],
            "tax_identifier": data["tax_identifier"],
            "website": data.get("website", ""),
            "registered_address": data["registered_address"],
            "country": data["country"],
        }

    def _sync_quality(self, application):
        """Keep the Quality & Control desk's copy in step once it has the file."""
        if is_quality_application(application) and application.status != ApplicationStatus.DRAFT:
            from quality.bridge import sync_partner_application
            sync_partner_application(application, self.request.user)

    @extend_schema(methods=["GET"], responses={status.HTTP_200_OK: PersonnelSerializer(many=True)})
    @extend_schema(methods=["POST"], request=PersonnelSerializer, responses={status.HTTP_201_CREATED: PersonnelSerializer})
    @action(detail=True, methods=["get", "post"], parser_classes=[JSONParser, MultiPartParser, FormParser])
    def personnel(self, request, pk=None):
        application = self.get_object()
        if request.method == "GET":
            return Response(PersonnelSerializer(application.personnel.all(), many=True, context={"request": request}).data)
        self._assert_editor(application)
        self._assert_evidence_editable(application)
        serializer = PersonnelSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        person = serializer.save(application=application)
        self._record(application, "personnel_added", personnel_id=str(person.id), full_name=person.full_name)
        return Response(PersonnelSerializer(person, context={"request": request}).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        methods=["PATCH"], request=PersonnelSerializer,
        responses={status.HTTP_200_OK: PersonnelSerializer},
        parameters=[OpenApiParameter("personnel_id", OpenApiTypes.UUID, OpenApiParameter.PATH)],
    )
    @extend_schema(
        methods=["DELETE"], responses={status.HTTP_204_NO_CONTENT: None},
        parameters=[OpenApiParameter("personnel_id", OpenApiTypes.UUID, OpenApiParameter.PATH)],
    )
    @action(detail=True, methods=["patch", "delete"], url_path=r"personnel/(?P<personnel_id>[^/.]+)", parser_classes=[MultiPartParser, FormParser, JSONParser])
    def personnel_detail(self, request, pk=None, personnel_id=None):
        application = self.get_object()
        self._assert_editor(application)
        self._assert_evidence_editable(application)
        person = application.personnel.filter(id=personnel_id).first()
        if not person:
            raise AppError("Personnel record not found.", code="not_found", status_code=404)
        if request.method == "DELETE":
            full_name = person.full_name
            person.delete()
            self._record(application, "personnel_removed", personnel_id=str(personnel_id), full_name=full_name)
            return Response(status=status.HTTP_204_NO_CONTENT)
        serializer = PersonnelSerializer(person, data=request.data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        self._record(application, "personnel_updated", personnel_id=str(person.id), full_name=person.full_name)
        return Response(serializer.data)

    @extend_schema(methods=["GET"], responses=ComplianceDocumentSerializer(many=True))
    @extend_schema(
        methods=["POST"], request=ComplianceDocumentUploadSerializer,
        responses={200: ComplianceDocumentSerializer, 201: ComplianceDocumentSerializer},
        description="Upload or replace a checklist/requested document. Send document_type and file as multipart/form-data. PDF, Word, JPEG and PNG are supported, up to 10 MB. The title is assigned by the server.",
    )
    @action(detail=True, methods=["get", "post"], parser_classes=[MultiPartParser], pagination_class=None)
    def documents(self, request, pk=None):
        application = self.get_object()
        if request.method == "GET":
            return Response(ComplianceDocumentSerializer(application.documents.all(), many=True, context={"request": request}).data)
        document_type = request.data.get("document_type", "")
        required, existing = self._document_target(application, document_type)
        if "file" not in request.FILES:
            raise AppError("A replacement file is required.", code="validation_error")
        serializer = ComplianceDocumentUploadSerializer(existing, data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        title = required[document_type] if document_type in required else existing.title
        document = serializer.save(application=application, title=title, status=ComplianceDocument.Status.SUBMITTED, review_notes="", reviewed_at=None, reviewed_by=None)
        self._record(application, "document_uploaded", document_type=document.document_type, title=document.title)
        self._sync_quality(application)
        return Response(ComplianceDocumentSerializer(document, context={"request": request}).data, status=status.HTTP_200_OK if existing else status.HTTP_201_CREATED)

    def _document_target(self, application, document_type):
        """Who may upload ``document_type`` now, and where it goes.

        Shared by the multipart upload and the direct upload, so both refuse
        the same things. Returns the sector's checklist and the existing
        document of that type, if any.
        """
        self._assert_editor(application)
        # A verified Logistics account can still supply what the current
        # checklist asks for. Its verified evidence stays locked.
        if not (
            is_logistics_application(application)
            and document_type in LOGISTICS_DOCUMENT_TITLES
            and not application.documents.filter(document_type=document_type, status=ComplianceDocument.Status.VERIFIED).exists()
        ):
            self._assert_evidence_editable(application)
        if is_quality_application(application):
            required = QUALITY_DOCUMENT_TITLES
        elif is_logistics_application(application):
            required = LOGISTICS_DOCUMENT_TITLES
        else:
            required = dict(REQUIRED_DOCUMENTS)
        existing = application.documents.filter(document_type=document_type).first()
        if document_type not in required and not existing:
            raise AppError("This document type has not been requested.", code="unknown_document_type")
        return required, existing

    @extend_schema(
        request=DirectUploadStartSerializer,
        responses={200: OpenApiTypes.OBJECT},
        description=(
            "Start a direct upload of a checklist or requested document (QC-02). "
            "Returns mode \"direct\" with a presigned S3 POST (url and fields) valid for 15 minutes, "
            "locked to one key, the declared content type and at most 10 MB. Post the file to S3 with "
            "it, then call documents/uploads/{upload_id}/complete/. Returns mode \"server\" when files "
            "are not kept in S3; then send the file to documents/ as multipart instead."
        ),
    )
    @action(detail=True, methods=["post"], url_path="documents/uploads", url_name="start-document-upload", parser_classes=[JSONParser])
    def start_document_upload(self, request, pk=None):
        application = self.get_object()
        serializer = DirectUploadStartSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        self._document_target(application, data["document_type"])
        if not direct_uploads.enabled():
            return Response({"mode": "server"})
        key = direct_uploads.build_key(data["file_name"])
        pending = PendingDocumentUpload.objects.create(
            application=application,
            document_type=data["document_type"],
            key=key,
            original_name=data["file_name"],
            content_type=data["content_type"],
            size=data["size"],
            created_by=request.user,
            expires_at=timezone.now() + direct_uploads.UPLOAD_WINDOW,
        )
        form = direct_uploads.presigned_post(key, data["content_type"], MAX_UPLOAD_SIZE)
        return Response({
            "mode": "direct",
            "upload_id": str(pending.id),
            "url": form["url"],
            "fields": form["fields"],
            "expires_at": pending.expires_at,
            "max_size": MAX_UPLOAD_SIZE,
        })

    @extend_schema(
        request=None,
        responses={200: ComplianceDocumentSerializer, 201: ComplianceDocumentSerializer},
        parameters=[OpenApiParameter("upload_id", OpenApiTypes.UUID, OpenApiParameter.PATH)],
        description=(
            "Finish a direct upload: the API checks the stored file and attaches it to the application. "
            "Calling it again for a finished upload returns the same document."
        ),
    )
    @action(
        detail=True, methods=["post"], url_path=r"documents/uploads/(?P<upload_id>[^/.]+)/complete",
        url_name="complete-document-upload", parser_classes=[JSONParser],
    )
    def complete_document_upload(self, request, pk=None, upload_id=None):
        application = self.get_object()
        pending = application.pending_uploads.filter(id=upload_id).select_for_update().first()
        if not pending:
            raise AppError("Upload not found.", code="not_found", status_code=404)
        # Only the person who started it may finish it.
        if pending.created_by_id != request.user.id:
            raise PermissionDenied("This upload was started by someone else.")
        if pending.completed_at:
            if pending.document is None:
                raise AppError("Upload not found.", code="not_found", status_code=404)
            return Response(ComplianceDocumentSerializer(pending.document, context={"request": request}).data)
        required, existing = self._document_target(application, pending.document_type)
        try:
            direct_uploads.check_stored_file(pending, MAX_UPLOAD_SIZE)
        except direct_uploads.UploadProblem as problem:
            raise AppError(str(problem), code=problem.code)
        title = required[pending.document_type] if pending.document_type in required else existing.title
        document = existing or ComplianceDocument(application=application, document_type=pending.document_type)
        document.file.name = pending.key
        document.title = title
        document.status = ComplianceDocument.Status.SUBMITTED
        document.review_notes = ""
        document.reviewed_at = None
        document.reviewed_by = None
        document.save()
        pending.completed_at = timezone.now()
        pending.document = document
        pending.save(update_fields=["completed_at", "document", "updated_at"])
        self._record(application, "document_uploaded", document_type=document.document_type, title=document.title)
        self._sync_quality(application)
        return Response(
            ComplianceDocumentSerializer(document, context={"request": request}).data,
            status=status.HTTP_200_OK if existing else status.HTTP_201_CREATED,
        )

    def _serve(self, stored_file, filename):
        """Stream a stored file; see common.files.serve_stored_file."""
        return serve_stored_file(stored_file, filename)

    @extend_schema(parameters=[OpenApiParameter("document_id", OpenApiTypes.UUID, OpenApiParameter.PATH)])
    @action(detail=True, methods=["get"], url_path=r"documents/(?P<document_id>[^/.]+)/download", url_name="download-document")
    def download_document(self, request, pk=None, document_id=None):
        application = self.get_object()
        document = application.documents.filter(id=document_id).first()
        if not document or not document.file:
            raise AppError("Document not found.", code="not_found", status_code=404)
        return self._serve(document.file, document.original_name)

    @extend_schema(parameters=[OpenApiParameter("personnel_id", OpenApiTypes.UUID, OpenApiParameter.PATH)])
    @action(
        detail=True, methods=["get"],
        url_path=r"personnel/(?P<personnel_id>[^/.]+)/download/(?P<field>cv|certificate)",
        url_name="download-personnel-file",
    )
    def download_personnel_file(self, request, pk=None, personnel_id=None, field=None):
        application = self.get_object()
        person = application.personnel.filter(id=personnel_id).first()
        if not person:
            raise AppError("Personnel record not found.", code="not_found", status_code=404)
        stored_file = getattr(person, field)
        if not stored_file:
            raise AppError("No file has been uploaded for this record.", code="not_found", status_code=404)
        return self._serve(stored_file, Path(stored_file.name).name)

    @extend_schema(responses={status.HTTP_200_OK: ApplicationActivitySerializer(many=True)})
    @action(detail=True, methods=["get"])
    def activity(self, request, pk=None):
        """What has happened to this application, readable by its own members.

        Deliberately not the organisation audit endpoint: that one is scoped to
        the organisation, restricted to its administrators, and serialises the
        actor's email and IP address, none of which an applicant should be shown
        about a reviewer.
        """
        application = self.get_object()
        events = AccountAuditEvent.objects.filter(
            metadata__application_id=str(application.id)
        ).select_related("actor")
        page = self.paginate_queryset(events)
        serializer = ApplicationActivitySerializer(page if page is not None else events, many=True)
        return self.get_paginated_response(serializer.data) if page is not None else Response(serializer.data)

    @action(detail=True, methods=["get"], url_path="document-requirements")
    def document_requirements(self, request, pk=None):
        application = self.get_object()
        existing = {item.document_type: item for item in application.documents.all()}
        requirements = []
        if is_quality_application(application):
            checklist = QUALITY_DOCUMENTS
        elif is_logistics_application(application):
            checklist = [(key, title, required) for key, title, required, _ in LOGISTICS_DOCUMENTS]
            # Files from the old checklist are kept for the reviewer but are no
            # longer asked for, unless the desk still needs an answer on one.
            old_types = dict(REQUIRED_DOCUMENTS)
            existing = {key: doc for key, doc in existing.items()
                        if key not in old_types or doc.status in {"requested", "rejected"}}
        else:
            checklist = [(key, title, True) for key, title in REQUIRED_DOCUMENTS]
        for key, title, required in checklist:
            document = existing.pop(key, None)
            requirements.append({"document_type": key, "title": title, "required": required,
                                 "applies_when": LOGISTICS_DOCUMENT_CONDITIONS.get(key, ""),
                                 "status": document.status if document else "not_submitted",
                                 "due_date": document.due_date if document else None})
        requirements.extend({"document_type": doc.document_type, "title": doc.title, "required": True, "applies_when": "",
                             "status": doc.status, "due_date": doc.due_date} for doc in existing.values())
        return Response(requirements)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def submit(self, request, pk=None):
        application = self.get_object()
        self._assert_editor(application)
        self._assert_editable(application)
        progress = application_progress(application)
        if "account" in progress["blocking"]:
            raise AppError(
                "Verify your email address before submitting this application.",
                code="applicant_not_verified", status_code=409, details=progress,
            )
        if "rejected_documents" in progress["blocking"]:
            rejected = progress["documents"]["rejected"]
            raise AppError(
                "Replace the rejected document"
                + ("s" if len(rejected) > 1 else "")
                + " before submitting again: "
                + ", ".join(name.replace("_", " ") for name in rejected)
                + ".",
                code="documents_rejected", status_code=409, details=progress,
            )
        error = submission_signature_error(application, request.user)
        if error:
            raise AppError(error, code="signatory_mismatch", status_code=409, details=progress)
        application.submitted_at = timezone.now()
        transition(application, ApplicationStatus.UNDER_REVIEW)
        # An incomplete file may be submitted, so what was missing at that
        # moment is recorded: the reviewer needs to see what they were handed,
        # and completeness recomputed later would not tell them.
        record_account_event(
            request, "compliance.application_submitted",
            organisation_id=str(application.organisation_id), application_id=str(application.id),
            percent=progress["percent"], outstanding=progress["outstanding_sections"],
        )
        self._sync_quality(application)
        return Response(self.get_serializer(application).data)

    @extend_schema(request=ApplicationDecisionSerializer, responses=ComplianceApplicationSerializer)
    @action(detail=True, methods=["post"], permission_classes=[IsAdminUser])
    def decide(self, request, pk=None):
        application = self.get_object()
        require_review(application)
        serializer = ApplicationDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        target = serializer.validated_data["status"]
        if target == ApplicationStatus.UNDER_REVIEW:
            raise ConflictError("The applicant must resubmit using the submit endpoint.", code="resubmission_required")
        if target in {ApplicationStatus.VERIFIED, ApplicationStatus.CONDITIONALLY_APPROVED}:
            progress = application_progress(application)
            if progress["percent"] != 100:
                raise AppError("The application is incomplete.", code="application_incomplete", status_code=409, details=progress)
            if application.documents.exclude(status="verified").exists():
                raise ConflictError("Review and verify every document before approval.", code="documents_not_verified")
        new_conditions = serializer.validated_data.get("conditions", [])
        if target == ApplicationStatus.CONDITIONALLY_APPROVED and not new_conditions and not application.conditions.exclude(status="cleared").exists():
            raise AppError("Provide at least one approval condition with a deadline.", code="conditions_required")
        if target == ApplicationStatus.VERIFIED and application.conditional_requirements and not application.conditions.exists():
            raise ConflictError("Convert legacy approval conditions into structured conditions before verification.", code="conditions_required")
        if target == ApplicationStatus.VERIFIED and application.conditions.exclude(status="cleared").exists():
            raise ConflictError("Clear all approval conditions before verification.", code="conditions_not_cleared")
        application.review_notes = serializer.validated_data.get("notes", "")
        application.conditional_requirements = serializer.validated_data.get("conditional_requirements", application.conditional_requirements)
        application.reviewed_by = request.user
        application.reviewed_at = timezone.now()
        transition(application, target, reviewer=request.user)
        for condition in new_conditions:
            ApprovalCondition.objects.create(application=application, created_by=request.user, **condition)
        record_account_event(request, "compliance.application_decided", application_id=str(application.id), organisation_id=str(application.organisation_id), status=target)
        self._sync_quality(application)
        return Response(self.get_serializer(application).data)

    @extend_schema(request=RequestedDocumentSerializer, responses=RequestedDocumentSerializer)
    @action(detail=True, methods=["post"], permission_classes=[IsAdminUser], url_path="request-document")
    def request_document(self, request, pk=None):
        application = self.get_object()
        require_review(application)
        serializer = RequestedDocumentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        document, _ = ComplianceDocument.objects.update_or_create(
            application=application, document_type=serializer.validated_data["document_type"],
            defaults={"title": serializer.validated_data["title"], "request_message": serializer.validated_data.get("request_message", ""), "status": ComplianceDocument.Status.REQUESTED, "requested_by": request.user, "due_date": serializer.validated_data.get("due_date"), "review_notes": "", "reviewed_at": None, "reviewed_by": None},
        )
        if application.status != ApplicationStatus.ACTION_REQUIRED:
            transition(application, ApplicationStatus.ACTION_REQUIRED)
        record_account_event(request, "compliance.document_requested", application_id=str(application.id), organisation_id=str(application.organisation_id), document_id=str(document.id))
        picked_up(application)
        self._sync_quality(application)
        return Response(RequestedDocumentSerializer(document).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=DocumentReviewSerializer, responses=ComplianceDocumentSerializer, parameters=[OpenApiParameter("document_id", OpenApiTypes.UUID, OpenApiParameter.PATH)])
    @action(detail=True, methods=["post"], permission_classes=[IsAdminUser], url_path=r"documents/(?P<document_id>[^/.]+)/review")
    def review_document(self, request, pk=None, document_id=None):
        application = self.get_object()
        require_review(application)
        document = get_object_or_404(application.documents, id=document_id)
        if not document.file or document.status != "submitted":
            raise ConflictError("Only submitted documents can be reviewed.", code="document_not_submitted")
        serializer = DocumentReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        document.status = serializer.validated_data["status"]
        document.review_notes = serializer.validated_data.get("notes", "")
        document.reviewed_by = request.user
        document.reviewed_at = timezone.now()
        document.save(update_fields=["status", "review_notes", "reviewed_by", "reviewed_at", "updated_at"])
        if document.status == "rejected" and application.status != ApplicationStatus.ACTION_REQUIRED:
            transition(application, ApplicationStatus.ACTION_REQUIRED)
        record_account_event(request, "compliance.document_reviewed", application_id=str(application.id), organisation_id=str(application.organisation_id), document_id=str(document.id), status=document.status)
        picked_up(application)
        self._sync_quality(application)
        return Response(ComplianceDocumentSerializer(document, context={"request": request}).data)

    @extend_schema(methods=["GET"], responses=ApprovalConditionSerializer(many=True))
    @extend_schema(methods=["POST"], request=ApprovalConditionSerializer, responses=ApprovalConditionSerializer)
    @action(detail=True, methods=["get", "post"])
    def conditions(self, request, pk=None):
        application = self.get_object()
        if request.method == "GET":
            return Response(ApprovalConditionSerializer(application.conditions.all(), many=True, context={"request": request}).data)
        if not request.user.is_staff:
            raise PermissionDenied("Only staff may issue conditions.")
        require_review(application)
        serializer = ApprovalConditionSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        condition = serializer.save(application=application, created_by=request.user)
        record_account_event(request, "compliance.condition_created", application_id=str(application.id), organisation_id=str(application.organisation_id), condition_id=str(condition.id))
        return Response(ApprovalConditionSerializer(condition, context={"request": request}).data, status=201)

    @extend_schema(request=ConditionEvidenceSerializer, responses=ConditionEvidenceSerializer,
                   parameters=[OpenApiParameter("condition_id", OpenApiTypes.UUID, OpenApiParameter.PATH)])
    @action(detail=True, methods=["post"], url_path=r"conditions/(?P<condition_id>[^/.]+)/evidence", parser_classes=[MultiPartParser, FormParser])
    def condition_evidence(self, request, pk=None, condition_id=None):
        application = self.get_object()
        self._assert_editor(application)
        if application.status not in {ApplicationStatus.CONDITIONALLY_APPROVED, ApplicationStatus.ACTION_REQUIRED}:
            raise ConflictError("Evidence cannot be submitted in this application state.", code="application_locked")
        condition = get_object_or_404(application.conditions, pk=condition_id)
        if condition.status not in {ApprovalCondition.Status.PENDING, ApprovalCondition.Status.REJECTED}:
            raise ConflictError("Evidence is already awaiting review or this condition is cleared.", code="condition_locked")
        serializer = ConditionEvidenceSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        evidence = serializer.save(condition=condition, submitted_by=request.user)
        condition.status = ApprovalCondition.Status.SUBMITTED
        condition.save(update_fields=["status", "updated_at"])
        record_account_event(request, "compliance.condition_evidence_submitted", application_id=str(application.id), organisation_id=str(application.organisation_id), condition_id=str(condition.id), evidence_id=str(evidence.id))
        return Response(ConditionEvidenceSerializer(evidence, context={"request": request}).data, status=201)

    @extend_schema(request=DocumentReviewSerializer, responses=ApprovalConditionSerializer,
                   parameters=[OpenApiParameter("condition_id", OpenApiTypes.UUID, OpenApiParameter.PATH), OpenApiParameter("evidence_id", OpenApiTypes.UUID, OpenApiParameter.PATH)])
    @action(detail=True, methods=["post"], permission_classes=[IsAdminUser], url_path=r"conditions/(?P<condition_id>[^/.]+)/evidence/(?P<evidence_id>[^/.]+)/review")
    def review_condition_evidence(self, request, pk=None, condition_id=None, evidence_id=None):
        application = self.get_object()
        require_review(application)
        condition = get_object_or_404(application.conditions, pk=condition_id)
        evidence = get_object_or_404(condition.evidence, pk=evidence_id)
        if condition.status != "submitted" or evidence.status != "submitted":
            raise ConflictError("Only pending evidence can be reviewed.", code="evidence_not_submitted")
        serializer = DocumentReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        evidence.status = serializer.validated_data["status"]
        evidence.review_notes = serializer.validated_data.get("notes", "")
        evidence.reviewed_by = request.user
        evidence.reviewed_at = timezone.now()
        evidence.save()
        condition.status = ApprovalCondition.Status.CLEARED if evidence.status == "verified" else ApprovalCondition.Status.REJECTED
        condition.save(update_fields=["status", "updated_at"])
        record_account_event(request, "compliance.condition_evidence_reviewed", application_id=str(application.id), organisation_id=str(application.organisation_id), condition_id=str(condition.id), evidence_id=str(evidence.id), status=evidence.status)
        return Response(ApprovalConditionSerializer(condition, context={"request": request}).data)

    @extend_schema(methods=["GET"], responses=ApplicationMessageSerializer(many=True))
    @extend_schema(methods=["POST"], request=ApplicationMessageSerializer, responses=ApplicationMessageSerializer)
    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        application = self.get_object()
        messages = application.messages.all()
        if not request.user.is_staff:
            messages = messages.filter(is_internal=False)
        if request.method == "GET":
            return Response(ApplicationMessageSerializer(messages, many=True, context={"request": request}).data)
        serializer = ApplicationMessageSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        message = serializer.save(application=application, author=request.user)
        return Response(ApplicationMessageSerializer(message, context={"request": request}).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="messages/mark-read")
    def mark_messages_read(self, request, pk=None):
        application = self.get_object()
        messages = application.messages.exclude(read_receipts__user=request.user).exclude(author=request.user)
        if not request.user.is_staff:
            messages = messages.filter(is_internal=False)
        updated = 0
        for message in messages:
            _, created = MessageReadReceipt.objects.get_or_create(message=message, user=request.user)
            updated += int(created)
        return Response({"marked_read": updated})


class DashboardViewSet(viewsets.ViewSet):
    serializer_class = DashboardResponseSerializer

    def list(self, request):
        applications = ComplianceApplication.objects.filter(organisation__memberships__user=request.user, organisation__memberships__is_active=True).select_related("organisation", "created_by").prefetch_related("documents", "personnel", "conditions__evidence").distinct()
        data = []
        for application in applications:
            progress = application_progress(application)
            data.append({
                "application_id": application.id, "reference": application.reference,
                "organisation_id": application.organisation_id,
                "organisation_name": application.organisation.name, "status": application.status,
                "progress": progress, "personnel_count": application.personnel.count(),
                "documents_submitted": progress["documents"]["submitted"],
                "documents_required": progress["documents"]["required"],
                "documents_requested": application.documents.filter(status=ComplianceDocument.Status.REQUESTED).count(),
                "unread_messages": application.messages.filter(is_internal=False).exclude(read_receipts__user=request.user).exclude(author=request.user).count(),
                "review_notes": application.review_notes, "conditional_requirements": application.conditional_requirements,
                "beldium_id": application.organisation.beldium_id,
                "conditions": ApprovalConditionSerializer(application.conditions.all(), many=True, context={"request": request}).data,
                "requested_documents": ComplianceDocumentSerializer(application.documents.filter(status__in=["requested", "rejected"]), many=True, context={"request": request}).data,
            })
        return Response({"applications": data})
