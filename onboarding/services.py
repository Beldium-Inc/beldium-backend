from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from decimal import Decimal
import re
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
    ADMIN_ROLES,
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
    membership = active_membership_in_sector(user, sector)
    if membership:
        organisation = membership.organisation
        same_company = name.strip().casefold() == organisation.name.strip().casefold()
        registration_matches = not registration_number or registration_number.strip() == organisation.registration_number
        if not same_company or not registration_matches:
            raise ConflictError(
                f"You already belong to {organisation.name} in this sector. A new registration cannot replace that company.",
                code="already_in_sector",
            )
        legacy = None
        if sector in {"export", "processing", "warehousing"}:
            legacy = ParticipantApplication.objects.filter(
                organisation=organisation, sector=sector, flow_version=1,
            ).first()
        if legacy:
            if membership.role not in ADMIN_ROLES:
                raise ConflictError(
                    "Only an organisation admin can migrate this legacy application.",
                    code="legacy_application_not_migratable",
                )
            if legacy.status != ParticipantApplication.Status.DRAFT:
                raise ConflictError(
                    "This legacy application has already been submitted and cannot be migrated.",
                    code="legacy_application_not_migratable",
                )
            upgrade_legacy_operator_application(legacy, user=user)
            record_event(request, "operator_application.migrated_to_step_flow", organisation=legacy.organisation, sector=sector)
            return legacy
        raise ConflictError(
            "You already have an application for this company and sector. Registration will not replace it.",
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
        flow_version=2 if sector in {"export", "processing", "warehousing"} else 1,
        participant_subtype=participant_subtype,
        company={"legalName": name, "rcNumber": registration_number} if registration_number else {"legalName": name},
        created_by=user,
    )
    record_event(request, "organisation.created", organisation=organisation, sector=sector)
    return application


@transaction.atomic
def upgrade_legacy_operator_application(application, *, user):
    """Move an admin-owned legacy draft into the step flow, retaining old answers."""
    from onboarding.operator_flow import COMMON, SECTOR_FIELDS

    if application.sector not in {"export", "processing", "warehousing"}:
        raise ConflictError("This sector does not use the operator step flow.", code="wrong_application_flow")
    if application.status != ParticipantApplication.Status.DRAFT:
        raise ConflictError("Only a draft legacy application can be migrated.", code="legacy_application_not_draft")
    if not OrganisationMembership.objects.filter(
        organisation=application.organisation, user=user, is_active=True, role__in=ADMIN_ROLES,
    ).exists():
        raise PermissionDenied("Only an organisation admin can migrate a legacy application.")
    company = application.company if isinstance(application.company, dict) else {}
    representative = application.representative if isinstance(application.representative, dict) else {}
    operations = application.operations if isinstance(application.operations, dict) else {}
    sites = application.sites if isinstance(application.sites, list) else []
    declarations = application.declarations if isinstance(application.declarations, dict) else {}
    steps = {}
    step_one = {
        "registeredName": company.get("legalName") or company.get("registeredName") or application.organisation.name,
        "cacNumber": company.get("rcNumber") or company.get("cacNumber") or application.organisation.registration_number,
        "tin": company.get("tin") or application.organisation.tax_identifier,
        "address": company.get("address") or application.organisation.address,
        "state": company.get("state") or application.organisation.state,
        "lga": company.get("lga") or getattr(application.organisation, "lga", ""),
        "businessEmail": company.get("email") or application.organisation.email,
        "businessPhone": company.get("phone") or application.organisation.phone_number,
        "yearEstablished": company.get("yearEstablished"),
        "description": company.get("description", ""),
    }
    step_two = {
        "fullName": representative.get("fullName") or representative.get("name", ""),
        "jobTitle": representative.get("jobTitle", ""),
        "workEmail": representative.get("workEmail") or representative.get("email", ""),
        "phone": representative.get("phone", ""),
        "relationship": representative.get("relationship", ""),
        "authorised": representative.get("authorised", False),
        "signatoryDesignation": representative.get("signatoryDesignation", ""),
    }
    candidates = {
        1: step_one,
        2: step_two,
        3: operations,
        4: {**operations, "facilities": operations.get("facilities", sites)},
        5: operations,
        6: operations,
        7: {"readiness": operations.get("readiness", [])},
        8: declarations,
    }
    for number, values in candidates.items():
        allowed = set(COMMON.get(number, ())) | set(SECTOR_FIELDS[application.sector].get(number, ()))
        selected = {key: value for key, value in values.items() if key in allowed and value is not None}
        if selected:
            steps[str(number)] = selected
    steps["legacySections"] = {
        "company": company, "operations": operations, "sites": sites,
        "representative": representative, "declarations": declarations,
    }
    application.steps = steps
    application.flow_version = 2
    application.last_step = max((int(key) for key in steps if key.isdigit()), default=1)
    application.save(update_fields=["steps", "flow_version", "last_step", "updated_at"])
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


def sync_operator_equipment(application, rows):
    """Persist step 5 equipment as rows tied to a facility ID."""
    from uuid import UUID
    from onboarding.models import ParticipantEquipment

    active_ids = set()
    for row in rows:
        equipment_id = UUID(row["id"])
        defaults = {
            "facility_id": row["facilityId"],
            "name": row["name"],
            "equipment_type": row["equipmentType"],
            "quantity": row.get("quantity", 1),
            "details": {key: value for key, value in row.items() if key not in {"id", "facilityId", "name", "equipmentType", "quantity"}},
            "is_active": True,
        }
        item, _ = ParticipantEquipment.objects.update_or_create(
            pk=equipment_id, application=application, defaults=defaults,
        )
        active_ids.add(item.pk)
    application.equipment_items.exclude(pk__in=active_ids).update(is_active=False)


@transaction.atomic
def create_operator_desk_record(application):
    """Put a version 2 submission in the existing sector desk queue."""
    from onboarding.operator_flow import READINESS_CATEGORIES

    profile = ensure_sector_profile(application.organisation)
    steps = application.steps
    facilities = _materialise_operator_facilities(application, profile)
    if application.sector == "export":
        from export import models as models, services as desk

        review, created = models.ExportApplication.objects.get_or_create(
            exporter=profile, defaults={
                "created_by": application.submitted_by, "status": models.ApplicationStatus.SUBMITTED,
                "submitted_at": application.submitted_at,
            },
        )
        if not created and review.status != models.ApplicationStatus.DRAFT:
            raise ConflictError(
                "An export desk application already exists and has entered submission or review. It was left unchanged.",
                code="desk_application_not_fresh",
            )
        if created:
            desk.initialise(review)
        else:
            review.status = models.ApplicationStatus.SUBMITTED
            review.submitted_at = application.submitted_at
            review.created_by = application.submitted_by
            review.save(update_fields=["status", "submitted_at", "created_by", "updated_at"])
        mapping = {"exporter": (1, 2, 3, 8), "product": (4,), "logistics": (5,), "customs": (6,), "quality": (7,)}
        for key, numbers in mapping.items():
            models.DomainReview.objects.filter(application=review, key=key).update(
                data={f"step{number}": _labelled_step_data(steps.get(str(number), {})) for number in numbers}
            )
        if created:
            desk.lifecycle_email(review, "submitted")
    elif application.sector == "warehousing":
        from warehousing import models as models, services as desk

        review, created = models.WarehousingApplication.objects.get_or_create(
            warehouse=profile, defaults={
                "created_by": application.submitted_by, "status": models.ApplicationStatus.SUBMITTED,
                "submitted_at": application.submitted_at,
            },
        )
        if not created and review.status != models.ApplicationStatus.DRAFT:
            raise ConflictError(
                "A warehousing desk application already exists and has entered submission or review. It was left unchanged.",
                code="desk_application_not_fresh",
            )
        if created:
            desk.initialise(review)
        else:
            review.status = models.ApplicationStatus.SUBMITTED
            review.submitted_at = application.submitted_at
            review.created_by = application.submitted_by
            review.save(update_fields=["status", "submitted_at", "created_by", "updated_at"])
        mapping = {"operator": (1, 2, 8), "storage": (3,), "facility": (4,), "equipment": (5,), "safety": (6,), "quality": (7,)}
        for key, numbers in mapping.items():
            models.DomainReview.objects.filter(application=review, key=key).update(
                data={f"step{number}": _labelled_step_data(steps.get(str(number), {})) for number in numbers}
            )
        if created:
            desk.lifecycle_email(review, "submitted")
    elif application.sector == "processing":
        from processing import models as models

        identity = steps.get("1", {})
        services = steps.get("3", {})
        review = models.ProcessingApplication.objects.filter(processor=profile).order_by("-created_at").first()
        created = review is None
        if review and (
            review.stage != models.ApplicationStage.NEW or review.decision or review.submitted_on is not None
        ):
            raise ConflictError(
                "A processing desk application already exists and has entered review or decision. It was left unchanged.",
                code="desk_application_not_fresh",
            )
        processing_type = _processing_type_from_steps(services, profile.processing_type)
        values = dict(
            processor=profile, organisation=application.organisation,
            created_by=application.submitted_by, company=application.organisation.name,
            rc_number=application.organisation.registration_number,
            tin=application.organisation.tax_identifier,
            processing_type=processing_type,
            state=identity.get("state", ""), lga=identity.get("lga", ""),
            contact_name=steps.get("2", {}).get("fullName", ""),
            contact_email=steps.get("2", {}).get("workEmail", ""),
            contact_phone=steps.get("2", {}).get("phone", ""),
            capacity=f"{services.get('monthlyCapacityKg', '')} kg/month",
            submitted_on=application.submitted_at.date(),
        )
        if created:
            review = models.ProcessingApplication.objects.create(**values)
        else:
            for field, value in values.items():
                setattr(review, field, value)
            review.save(update_fields=list(values) + ["updated_at"])
        mapping = {"corporate": (1, 2, 8), "operational": (3,), "facility": (4,), "equipment": (5,), "regulatory": (6,), "quality": (7,)}
        for key in models.SectionKey.values:
            numbers = mapping.get(key, ())
            section, section_created = models.ApplicationSection.objects.get_or_create(
                application=review, key=key,
                defaults={"fields": [entry for number in numbers for entry in _labelled_step_data(steps.get(str(number), {}))]},
            )
            if not section_created:
                section.fields = [entry for number in numbers for entry in _labelled_step_data(steps.get(str(number), {}))]
                section.save(update_fields=["fields", "updated_at"])
    copied = {}
    for document in application.documents.order_by("title", "version"):
        if application.sector == "export":
            export_domain = {
                "corporate_registration": models.Domain.EXPORTER,
                "mineral_sourcing": models.Domain.EXPORTER,
                "quality_control": models.Domain.QUALITY,
                "logistics_custody": models.Domain.LOGISTICS,
                "governance": models.Domain.EXPORTER,
            }
            category = next((item for item in READINESS_CATEGORIES["export"] if item[0] == document.title), None)
            prior = models.ExportDocument.objects.filter(application=review, document_type=document.title).order_by("-version").first()
            if prior and prior.is_current:
                prior.is_current = False
                prior.save(update_fields=["is_current"])
            copy = models.ExportDocument.objects.create(
                application=review, domain=export_domain.get(category[2] if category else "", models.Domain.EXPORTER),
                document_type=document.title, title=document.title,
                file=document.file.name, original_name=document.original_name,
                version=(prior.version + 1 if prior else document.version), is_current=document.is_current,
                uploaded_by=document.uploaded_by or application.submitted_by,
            )
        elif application.sector == "warehousing":
            warehouse_domain = {
                "organisation": models.Domain.OPERATOR,
                "facility": models.Domain.FACILITY,
                "safety": models.Domain.SAFETY,
                "environmental": models.Domain.SAFETY,
                "security": models.Domain.SAFETY,
                "equipment": models.Domain.EQUIPMENT,
                "authorisations": models.Domain.OPERATOR,
                "insurance_custody": models.Domain.OPERATOR,
            }
            category = next((item for item in READINESS_CATEGORIES["warehousing"] if item[0] == document.title), None)
            scope = category[3] if category else "organisation"
            facility = facilities.get(document.facility_id)
            prior = models.WarehousingDocument.objects.filter(
                application=review, document_type=document.title, facility=facility,
            ).order_by("-version").first()
            if prior and prior.is_current:
                prior.is_current = False
                prior.save(update_fields=["is_current"])
            copy = models.WarehousingDocument.objects.create(
                application=review, domain=warehouse_domain.get(category[2] if category else scope, models.Domain.OPERATOR),
                facility=facility,
                document_type=document.title, title=document.title,
                file=document.file.name, original_name=document.original_name,
                version=(prior.version + 1 if prior else document.version), is_current=document.is_current,
                uploaded_by=document.uploaded_by or application.submitted_by,
            )
        else:
            category = next((item for item in READINESS_CATEGORIES["processing"] if item[0] == document.title), None)
            section_by_group = {
                "corporate_registration": models.SectionKey.CORPORATE,
                "processing_authorisations": models.SectionKey.REGULATORY,
                "facility_documentation": models.SectionKey.FACILITY,
                "equipment_capability": models.SectionKey.EQUIPMENT,
                "environmental_controls": models.SectionKey.ENVIRONMENTAL,
                "occupational_health_safety": models.SectionKey.HEALTH_SAFETY,
                "quality_process_controls": models.SectionKey.QUALITY,
                "material_traceability": models.SectionKey.OPERATIONAL,
            }
            facility = facilities.get(document.facility_id)
            prior = models.ProcessingDocument.objects.filter(
                application=review, name=document.title, facility=facility,
            ).order_by("-version").first()
            if prior and prior.is_current:
                prior.is_current = False
                prior.save(update_fields=["is_current"])
            copy = models.ProcessingDocument.objects.create(
                application=review, processor=profile, facility=facilities.get(document.facility_id),
                section=section_by_group.get(category[2] if category else "", models.SectionKey.CORPORATE),
                name=document.title, file=document.file.name,
                version=(prior.version + 1 if prior else document.version), is_current=document.is_current,
                previous_version=prior or copied.get(document.previous_version_id),
                uploaded_by=document.uploaded_by or application.submitted_by,
            )
        copied[document.pk] = copy
    return review


def _labelled_step_data(data):
    if not isinstance(data, dict):
        return []
    entries = []
    for key, value in data.items():
        if key == "id":
            continue
        label = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(key)).replace("_", " ").strip().capitalize()
        entries.append({"label": label, "value": value})
    return entries


def _processing_type_from_steps(services, fallback=""):
    from processing.models import ProcessingType

    methods = services.get("methods", []) if isinstance(services, dict) else []
    primary = services.get("primaryMethod") if isinstance(services, dict) else None
    if isinstance(primary, str):
        methods = [primary, *methods] if isinstance(methods, list) else [primary]
    aliases = {
        "crushing": ProcessingType.CRUSHING_MILLING,
        "milling": ProcessingType.CRUSHING_MILLING,
        "crushing_milling": ProcessingType.CRUSHING_MILLING,
        "refining": ProcessingType.CHEMICAL_REFINING,
        "chemical_refining": ProcessingType.CHEMICAL_REFINING,
        "smelting": ProcessingType.SMELTING,
        "sorting": ProcessingType.SORTING_BALING,
        "baling": ProcessingType.SORTING_BALING,
        "sorting_baling": ProcessingType.SORTING_BALING,
    }
    for method in methods if isinstance(methods, list) else []:
        if isinstance(method, str):
            value = method.strip().lower().replace(" ", "_")
            if value in ProcessingType.values:
                return value
            if value in aliases:
                return aliases[value]
    return fallback


def _materialise_operator_facilities(application, profile):
    """Create stable sector-register Facility rows using the step 4 UUIDs."""
    rows = application.steps.get("4", {}).get("facilities", [])
    if application.sector not in {"processing", "warehousing"}:
        return {}
    from uuid import UUID

    result = {}
    if application.sector == "processing":
        from processing.models import Facility

        parent_field = "processor"
        manager = Facility.objects
    else:
        from warehousing.models import Facility

        parent_field = "warehouse"
        manager = Facility.objects
    for row in rows:
        facility_id = UUID(row["id"])
        parent = manager.filter(pk=facility_id).first()
        if parent is not None and getattr(parent, f"{parent_field}_id") != profile.pk:
            raise ConflictError("A facility ID belongs to another company.", code="facility_mismatch")
        common = {
            "name": row["name"], "address": row["address"], "state": row["state"],
            "lga": row["lga"], "minerals": row.get("minerals", []), "methods": row.get("methods", []),
        }
        if application.sector == "processing":
            defaults = {
                **common, "capacity": f"{row['capacity']} {row['capacityUnit']}",
                "facility_type": row.get("facilityType", ""),
                "storage_condition": row.get("storageCondition", ""),
            }
        else:
            defaults = {
                **common, "facility_type": row["facilityType"],
                "storage_condition": row["storageCondition"], "capacity": Decimal(str(row["capacity"])),
                "capacity_unit": row["capacityUnit"],
            }
        facility, _ = manager.update_or_create(pk=facility_id, defaults={parent_field: profile, **defaults})
        result[str(facility.pk)] = facility
    return result


def operator_desk_state(application):
    """Expose the desk's live lifecycle without rewriting submitted evidence."""
    if application.flow_version != 2 or application.status == ParticipantApplication.Status.DRAFT:
        return application.status, None
    if hasattr(application, f"_{application.sector}_desk_status"):
        state = getattr(application, f"_{application.sector}_desk_status", None) or ""
        desk_id = getattr(application, f"_{application.sector}_desk_id", None)
        if application.sector == "processing" and state == "decided":
            state = getattr(application, "_processing_desk_decision", None) or state
    elif application.sector == "export":
        from export.models import ExportApplication

        review = ExportApplication.objects.filter(exporter__organisation=application.organisation).first()
        state = review.status if review else ""
        desk_id = review.pk if review else None
    elif application.sector == "warehousing":
        from warehousing.models import WarehousingApplication

        review = WarehousingApplication.objects.filter(warehouse__organisation=application.organisation).first()
        state = review.status if review else ""
        desk_id = review.pk if review else None
    elif application.sector == "processing":
        from processing.models import ProcessingApplication

        review = ProcessingApplication.objects.filter(organisation=application.organisation).order_by("-created_at").first()
        state = review.stage if review else ""
        if review and state == "decided":
            state = review.decision or state
        desk_id = review.pk if review else None
    else:
        return application.status, None
    status_map = {
        "under_review": ParticipantApplication.Status.UNDER_REVIEW,
        "in_review": ParticipantApplication.Status.UNDER_REVIEW,
        "awaiting_information": ParticipantApplication.Status.INFORMATION_REQUESTED,
        "awaiting_info": ParticipantApplication.Status.INFORMATION_REQUESTED,
        "approved": ParticipantApplication.Status.VERIFIED,
        "verified": ParticipantApplication.Status.VERIFIED,
        "conditionally_approved": ParticipantApplication.Status.CONDITIONALLY_ELIGIBLE,
        "conditional_approval": ParticipantApplication.Status.CONDITIONALLY_ELIGIBLE,
        "conditionally_eligible": ParticipantApplication.Status.CONDITIONALLY_ELIGIBLE,
        "rejected": ParticipantApplication.Status.REJECTED,
        "restricted": ParticipantApplication.Status.RESTRICTED,
        "inspection": ParticipantApplication.Status.UNDER_REVIEW,
        "resubmitted": ParticipantApplication.Status.RESUBMITTED,
        "verification_completed": ParticipantApplication.Status.VERIFICATION_COMPLETED,
        "decided": ParticipantApplication.Status.DECISION_RECORDED,
    }
    return status_map.get(state, application.status), desk_id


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
