from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from django.utils import timezone

from common.exceptions import ConflictError
from onboarding.models import ParticipantApplication, RegulatorAccessRequest
from onboarding.participants import TYPE_FOR_SECTOR
from organisations import rights
from organisations.audit import record_event
from organisations.identity_lock import refuse_verified_change
from organisations.models import (
    MembershipRole,
    Organisation,
    OrganisationMembership,
    OrganisationType,
    SectorAccessGrant,
)


def active_membership_in_sector(user, sector):
    """The caller's active membership in a company of ``sector``, if any.
    The pilot allows one active company per sector (D7)."""
    for membership in OrganisationMembership.objects.filter(user=user, is_active=True).select_related(
        "organisation__compliance_application"
    ).prefetch_related("organisation__sector_grants"):
        if rights.organisation_matches(membership.organisation, sector) is True:
            return membership
    return None


@transaction.atomic
def register_participant(request, *, sector, name, registration_number="", participant_subtype=""):
    """Create the company, make the caller its active owner and open its
    draft application, all in one transaction (BE-O3)."""
    user = request.user
    if sector in {"export", "processing", "warehousing"} and user.portal and user.portal != sector:
        raise PermissionDenied("Register this company from its own sector portal.")
    if active_membership_in_sector(user, sector):
        raise ConflictError(
            "You already belong to a company in this sector. The pilot allows one per person.",
            code="already_in_sector",
        )
    organisation_type = TYPE_FOR_SECTOR[sector]
    if Organisation.objects.filter(name__iexact=name, organisation_type=organisation_type).exclude(
        verification_status="rejected"
    ).exists():
        raise ConflictError(
            f'A company named "{name}" is already registered. Ask its administrator to invite you instead.',
            code="organisation_exists",
        )
    try:
        with transaction.atomic():
            organisation = Organisation.objects.create(
                name=name,
                organisation_type=organisation_type,
                participant_subtype=participant_subtype,
                registration_number=registration_number,
            )
    except IntegrityError:
        raise ConflictError(
            "A company with this registration number is already registered.",
            code="organisation_exists",
        )
    OrganisationMembership.objects.create(
        organisation=organisation, user=user, role=MembershipRole.OWNER,
        approved_at=timezone.now(),
    )
    application = ParticipantApplication.objects.create(
        organisation=organisation,
        sector=sector,
        flow_version=2 if user.portal == sector and sector in {"export", "processing", "warehousing"} else 1,
        participant_subtype=participant_subtype,
        company={"legalName": name, "rcNumber": registration_number} if registration_number else {"legalName": name},
        created_by=user,
    )
    record_event(request, "organisation.created", organisation=organisation, sector=sector)
    return application


def ensure_sector_profile(organisation):
    """Create the sector register record after a participant is verified."""
    application = ParticipantApplication.objects.filter(
        organisation=organisation, status=ParticipantApplication.Status.SUBMITTED,
    ).select_related("created_by").first()
    if application is None:
        return None
    representative = application.representative or {}
    contact = {
        "contact_name": representative.get("fullName") or getattr(application.created_by, "full_name", "") or "",
        "contact_email": representative.get("email") or organisation.email or getattr(application.created_by, "email", ""),
        "contact_phone": representative.get("phone") or organisation.phone_number or "",
    }
    if application.sector == "export":
        from export.models import Exporter

        profile, _ = Exporter.objects.get_or_create(organisation=organisation, defaults=contact)
        return profile
    if application.sector == "warehousing":
        from warehousing.models import WarehouseOperator

        profile, _ = WarehouseOperator.objects.get_or_create(organisation=organisation, defaults=contact)
        return profile
    if application.sector == "processing":
        from processing.models import ProcessingType, Processor

        declared = (application.operations or {}).get("processingTypes") or []
        processing_type = next((value for value in declared if value in ProcessingType.values), "") if isinstance(declared, list) else ""
        profile = Processor.objects.filter(organisation=organisation).first()
        if profile is not None:
            return profile
        return Processor.objects.create(
            organisation=organisation, name=organisation.name,
            rc_number=organisation.registration_number, tin=organisation.tax_identifier,
            state=organisation.state, processing_type=processing_type,
        )
    return None


def create_operator_desk_record(application):
    """Put a version 2 submission in the existing sector desk queue."""
    profile = ensure_sector_profile(application.organisation)
    steps = application.steps
    if application.sector == "export":
        from export import models as models, services as desk

        review, created = models.ExportApplication.objects.get_or_create(
            exporter=profile, defaults={
                "created_by": application.submitted_by, "status": models.ApplicationStatus.SUBMITTED,
                "submitted_at": application.submitted_at,
            },
        )
        if not created:
            raise ConflictError("This exporter already has a desk application.", code="desk_application_exists")
        desk.initialise(review)
        mapping = {"exporter": (1, 2, 3, 8), "product": (4,), "logistics": (5,), "customs": (6,), "quality": (7,)}
        for key, numbers in mapping.items():
            models.DomainReview.objects.filter(application=review, key=key).update(
                data={f"step{number}": steps.get(str(number), {}) for number in numbers}
            )
        desk.lifecycle_email(review, "submitted")
    elif application.sector == "warehousing":
        from warehousing import models as models, services as desk

        review, created = models.WarehousingApplication.objects.get_or_create(
            warehouse=profile, defaults={
                "created_by": application.submitted_by, "status": models.ApplicationStatus.SUBMITTED,
                "submitted_at": application.submitted_at,
            },
        )
        if not created:
            raise ConflictError("This warehouse already has a desk application.", code="desk_application_exists")
        desk.initialise(review)
        mapping = {"operator": (1, 2, 8), "storage": (3,), "facility": (4,), "equipment": (5,), "safety": (6,), "quality": (7,)}
        for key, numbers in mapping.items():
            models.DomainReview.objects.filter(application=review, key=key).update(
                data={f"step{number}": steps.get(str(number), {}) for number in numbers}
            )
        desk.lifecycle_email(review, "submitted")
    elif application.sector == "processing":
        from processing import models as models

        identity = steps.get("1", {})
        services = steps.get("3", {})
        review = models.ProcessingApplication.objects.create(
            processor=profile, organisation=application.organisation,
            created_by=application.submitted_by, company=application.organisation.name,
            rc_number=application.organisation.registration_number,
            tin=application.organisation.tax_identifier,
            processing_type=profile.processing_type,
            state=identity.get("state", ""), lga=identity.get("lga", ""),
            contact_name=steps.get("2", {}).get("fullName", ""),
            contact_email=steps.get("2", {}).get("workEmail", ""),
            contact_phone=steps.get("2", {}).get("phone", ""),
            capacity=str(services.get("monthlyCapacityKg", "")),
            submitted_on=application.submitted_at.date(),
        )
        mapping = {"corporate": (1, 2, 8), "operational": (3,), "facility": (4,), "equipment": (5,), "regulatory": (6,), "quality": (7,)}
        for key in models.SectionKey.values:
            numbers = mapping.get(key, ())
            models.ApplicationSection.objects.create(
                application=review, key=key,
                fields=[{"label": f"Operator application step {number}", "value": steps.get(str(number), {})} for number in numbers],
            )
    copied = {}
    for document in application.documents.order_by("title", "version"):
        if application.sector == "export":
            copy = models.ExportDocument.objects.create(
                application=review, domain=models.Domain.EXPORTER,
                document_type=document.title, title=document.title,
                file=document.file.name, original_name=document.original_name,
                version=document.version, is_current=document.is_current,
                uploaded_by=document.uploaded_by or application.submitted_by,
            )
        elif application.sector == "warehousing":
            copy = models.WarehousingDocument.objects.create(
                application=review, domain=models.Domain.OPERATOR,
                document_type=document.title, title=document.title,
                file=document.file.name, original_name=document.original_name,
                version=document.version, is_current=document.is_current,
                uploaded_by=document.uploaded_by or application.submitted_by,
            )
        else:
            copy = models.ProcessingDocument.objects.create(
                application=review, processor=profile, section=models.SectionKey.CORPORATE,
                name=document.title, file=document.file.name,
                version=document.version, is_current=document.is_current,
                previous_version=copied.get(document.previous_version_id),
                uploaded_by=document.uploaded_by or application.submitted_by,
            )
        copied[document.pk] = copy
    return review


def operator_desk_state(application):
    """Expose the desk's live lifecycle without rewriting submitted evidence."""
    if application.flow_version != 2 or application.status == ParticipantApplication.Status.DRAFT:
        return application.status, None
    if application.sector == "export":
        from export.models import ExportApplication

        review = ExportApplication.objects.filter(exporter__organisation=application.organisation).first()
        state = review.status if review else ""
    elif application.sector == "warehousing":
        from warehousing.models import WarehousingApplication

        review = WarehousingApplication.objects.filter(warehouse__organisation=application.organisation).first()
        state = review.status if review else ""
    elif application.sector == "processing":
        from processing.models import ProcessingApplication

        review = ProcessingApplication.objects.filter(organisation=application.organisation).order_by("-created_at").first()
        state = review.stage if review else ""
    else:
        return application.status, None
    status_map = {
        "under_review": ParticipantApplication.Status.UNDER_REVIEW,
        "in_review": ParticipantApplication.Status.UNDER_REVIEW,
        "awaiting_information": ParticipantApplication.Status.INFORMATION_REQUESTED,
        "awaiting_info": ParticipantApplication.Status.INFORMATION_REQUESTED,
        "approved": ParticipantApplication.Status.DECISION_RECORDED,
        "conditionally_approved": ParticipantApplication.Status.DECISION_RECORDED,
        "rejected": ParticipantApplication.Status.DECISION_RECORDED,
        "decided": ParticipantApplication.Status.DECISION_RECORDED,
    }
    return status_map.get(state, application.status), review.pk if review else None


# The answers in the company section that the organisation's own profile
# keeps too.
COMPANY_PROFILE_FIELDS = {
    "legalName": "name",
    "rcNumber": "registration_number",
    "tin": "tax_identifier",
    "email": "email",
    "phone": "phone_number",
    "website": "website",
    "address": "address",
    "state": "state",
}


def sync_company_profile(organisation, company, user=None):
    changed = []
    proposed = {}
    for answer, field in COMPANY_PROFILE_FIELDS.items():
        if answer not in company:
            continue
        value = str(company.get(answer) or "").strip()
        if field == "state" and value == "Select…":
            value = ""
        if field == "name" and not value:
            continue
        max_length = Organisation._meta.get_field(field).max_length
        if max_length:
            value = value[:max_length]
        proposed[field] = value
    # A verified company's identity is what the vetting desk checked; a
    # new draft application must not rewrite it (same rule as the
    # organisation update endpoint).
    refuse_verified_change(organisation, user, proposed)
    for field, value in proposed.items():
        if getattr(organisation, field) != value:
            setattr(organisation, field, value)
            changed.append(field)
    if not changed:
        return
    others = [f.name for f in Organisation._meta.fields if f.name not in changed]
    try:
        organisation.full_clean(exclude=others, validate_unique=False, validate_constraints=False)
    except DjangoValidationError as exc:
        raise serializers.ValidationError({"company": exc.message_dict})
    try:
        with transaction.atomic():
            organisation.save(update_fields=changed + ["updated_at"])
    except IntegrityError:
        raise ConflictError(
            "A company with this registration number is already registered.",
            code="organisation_exists",
        )


@transaction.atomic
def approve_regulator_request(request, access_request, sectors):
    """Create the agency's organisation, make the requester its owner and
    write the read-only grants for the approved sectors (BE-O5)."""
    from logistics.models import LogisticsAccessGrant, LogisticsCompany
    from mining.models import MiningAccessGrant

    access_request = RegulatorAccessRequest.objects.select_for_update().get(pk=access_request.pk)
    if access_request.status != RegulatorAccessRequest.Status.PENDING:
        raise ConflictError("This request has already been decided.", code="regulator_request_decided")
    now = timezone.now()
    organisation = Organisation.objects.create(
        name=access_request.agency_name,
        organisation_type=OrganisationType.REGULATOR,
        email=access_request.official_email,
        state=access_request.state,
        address=access_request.office,
        verification_status="verified",
        submitted_at=access_request.created_at,
        verified_at=now,
        verified_by=request.user,
    )
    OrganisationMembership.objects.update_or_create(
        organisation=organisation,
        user=access_request.requester,
        defaults={
            "role": MembershipRole.OWNER,
            "title": access_request.requester_title,
            "is_active": True,
            "approved_by": request.user,
            "approved_at": now,
        },
    )
    for sector in sectors:
        SectorAccessGrant.objects.create(organisation=organisation, sector=sector, granted_by=request.user)
    requester = access_request.requester
    if "logistics" in sectors:
        for company in LogisticsCompany.objects.only("id"):
            LogisticsAccessGrant.objects.update_or_create(
                company=company, user=requester, role="regulator", defaults={"is_active": True},
            )
    if "mining" in sectors:
        for mining_org in Organisation.objects.filter(organisation_type=OrganisationType.MINING_COMPANY).only("id"):
            MiningAccessGrant.objects.update_or_create(
                organisation=mining_org, user=requester, role="regulator", defaults={"is_active": True},
            )
    access_request.status = RegulatorAccessRequest.Status.APPROVED
    access_request.approved_sectors = list(sectors)
    access_request.decided_by = request.user
    access_request.decided_at = now
    access_request.organisation = organisation
    access_request.save(update_fields=[
        "status", "approved_sectors", "decided_by", "decided_at", "organisation", "updated_at",
    ])
    record_event(
        request, "regulator.access_approved", organisation=organisation,
        request_id=str(access_request.id), sectors=list(sectors),
    )
    return access_request


@transaction.atomic
def reject_regulator_request(request, access_request, reason):
    access_request = RegulatorAccessRequest.objects.select_for_update().get(pk=access_request.pk)
    if access_request.status != RegulatorAccessRequest.Status.PENDING:
        raise ConflictError("This request has already been decided.", code="regulator_request_decided")
    access_request.status = RegulatorAccessRequest.Status.REJECTED
    access_request.rejection_reason = reason
    access_request.decided_by = request.user
    access_request.decided_at = timezone.now()
    access_request.save(update_fields=["status", "rejection_reason", "decided_by", "decided_at", "updated_at"])
    record_event(request, "regulator.access_rejected", request_id=str(access_request.id))
    return access_request
