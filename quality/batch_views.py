"""The T-01 batch endpoints, stages S01 to S10.

Every action has a guard function that checks the role, the organisation
and the stage, and raises when the caller may not act. The endpoint calls
its guard first, and the batch detail runs every guard to tell each screen
which buttons to show (my_actions), so the screen and the server can never
disagree. Every stage change goes through quality.workflow.sync.
"""
import hashlib

from django.db.models import Q
from django.utils import timezone
from rest_framework import mixins, status
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from common.exceptions import AppError, ConflictError, ResourceNotFoundError
from common.files import serve_stored_file
from mining.models import MineSite
from organisations.models import Organisation, OrganisationMembership, OrganisationType
from quality import batch_serializers as bs
from quality import ids, permissions, rules, services, workflow
from quality import models as m
from quality.views import AtomicViewSet, _notify_users

S = m.BatchStage
INTERNAL_READERS = {"QC", "CEO", "TL", "ADM"}
HIDDEN = "Hidden from laboratory"


def _refuse(message="You do not have permission to perform this action.", code="permission_denied"):
    raise AppError(message, code=code, status_code=403)


def _conflict(message, code="conflict"):
    raise ConflictError(message, code=code)


def _require(user, record_type, *actions):
    if not any(permissions.can(user, record_type, act) for act in actions):
        _refuse()


def _in_orgs(user, organisation_id, *codes):
    return organisation_id is not None and organisation_id in permissions.organisations_for(user, *codes)


def _not_failed(batch):
    if batch.stage == S.FAILED:
        _conflict("The batch has FAILED. FAIL is final.", "batch_failed")


def _at(batch, *stages):
    _not_failed(batch)
    if batch.stage not in stages:
        _conflict(f"This step is not open at stage {batch.stage}.", "wrong_stage")


def _no_open_hold(batch):
    if workflow.open_holds(batch).exists():
        _conflict("The batch is on HOLD. Q&C must release the HOLD first.", "batch_on_hold")


def _file_hash(upload):
    digest = hashlib.sha256()
    for chunk in upload.chunks():
        digest.update(chunk)
    upload.seek(0)
    return digest.hexdigest()


def _organisation(pk):
    organisation = Organisation.objects.filter(pk=pk).first()
    if organisation is None:
        raise ResourceNotFoundError("Organisation not found.")
    return organisation


def _hide_names(user):
    """Decision 10, for a viewer whose only seat on the batch is the laboratory."""
    codes = permissions.role_codes(user)
    if codes & (INTERNAL_READERS | {"SUP", "SMP", "INS", "LOG"}) or "LAB" not in codes:
        return False
    try:
        return not rules.get("laboratory_sees_party_names")
    except (rules.RuleNotSet, KeyError):
        return True


# --- scope --------------------------------------------------------------------


def batch_scope(user):
    """Batches the caller may see. Internal readers see every batch; a
    partner sees only batches its organisation is named on."""
    qs = m.Batch.objects.select_related("supplier_organisation", "mine_site", "buyer_spec")
    codes = permissions.role_codes(user)
    if codes & INTERNAL_READERS:
        return qs
    query = Q(pk__in=[])
    orgs = permissions.organisations_for
    if "SUP" in codes:
        query |= Q(supplier_organisation_id__in=orgs(user, "SUP"))
    if "INS" in codes:
        query |= Q(assignments__kind=m.FieldAssignmentKind.SITE_INSPECTION, assignments__organisation_id__in=orgs(user, "INS"))
    if "SMP" in codes:
        query |= Q(assignments__kind=m.FieldAssignmentKind.SAMPLING, assignments__organisation_id__in=orgs(user, "SMP"))
    if "LAB" in codes:
        query |= Q(test_request__laboratory_id__in=orgs(user, "LAB"))
    if "LOG" in codes:
        log_orgs = orgs(user, "LOG")
        query |= Q(custody_transfers__to_organisation_id__in=log_orgs) | Q(custody_transfers__from_organisation_id__in=log_orgs)
    return qs.filter(query).distinct()


# --- guards: each raises when the caller may not take the step now ---------------


def guard_assign_site_inspection(batch, user):
    _require(user, "batch_declaration", "approve")
    _at(batch, S.S01_DECLARED)
    if batch.assignments.filter(kind=m.FieldAssignmentKind.SITE_INSPECTION).exists():
        _conflict("An inspector is already assigned.", "already_assigned")


def guard_assign_sampling(batch, user):
    _require(user, "sampling_record", "approve")
    _at(batch, S.S02_SITE_VERIFIED)
    if batch.assignments.filter(kind=m.FieldAssignmentKind.SAMPLING).exists():
        _conflict("A sampler is already assigned.", "already_assigned")


def guard_site_inspection(batch, user):
    _require(user, "site_inspection_report", "create")
    assignment = batch.assignments.filter(kind=m.FieldAssignmentKind.SITE_INSPECTION).first()
    if assignment is None or not _in_orgs(user, assignment.organisation_id, "INS"):
        _refuse("Only the assigned inspector may report on this site.")
    _at(batch, S.S01_DECLARED)
    if batch.site_inspections.exists():
        _conflict("The site inspection report is already in.", "already_submitted")
    return assignment


def guard_sampling_record(batch, user):
    _require(user, "sampling_record", "create")
    assignment = batch.assignments.filter(kind=m.FieldAssignmentKind.SAMPLING).first()
    if assignment is None or not _in_orgs(user, assignment.organisation_id, "SMP"):
        _refuse("Only the assigned sampler may sample this batch.")
    _at(batch, S.S03_SAMPLING_ASSIGNED)
    _no_open_hold(batch)
    if batch.sampling_records.exists():
        _conflict("The sampling record is already in.", "already_submitted")
    return assignment


def guard_test_request(batch, user):
    _require(user, "test_request", "create")
    _at(batch, S.S03_SAMPLING_ASSIGNED, S.S04_SAMPLED, S.S05_IN_CUSTODY)
    if hasattr(batch, "test_request"):
        _conflict("A test request already exists for this batch.", "already_requested")


def guard_handover(batch, user):
    _require(user, "chain_of_custody", "create")
    _at(batch, S.S04_SAMPLED, S.S05_IN_CUSTODY)
    holder = workflow.current_holder(batch)
    if holder is None or not _in_orgs(user, holder.pk, "SMP", "LOG"):
        _refuse("Only the organisation holding the sample may hand it over.")
    if hasattr(batch, "test_request") and holder.pk == batch.test_request.laboratory_id:
        _conflict("The sample is already at the laboratory.", "already_at_laboratory")
    if workflow.pending_transfer(batch):
        _conflict("A handover is waiting for the receiver to confirm.", "handover_pending")
    return holder


def guard_confirm_handover(batch, user):
    _require(user, "chain_of_custody", "create")
    _at(batch, S.S04_SAMPLED, S.S05_IN_CUSTODY)
    transfer = workflow.pending_transfer(batch)
    if transfer is None:
        _conflict("No handover is waiting to be confirmed.", "no_pending_handover")
    if not _in_orgs(user, transfer.to_organisation_id, "LOG", "LAB"):
        _refuse("Only the receiving organisation may confirm this handover.")
    if transfer.given_by_id == user.pk:
        _refuse("The giver cannot also confirm as the receiver.", "same_person")
    return transfer


def guard_lab_receipt(batch, user):
    _require(user, "chain_of_custody", "create")
    request = getattr(batch, "test_request", None)
    if request is None or not _in_orgs(user, request.laboratory_id, "LAB"):
        _refuse("Only the laboratory named on the test request may receive this sample.")
    _at(batch, S.S05_IN_CUSTODY)
    if hasattr(batch, "lab_receipt"):
        _conflict("The sample is already received.", "already_received")
    holder = workflow.current_holder(batch)
    if holder is None or holder.pk != request.laboratory_id:
        _conflict("The sample has not been handed over to this laboratory yet.", "not_handed_over")


def guard_assay_report(batch, user):
    _require(user, "assay_report", "create")
    request = getattr(batch, "test_request", None)
    if request is None or not _in_orgs(user, request.laboratory_id, "LAB"):
        _refuse("Only the laboratory named on the test request may report results.")
    _at(batch, S.S06_RECEIVED, S.S07_ASSAYED)
    if workflow.latest_decision(batch) is not None:
        _conflict("A quality decision is recorded. The assay report can no longer change.", "decision_recorded")


def guard_decision(batch, user):
    _require(user, "quality_decision", "create")
    _at(batch, S.S07_ASSAYED)
    _no_open_hold(batch)
    latest = workflow.latest_decision(batch)
    if latest is not None and latest.outcome != m.DecisionOutcome.BORDERLINE:
        _conflict("A quality decision is already recorded.", "already_decided")
    return latest


def guard_raise_hold(batch, user):
    _require(user, "quality_decision", "create")
    _not_failed(batch)
    if batch.stage == S.S10_CERTIFIED:
        _conflict("The certificate is issued.", "already_certified")


def guard_release_hold(batch, user):
    _require(user, "quality_decision", "create")
    _not_failed(batch)
    if not workflow.open_holds(batch).exists():
        _conflict("There is no open HOLD.", "no_open_hold")


def guard_evidence_upload(batch, user):
    _require(user, "evidence_package", "approve")
    _at(batch, S.S08_DECIDED_PASS)


def guard_evidence_review(batch, user):
    _require(user, "evidence_package", "approve")
    _at(batch, S.S08_DECIDED_PASS)


def guard_evidence_sign_off(batch, user):
    _require(user, "evidence_package", "approve")
    _at(batch, S.S08_DECIDED_PASS)
    _no_open_hold(batch)


def guard_certificate(batch, user):
    _require(user, "verification_certificate", "create")
    _at(batch, S.S09_EVIDENCE_COMPLETE)
    _no_open_hold(batch)


def guard_advance(batch, user):
    """Q&C moves a batch on when its gates are met but no step moved it,
    for example after the second approver approved a declaration."""
    _require(user, "batch_declaration", "approve")
    _not_failed(batch)
    _no_open_hold(batch)
    if batch.stage == S.S10_CERTIFIED:
        _conflict("The certificate is issued.", "already_certified")
    target = workflow.ORDER[workflow.ORDER.index(batch.stage) + 1]
    blockers = workflow.gate_blockers(batch, target)
    if blockers:
        raise ConflictError("The next gate is not met.", code="gate_not_met", details={"next_stage": target, "reasons": blockers})


GUARDS = {
    "advance": guard_advance,
    "assign_site_inspection": guard_assign_site_inspection,
    "assign_sampling": guard_assign_sampling,
    "submit_site_inspection": guard_site_inspection,
    "submit_sampling_record": guard_sampling_record,
    "create_test_request": guard_test_request,
    "hand_over": guard_handover,
    "confirm_handover": guard_confirm_handover,
    "record_lab_receipt": guard_lab_receipt,
    "submit_assay_report": guard_assay_report,
    "record_decision": guard_decision,
    "raise_hold": guard_raise_hold,
    "release_hold": guard_release_hold,
    "upload_evidence": guard_evidence_upload,
    "review_evidence": guard_evidence_review,
    "sign_off_evidence": guard_evidence_sign_off,
    "issue_certificate": guard_certificate,
}


def my_actions(batch, user):
    allowed = []
    for name, guard in GUARDS.items():
        try:
            guard(batch, user)
        except (AppError, rules.RuleNotSet):
            continue
        allowed.append(name)
    return allowed


# --- output -----------------------------------------------------------------------


def _when(value):
    return value.isoformat() if value else None


def _gps(row):
    return {"latitude": str(row.latitude), "longitude": str(row.longitude),
            "device_time": _when(row.device_time), "server_time": _when(row.server_time)}


def represent(batch, user, detail=True):
    can_read = lambda record_type: permissions.can(user, record_type, "read")  # noqa: E731
    hide = _hide_names(user)
    own_people = set()
    if hide:
        own_people = set(OrganisationMembership.objects.filter(
            organisation_id__in=permissions.organisations_for(user, "LAB"), is_active=True,
        ).values_list("user_id", flat=True))

    def person(actor_id, name):
        # A laboratory sees its own people by name and nobody else (decision 10).
        return name if not hide or actor_id in own_people else HIDDEN
    holds = list(batch.holds.select_related("release").order_by("raised_at"))
    data = {
        "id": str(batch.pk),
        "reference": batch.reference,
        "stage": batch.stage,
        "stage_label": S(batch.stage).label,
        "on_hold": any(not hasattr(hold, "release") for hold in holds),
        "mineral_code": batch.mineral_code,
        "my_actions": my_actions(batch, user),
        "names_hidden": hide,
    }
    if can_read("batch_declaration"):
        data["declaration"] = {
            "supplier_organisation_id": None if hide else str(batch.supplier_organisation_id),
            "supplier_name": HIDDEN if hide else batch.supplier_organisation.name,
            "mine_site": HIDDEN if hide else batch.mine_site.name,
            "declared_quantity_kg": str(batch.declared_quantity_kg),
            "declared_grade": batch.declared_grade,
            "buyer_spec_id": str(batch.buyer_spec_id),
            "buyer_name": HIDDEN if hide else (batch.buyer_spec.buyer_org or ""),
            "declared_by": batch.declared_by_name,
            "on_behalf": batch.on_behalf,
            "declaration_approved": workflow.declaration_approved(batch),
            "declared_at": _when(batch.created_at),
        }
    if not detail:
        return data
    data["stage_history"] = [
        {"from": row.from_stage, "to": row.to_stage, "by": person(row.actor_id, row.actor_name), "at": _when(row.occurred_at),
         "reason": row.reason, "rule_version": row.rule_version}
        for row in batch.stage_changes.order_by("occurred_at")
    ]
    data["holds"] = [
        {"id": str(hold.pk), "reason": hold.reason, "reason_label": m.HoldReason(hold.reason).label,
         "detail": hold.detail, "raised_by": person(hold.raised_by_id, hold.raised_by_name), "raised_at": _when(hold.raised_at),
         "deadline": _when(hold.deadline), "deadline_set": hold.deadline is not None,
         "rule_version": hold.rule_version,
         "released": hasattr(hold, "release"),
         "released_by": hold.release.released_by_name if hasattr(hold, "release") else None,
         "release_reason": hold.release.reason if hasattr(hold, "release") else None}
        for hold in holds
    ] if can_read("quality_decision") else []
    data["assignments"] = [
        {"id": str(row.pk), "kind": row.kind, "reference": row.reference,
         "organisation": row.organisation.name, "organisation_id": str(row.organisation_id),
         "assigned_at": _when(row.assigned_at)}
        for row in batch.assignments.select_related("organisation")
    ] if (can_read("site_inspection_report") or can_read("sampling_record")) and not hide else []
    if can_read("site_inspection_report") and not hide:
        data["site_inspections"] = [
            {"id": str(row.pk), "inspector": row.inspector_name, **_gps(row),
             "distance_from_site_m": round(row.distance_from_site_m, 1), "findings": row.findings,
             "site_matches_declaration": row.site_matches_declaration, "rule_version": row.rule_version}
            for row in batch.site_inspections.all()
        ]
    if can_read("sampling_record"):
        record = workflow.latest_sampling_record(batch)
        data["sampling_record"] = None if record is None else {
            "id": str(record.pk), "sample_reference": record.sample_reference, "seal_number": record.seal_number,
            "sample_mass_kg": str(record.sample_mass_kg),
            **({} if hide else {"sampler": record.sampler_name, **_gps(record),
                                "distance_from_site_m": round(record.distance_from_site_m, 1),
                                "no_conflict_of_interest": record.no_conflict_of_interest, "notes": record.notes}),
            "rule_version": record.rule_version,
        }
    if can_read("chain_of_custody"):
        holder = workflow.current_holder(batch)
        data["custody"] = {
            "seal_number": batch.custody_header.seal_number if hasattr(batch, "custody_header") else None,
            "holder": None if holder is None else (HIDDEN if hide and holder.organisation_type != OrganisationType.LABORATORY else holder.name),
            "transfers": [
                {"id": str(row.pk), "sequence": row.sequence,
                 "from": HIDDEN if hide else row.from_organisation.name,
                 "to": HIDDEN if hide and row.to_organisation.organisation_type != OrganisationType.LABORATORY else row.to_organisation.name,
                 "given_by": person(row.given_by_id, row.given_by_name), "seal_number": row.seal_number,
                 "seal_intact": row.seal_intact, **({} if hide else _gps(row)),
                 "confirmed": hasattr(row, "confirmation"),
                 "received_by": person(row.confirmation.received_by_id, row.confirmation.received_by_name) if hasattr(row, "confirmation") else None,
                 "received_seal_number": row.confirmation.seal_number if hasattr(row, "confirmation") else None,
                 "received_seal_intact": row.confirmation.seal_intact if hasattr(row, "confirmation") else None}
                for row in batch.custody_transfers.select_related("from_organisation", "to_organisation").order_by("sequence")
            ],
            "lab_receipt": None if not hasattr(batch, "lab_receipt") else {
                "received_by": batch.lab_receipt.received_by_name, "seal_number": batch.lab_receipt.seal_number,
                "seal_intact": batch.lab_receipt.seal_intact, "condition_note": batch.lab_receipt.condition_note,
                "received_at": _when(batch.lab_receipt.received_at),
            },
        }
    if can_read("test_request") and hasattr(batch, "test_request"):
        request = batch.test_request
        data["test_request"] = {
            "reference": request.reference, "laboratory": request.laboratory.name,
            "laboratory_id": str(request.laboratory_id), "methods": request.methods, "limits": request.limits,
            "requested_at": _when(request.requested_at),
        }
    if can_read("assay_report"):
        data["assay_reports"] = [
            {"id": str(row.pk), "seal_number": row.seal_number, "results": row.results, "file_sha256": row.file_sha256,
             "submitted_by": row.submitted_by_name, "submitted_at": _when(row.submitted_at),
             "superseded": hasattr(row, "superseded_by"), "rule_version": row.rule_version}
            for row in batch.assay_reports.order_by("submitted_at")
        ]
    if can_read("quality_decision"):
        data["decisions"] = [
            {"id": str(row.pk), "outcome": row.outcome, "parameters": row.parameters, "note": row.note,
             "decided_by": row.decided_by_name, "decided_at": _when(row.decided_at),
             "superseded": hasattr(row, "superseded_by"), "rule_version": row.rule_version}
            for row in batch.decisions.order_by("decided_at")
        ]
    if can_read("evidence_package"):
        try:
            status_map = workflow.evidence_status(batch)
        except rules.RuleNotSet:
            status_map = None
        data["evidence"] = {
            "checklist_set": status_map is not None,
            "items": [
                {"item_key": key, "ready": value["ready"], "why": value["why"],
                 "evidence_item_id": str(value["item"].pk) if value["item"] else None,
                 "file_sha256": value["item"].file_sha256 if value["item"] else None,
                 "on_behalf_of": value["item"].on_behalf_of.name if value["item"] and value["item"].on_behalf_of_id else None}
                for key, value in (status_map or {}).items()
            ],
            "signed_off": hasattr(batch, "evidence_sign_off"),
        }
    if can_read("verification_certificate"):
        cert = m.Certificate.objects.filter(batch=batch).first()
        data["certificate"] = None if cert is None else {
            "id": str(cert.pk), "reference": cert.reference, "valid_until": _when(cert.valid_until),
            "seal_number": cert.seal_number, "verification_hash": cert.verification_hash,
            "rule_version": cert.rule_version, "status": cert.status,
        }
    return data


# --- the viewset --------------------------------------------------------------------


class BatchViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, AtomicViewSet):
    audit_record_type = "batch"
    http_method_names = ["get", "post", "head", "options"]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    filterset_fields = ["stage"]

    def get_queryset(self):
        return batch_scope(self.request.user)

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response([represent(batch, request.user, detail=False) for batch in page])

    def retrieve(self, request, *args, **kwargs):
        return Response(represent(self.get_object(), request.user))

    def _done(self, batch, code=status.HTTP_200_OK, **extra):
        batch.refresh_from_db()
        self.audit_detail = {"record_label": batch.reference, "batch_id": str(batch.pk), **extra}
        return Response(represent(batch, self.request.user), status=code)

    # S01 ---------------------------------------------------------------------

    def create(self, request, *args, **kwargs):
        user = request.user
        body = bs.DeclareBatchInput(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        on_behalf = "supplier_organisation_id" in data
        if on_behalf:
            # A Beldium person declaring for a supplier (decision 3).
            _require(user, "batch_declaration", "approve")
            supplier = _organisation(data["supplier_organisation_id"])
        else:
            _require(user, "batch_declaration", "create")
            orgs = permissions.organisations_for(user, "SUP")
            if len(orgs) != 1:
                _refuse("Declare from the one supplier organisation you belong to.")
            supplier = _organisation(next(iter(orgs)))
        if supplier.organisation_type != OrganisationType.MINING_COMPANY or supplier.verification_status != "verified":
            _conflict("Only a verified supplier can declare a batch.", "supplier_not_verified")
        site = MineSite.objects.filter(pk=data["mine_site_id"], organisation=supplier).first()
        if site is None:
            raise ResourceNotFoundError("Mine site not found for this supplier.")
        if site.latitude is None or site.longitude is None:
            _conflict("The mine site has no registered GPS position.", "site_has_no_gps")
        spec = m.BuyerSpec.objects.filter(pk=data["buyer_spec_id"]).first()
        if spec is None:
            raise ResourceNotFoundError("Buyer spec not found.")
        if not spec.limits:
            _conflict("The buyer spec has no limits to test against.", "spec_has_no_limits")
        if data["mineral_code"] not in rules.get("mineral_codes"):
            raise AppError("That mineral code is not in the Q&C list.", code="unknown_mineral_code")
        batch = m.Batch.objects.create(
            reference=ids.issue("batch"), supplier_organisation=supplier, mine_site=site,
            mineral_code=data["mineral_code"], declared_quantity_kg=data["declared_quantity_kg"],
            declared_grade=data["declared_grade"], buyer_spec=spec, on_behalf=on_behalf,
            declared_by_id=user.pk, declared_by_name=workflow.actor_name(user),
            rule_version=rules.current_rule_version(),
        )
        m.BatchStageChange.objects.create(
            batch=batch, from_stage="", to_stage=S.S01_DECLARED, reason="Declared",
            rule_version=batch.rule_version, **workflow.actor_fields(user, "actor"),
        )
        if on_behalf:
            m.SecondApprovalRequest.objects.create(
                batch=batch, target_type="batch_declaration", target_id=str(batch.pk), on_behalf_of=supplier,
                summary=f"Batch {batch.reference} declared for {supplier.name}",
                **workflow.actor_fields(user, "requested_by"),
            )
        return self._done(batch, status.HTTP_201_CREATED, after={"stage": S.S01_DECLARED, "on_behalf": on_behalf})

    @action(detail=True, methods=["post"])
    def advance(self, request, pk=None):
        batch = self.get_object()
        guard_advance(batch, request.user)
        moved = workflow.sync(batch, request.user, request, reason="Moved on by Q&C")
        return self._done(batch, after={"moved": moved})

    # Assignments (S01 and S02) ------------------------------------------------

    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        batch = self.get_object()
        body = bs.AssignInput(data=request.data)
        body.is_valid(raise_exception=True)
        kind = body.validated_data["kind"]
        if kind == m.FieldAssignmentKind.SITE_INSPECTION:
            guard_assign_site_inspection(batch, request.user)
            role = "INS"
        else:
            guard_assign_sampling(batch, request.user)
            role = "SMP"
        organisation = _organisation(body.validated_data["organisation_id"])
        if not permissions.organisation_holds_role(organisation, role):
            _conflict("That organisation has no one approved for this work.", "organisation_not_eligible")
        if organisation.pk == batch.supplier_organisation_id:
            _conflict("The supplier cannot inspect or sample its own batch.", "conflict_of_interest")
        m.FieldAssignment.objects.create(
            batch=batch, kind=kind, reference=ids.issue("assignment"), organisation=organisation,
            **workflow.actor_fields(request.user, "assigned_by"),
        )
        workflow.sync(batch, request.user, request, reason=f"{kind} assigned")
        return self._done(batch, after={"assigned": kind, "organisation": organisation.name})

    # S02 ---------------------------------------------------------------------

    @action(detail=True, methods=["post"], url_path="site-inspection")
    def site_inspection(self, request, pk=None):
        batch = self.get_object()
        assignment = guard_site_inspection(batch, request.user)
        body = bs.SiteInspectionInput(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        tolerance = rules.get("gps_tolerance_site_verification_m")
        distance = workflow.distance_m(data["latitude"], data["longitude"], batch.mine_site.latitude, batch.mine_site.longitude)
        m.SiteInspection.objects.create(
            batch=batch, assignment=assignment, latitude=data["latitude"], longitude=data["longitude"],
            device_time=data["device_time"], distance_from_site_m=distance, findings=data["findings"],
            site_matches_declaration=data["site_matches_declaration"], rule_version=rules.current_rule_version(),
            **workflow.actor_fields(request.user, "inspector"),
        )
        workflow.check_clock(batch, data["device_time"], request.user, request)
        if distance > tolerance:
            workflow.raise_hold(batch, m.HoldReason.SITE_GPS, f"Inspection {int(distance)} m from the registered site. The limit is {tolerance} m.", request.user, request)
        if not data["site_matches_declaration"]:
            workflow.raise_hold(batch, m.HoldReason.SITE_MISMATCH, data["findings"] or "Inspector reports the site does not match.", request.user, request)
        workflow.sync(batch, request.user, request, reason="Site inspection submitted")
        return self._done(batch)

    # S04 ---------------------------------------------------------------------

    @action(detail=True, methods=["post"], url_path="sampling-record")
    def sampling_record(self, request, pk=None):
        batch = self.get_object()
        assignment = guard_sampling_record(batch, request.user)
        body = bs.SamplingRecordInput(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        seal = data["seal_number"].strip()
        prefix = rules.get("seal_number_prefix")
        if not seal.startswith(prefix):
            raise AppError(f"A seal number starts with {prefix}.", code="seal_format")
        if m.SamplingRecord.objects.filter(seal_number=seal).exists():
            _conflict("That seal number is already used on another sample.", "seal_already_used")
        limit = rules.get("sampling_distance_limit_m")
        distance = workflow.distance_m(data["latitude"], data["longitude"], batch.mine_site.latitude, batch.mine_site.longitude)
        record = m.SamplingRecord.objects.create(
            batch=batch, assignment=assignment, sample_reference=ids.issue("sample"), seal_number=seal,
            sample_mass_kg=data["sample_mass_kg"], no_conflict_of_interest=data["no_conflict_of_interest"],
            latitude=data["latitude"], longitude=data["longitude"], device_time=data["device_time"],
            distance_from_site_m=distance, notes=data["notes"], rule_version=rules.current_rule_version(),
            **workflow.actor_fields(request.user, "sampler"),
        )
        m.CustodyHeader.objects.create(
            batch=batch, sampling_record=record, seal_number=seal, opened_by_organisation=assignment.organisation,
        )
        workflow.check_clock(batch, data["device_time"], request.user, request)
        if distance > limit:
            workflow.raise_hold(batch, m.HoldReason.SAMPLING_DISTANCE, f"Sampled {int(distance)} m from the registered site. The limit is {limit} m.", request.user, request)
        workflow.sync(batch, request.user, request, reason="Sampling record submitted")
        return self._done(batch, after={"seal_number": seal, "sample_reference": record.sample_reference})

    @action(detail=True, methods=["post"], url_path="test-request")
    def test_request(self, request, pk=None):
        batch = self.get_object()
        guard_test_request(batch, request.user)
        body = bs.TestRequestInput(data=request.data)
        body.is_valid(raise_exception=True)
        laboratory = _organisation(body.validated_data["laboratory_id"])
        if not permissions.organisation_holds_role(laboratory, "LAB"):
            _conflict("That organisation is not an approved laboratory.", "organisation_not_eligible")
        limits = list(batch.buyer_spec.limits or [])
        methods = body.validated_data["methods"] or sorted({row.get("method", "") for row in limits if row.get("method")})
        m.BatchTestRequest.objects.create(
            batch=batch, reference=ids.issue("test_request"), laboratory=laboratory, methods=methods, limits=limits,
            **workflow.actor_fields(request.user, "requested_by"),
        )
        return self._done(batch, after={"laboratory": laboratory.name})

    # S05 ---------------------------------------------------------------------

    @action(detail=True, methods=["post"])
    def handover(self, request, pk=None):
        batch = self.get_object()
        holder = guard_handover(batch, request.user)
        body = bs.HandoverInput(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        receiver = _organisation(data["to_organisation_id"])
        lab_id = batch.test_request.laboratory_id if hasattr(batch, "test_request") else None
        if receiver.pk == holder.pk:
            _conflict("The sample cannot be handed to the organisation that holds it.", "same_holder")
        if receiver.pk != lab_id and not permissions.organisation_holds_role(receiver, "LOG"):
            _conflict("Hand the sample to an approved logistics company or the laboratory on the test request.", "organisation_not_eligible")
        workflow.check_custody_gap(batch, request.user, request)
        transfer = m.CustodyTransfer.objects.create(
            batch=batch, sequence=batch.custody_transfers.count() + 1, from_organisation=holder, to_organisation=receiver,
            seal_number=data["seal_number"].strip(), seal_intact=data["seal_intact"], latitude=data["latitude"],
            longitude=data["longitude"], device_time=data["device_time"], rule_version=rules.current_rule_version(),
            **workflow.actor_fields(request.user, "given_by"),
        )
        workflow.check_clock(batch, data["device_time"], request.user, request)
        workflow.check_seal(batch, transfer.seal_number, transfer.seal_intact, f"Handover {transfer.sequence}", request.user, request)
        return self._done(batch, after={"sequence": transfer.sequence, "to": receiver.name})

    @action(detail=True, methods=["post"], url_path="confirm-handover")
    def confirm_handover(self, request, pk=None):
        batch = self.get_object()
        transfer = guard_confirm_handover(batch, request.user)
        body = bs.ConfirmHandoverInput(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        # TODO(Q&C Partner): this reads the custody GPS tolerance as the
        # largest distance between the giver's and the receiver's phones at
        # one handover. Confirm that is what the tolerance is for.
        tolerance = rules.get("gps_tolerance_custody_m")
        distance = workflow.distance_m(data["latitude"], data["longitude"], transfer.latitude, transfer.longitude)
        workflow.check_custody_gap(batch, request.user, request)
        confirmation = m.CustodyConfirmation.objects.create(
            transfer=transfer, seal_number=data["seal_number"].strip(), seal_intact=data["seal_intact"],
            latitude=data["latitude"], longitude=data["longitude"], device_time=data["device_time"],
            distance_from_giver_m=distance, rule_version=rules.current_rule_version(),
            **workflow.actor_fields(request.user, "received_by"),
        )
        workflow.check_clock(batch, data["device_time"], request.user, request)
        workflow.check_seal(batch, confirmation.seal_number, confirmation.seal_intact, f"Handover {transfer.sequence} receiver", request.user, request)
        if distance > tolerance:
            workflow.raise_hold(batch, m.HoldReason.CUSTODY_GPS, f"Giver and receiver {int(distance)} m apart. The limit is {tolerance} m.", request.user, request)
        workflow.sync(batch, request.user, request, reason=f"Handover {transfer.sequence} confirmed")
        return self._done(batch, after={"sequence": transfer.sequence})

    # S06 ---------------------------------------------------------------------

    @action(detail=True, methods=["post"], url_path="lab-receipt")
    def lab_receipt(self, request, pk=None):
        batch = self.get_object()
        guard_lab_receipt(batch, request.user)
        body = bs.LabReceiptInput(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        receipt = m.LabReceipt.objects.create(
            batch=batch, laboratory=batch.test_request.laboratory, seal_number=data["seal_number"].strip(),
            seal_intact=data["seal_intact"], condition_note=data["condition_note"],
            rule_version=rules.current_rule_version(), **workflow.actor_fields(request.user, "received_by"),
        )
        batch.refresh_from_db()
        workflow.check_seal(batch, receipt.seal_number, receipt.seal_intact, "Laboratory receipt", request.user, request)
        workflow.sync(batch, request.user, request, reason="Received at laboratory")
        return self._done(batch)

    # S07 ---------------------------------------------------------------------

    @action(detail=True, methods=["post"], url_path="assay-report")
    def assay_report(self, request, pk=None):
        batch = self.get_object()
        guard_assay_report(batch, request.user)
        body = bs.AssayReportInput(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        limits = {row.get("analyte"): row for row in batch.test_request.limits}
        given = {}
        problems = []
        for row in data["results"]:
            analyte = str(row["analyte"]).strip()
            value = workflow.to_decimal(row.get("value"))
            uncertainty = workflow.to_decimal(row.get("uncertainty"))
            if analyte not in limits:
                problems.append(f"{analyte} is not on the test request.")
            elif value is None:
                problems.append(f"{analyte} has no measured value.")
            elif uncertainty is None or uncertainty < 0:
                problems.append(f"{analyte} has no measurement uncertainty.")
            given[analyte] = {
                "analyte": analyte, "method": str(row.get("method") or limits.get(analyte, {}).get("method", "")),
                "value": str(value) if value is not None else "", "unit": str(row.get("unit") or limits.get(analyte, {}).get("unit", "")),
                "uncertainty": str(uncertainty) if uncertainty is not None else "",
            }
        problems += [f"{analyte} is missing." for analyte in limits if analyte not in given]
        if problems:
            raise AppError(" ".join(problems), code="assay_results_incomplete")
        previous = workflow.latest_assay_report(batch)
        report = m.AssayReport.objects.create(
            batch=batch, supersedes=previous, laboratory=batch.test_request.laboratory,
            seal_number=data["seal_number"].strip(), results=list(given.values()), file=data["file"],
            file_sha256=_file_hash(data["file"]), rule_version=rules.current_rule_version(),
            **workflow.actor_fields(request.user, "submitted_by"),
        )
        workflow.check_seal(batch, report.seal_number, True, "Assay report", request.user, request)
        workflow.sync(batch, request.user, request, reason="Assay report submitted")
        return self._done(batch, after={"assay_report": str(report.pk), "file_sha256": report.file_sha256})

    # S08 ---------------------------------------------------------------------

    @action(detail=True, methods=["post"])
    def decision(self, request, pk=None):
        batch = self.get_object()
        previous = guard_decision(batch, request.user)
        body = bs.DecisionInput(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        report = workflow.latest_assay_report(batch)
        limits = {row.get("analyte"): row for row in batch.test_request.limits}
        chosen = {row["analyte"]: row["outcome"] for row in data["parameters"]}
        missing = [analyte for analyte in limits if analyte not in chosen]
        extra = [analyte for analyte in chosen if analyte not in limits]
        if missing or extra:
            raise AppError("Give one outcome for every parameter on the test request, and no others.",
                           code="decision_parameters_mismatch", details={"missing": missing, "unexpected": extra})
        # The BORDERLINE rule is a setting with an entry per parameter. Until
        # Q&C gives it, no decision can be recorded. The rule text is stored
        # with the decision; no comparison logic is built on it.
        # TODO(Q&C Partner): send the BORDERLINE rule per parameter. Once its
        # form is known, the system can work out BORDERLINE itself.
        borderline = rules.get("borderline_rule")
        unruled = [analyte for analyte in limits if not isinstance(borderline, dict) or analyte not in borderline]
        if unruled:
            raise rules.RuleNotSet(
                "The BORDERLINE rule does not cover every parameter yet. A Q&C setting is missing.",
                details={"setting_key": "borderline_rule", "parameters": unruled},
            )
        results = {row["analyte"]: row for row in report.results}
        parameters = []
        for analyte, limit in limits.items():
            measured = results[analyte]
            within = services.limit_verdict(limit, measured["value"]) == "pass"
            outcome = chosen[analyte]
            if outcome == m.DecisionOutcome.PASS and not within:
                raise AppError(f"{analyte} is outside the specification and cannot be PASS.", code="pass_outside_spec")
            parameters.append({
                "analyte": analyte, "value": measured["value"], "uncertainty": measured["uncertainty"],
                "unit": measured["unit"], "limit": {"min": limit.get("min", ""), "max": limit.get("max", "")},
                "within_limits": within, "outcome": outcome, "borderline_rule": borderline[analyte],
            })
        outcomes = {row["outcome"] for row in parameters}
        overall = (m.DecisionOutcome.FAIL if m.DecisionOutcome.FAIL in outcomes
                   else m.DecisionOutcome.BORDERLINE if m.DecisionOutcome.BORDERLINE in outcomes
                   else m.DecisionOutcome.PASS)
        decision = m.QualityDecision.objects.create(
            batch=batch, supersedes=previous, assay_report=report, outcome=overall, parameters=parameters,
            note=data["note"], rule_version=rules.current_rule_version(), **workflow.actor_fields(request.user, "decided_by"),
        )
        if overall == m.DecisionOutcome.BORDERLINE:
            # BORDERLINE always goes to HOLD.
            workflow.raise_hold(batch, m.HoldReason.BORDERLINE, ", ".join(r["analyte"] for r in parameters if r["outcome"] == "BORDERLINE"), request.user, request)
        elif overall == m.DecisionOutcome.FAIL:
            workflow.fail(batch, request.user, "Quality decision FAIL", request)
            failed = [row["analyte"] for row in parameters if row["outcome"] == m.DecisionOutcome.FAIL]
            # TODO(Q&C Partner): the severity of an NCR raised by a FAIL is not
            # given. Major is used until Q&C says otherwise.
            nc = m.QualityNonConformity.objects.create(
                title=f"FAIL on batch {batch.reference}", against=batch.supplier_organisation.name,
                severity=m.NCSeverity.MAJOR, detail=f"Parameters that failed: {', '.join(failed)}.",
                raised_by=workflow.actor_name(request.user), raised_by_user=request.user, batch=batch,
            )
            supplier_users = [row.user for row in OrganisationMembership.objects.filter(
                organisation=batch.supplier_organisation, is_active=True).select_related("user")]
            _notify_users(supplier_users, "Batch FAIL", f"{batch.reference} did not pass. This decision is final.",
                          "batch_failed", non_conformity=nc)
        else:
            workflow.sync(batch, request.user, request, reason="Quality decision PASS")
        return self._done(batch, after={"outcome": overall, "rule_version": decision.rule_version})

    # HOLD --------------------------------------------------------------------------

    @action(detail=True, methods=["post"])
    def holds(self, request, pk=None):
        batch = self.get_object()
        guard_raise_hold(batch, request.user)
        body = bs.RaiseHoldInput(data=request.data)
        body.is_valid(raise_exception=True)
        workflow.raise_hold(batch, m.HoldReason.MANUAL, body.validated_data["detail"], request.user, request)
        return self._done(batch)

    @action(detail=True, methods=["post"], url_path=r"holds/(?P<hold_id>[^/.]+)/release")
    def release_hold(self, request, pk=None, hold_id=None):
        batch = self.get_object()
        guard_release_hold(batch, request.user)
        body = bs.ReasonInput(data=request.data)
        body.is_valid(raise_exception=True)
        hold = batch.holds.filter(pk=hold_id).first() if _is_uuid(hold_id) else None
        if hold is None:
            raise ResourceNotFoundError("HOLD not found on this batch.")
        workflow.release_hold(hold, request.user, body.validated_data["reason"], request)
        return self._done(batch)

    # S09 ---------------------------------------------------------------------

    @action(detail=True, methods=["post"])
    def evidence(self, request, pk=None):
        batch = self.get_object()
        guard_evidence_upload(batch, request.user)
        body = bs.EvidenceUploadInput(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        if data["item_key"] not in rules.get("evidence_package_items"):
            raise AppError("That is not one of the 12 evidence package items.", code="unknown_evidence_item")
        on_behalf_of = _organisation(data["on_behalf_of_id"]) if data.get("on_behalf_of_id") else None
        previous = batch.evidence_items.filter(item_key=data["item_key"], superseded_by__isnull=True).first()
        item = m.EvidenceItem.objects.create(
            batch=batch, item_key=data["item_key"], supersedes=previous, file=data["file"],
            file_sha256=_file_hash(data["file"]), original_name=data["file"].name[:255], on_behalf_of=on_behalf_of,
            **workflow.actor_fields(request.user, "uploaded_by"),
        )
        if on_behalf_of is not None:
            m.SecondApprovalRequest.objects.create(
                batch=batch, target_type="evidence_item", target_id=str(item.pk), on_behalf_of=on_behalf_of,
                summary=f"Evidence '{item.item_key}' uploaded for {on_behalf_of.name} on batch {batch.reference}",
                **workflow.actor_fields(request.user, "requested_by"),
            )
        return self._done(batch, code=status.HTTP_201_CREATED, after={"item_key": item.item_key, "file_sha256": item.file_sha256})

    @action(detail=True, methods=["post"], url_path=r"evidence/(?P<item_id>[^/.]+)/review")
    def review_evidence(self, request, pk=None, item_id=None):
        batch = self.get_object()
        guard_evidence_review(batch, request.user)
        body = bs.EvidenceReviewInput(data=request.data)
        body.is_valid(raise_exception=True)
        item = batch.evidence_items.filter(pk=item_id, superseded_by__isnull=True).first() if _is_uuid(item_id) else None
        if item is None:
            raise ResourceNotFoundError("Evidence item not found on this batch.")
        if item.uploaded_by_id == request.user.pk:
            _refuse("No one verifies evidence they uploaded themselves.", "same_person")
        m.EvidenceReview.objects.create(
            item=item, verified=body.validated_data["verified"], note=body.validated_data["note"],
            rule_version=rules.current_rule_version(), **workflow.actor_fields(request.user, "reviewed_by"),
        )
        return self._done(batch, after={"item_key": item.item_key, "verified": body.validated_data["verified"]})

    @action(detail=True, methods=["get"], url_path=r"evidence/(?P<item_id>[^/.]+)/file")
    def evidence_file(self, request, pk=None, item_id=None):
        batch = self.get_object()
        _require(request.user, "evidence_package", "read")
        item = batch.evidence_items.filter(pk=item_id).first() if _is_uuid(item_id) else None
        if item is None:
            raise ResourceNotFoundError("Evidence item not found on this batch.")
        return serve_stored_file(item.file, item.original_name or "evidence")

    @action(detail=True, methods=["post"], url_path="evidence-sign-off")
    def evidence_sign_off(self, request, pk=None):
        batch = self.get_object()
        guard_evidence_sign_off(batch, request.user)
        decision = workflow.latest_decision(batch)
        if decision is None or decision.outcome != m.DecisionOutcome.PASS:
            _conflict("The quality decision is not PASS.", "decision_not_pass")
        status_map = workflow.evidence_status(batch)
        not_ready = {key: value["why"] for key, value in status_map.items() if not value["ready"]}
        if not_ready:
            raise ConflictError("The evidence package is not complete.", code="evidence_incomplete", details=not_ready)
        readings = workflow.evidence_seal_readings(batch)
        if workflow.seals_mismatch(readings):
            # The HOLD must survive the refusal, so it is raised in its own
            # transaction after this one is rolled back.
            self._hold_after_refusal = (m.HoldReason.SEAL_MISMATCH, "Evidence sign off: " + _list_readings(readings))
            _conflict("The seal number does not match across the evidence records.", "seal_mismatch")
        m.EvidenceSignOff.objects.create(
            batch=batch, decision=decision, seal_number=readings[0][1], rule_version=rules.current_rule_version(),
            items=[{"item_key": key, "evidence_item_id": str(value["item"].pk), "file_sha256": value["item"].file_sha256}
                   for key, value in status_map.items()],
            **workflow.actor_fields(request.user, "signed_by"),
        )
        workflow.sync(batch, request.user, request, reason="Evidence package signed off")
        return self._done(batch)

    # S10 ---------------------------------------------------------------------

    @action(detail=True, methods=["post"])
    def certificate(self, request, pk=None):
        batch = self.get_object()
        guard_certificate(batch, request.user)
        blockers = certificate_blockers(batch)
        if blockers:
            raise ConflictError("The certificate cannot be issued.", code="certificate_blocked", details={"reasons": blockers})
        seal = workflow.latest_sampling_record(batch).seal_number
        readings = workflow.seal_readings(batch, include_certificate_seal=seal)
        if workflow.seals_mismatch(readings):
            self._hold_after_refusal = (m.HoldReason.SEAL_MISMATCH, "Certificate: " + _list_readings(readings))
            _conflict("The seal number does not match across the custody records.", "seal_mismatch")
        validity_days = rules.get("certificate_validity_days")
        cert = m.Certificate.objects.create(
            reference=ids.issue("certificate"), batch=batch, sample=None, seal_number=seal,
            quantity_kg=batch.declared_quantity_kg, issued_by=workflow.actor_name(request.user),
            valid_until=timezone.now() + timezone.timedelta(days=validity_days),
            verification_hash=services.gen_hash(batch.reference, "certificate"),
            rule_version=rules.current_rule_version(),
        )
        workflow.sync(batch, request.user, request, reason=f"Certificate {cert.reference} issued")
        return self._done(batch, code=status.HTTP_201_CREATED, after={"certificate": cert.reference, "valid_until": cert.valid_until.isoformat()})

    def dispatch(self, request, *args, **kwargs):
        self._hold_after_refusal = None
        response = super().dispatch(request, *args, **kwargs)
        if self._hold_after_refusal and response.status_code == 409:
            from django.db import transaction

            with transaction.atomic():
                batch = m.Batch.objects.filter(pk=kwargs.get("pk")).first()
                if batch is not None:
                    workflow.raise_hold(batch, *self._hold_after_refusal, actor=request.user, request=request)
        return response


def _is_uuid(value):
    import uuid

    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def _list_readings(readings):
    return "; ".join(f"{name}: {value or 'none'}" for name, value in readings)


def certificate_blockers(batch):
    """Every reason the batch may not be certified. A certificate needs a
    PASS decision in which every parameter is a plain PASS and inside its
    limits, a signed off and still complete evidence package, and no HOLD."""
    reasons = []
    decision = workflow.latest_decision(batch)
    if decision is None or decision.outcome != m.DecisionOutcome.PASS:
        reasons.append("The quality decision is not PASS.")
    else:
        for row in decision.parameters:
            if row.get("outcome") != m.DecisionOutcome.PASS:
                reasons.append(f"{row.get('analyte')} is not a plain PASS.")
            if services.limit_verdict(row.get("limit") or {}, row.get("value")) != "pass":
                reasons.append(f"{row.get('analyte')} is outside the specification.")
        if workflow.latest_assay_report(batch) != decision.assay_report:
            reasons.append("The assay report changed after the decision.")
    if not hasattr(batch, "evidence_sign_off"):
        reasons.append("The evidence package is not signed off.")
    else:
        status_map = workflow.evidence_status(batch)
        if len(status_map) != 12 or not all(value["ready"] for value in status_map.values()):
            reasons.append("The evidence package is no longer complete.")
        signed = {row["item_key"]: row["evidence_item_id"] for row in batch.evidence_sign_off.items}
        current = {key: str(value["item"].pk) if value["item"] else None for key, value in status_map.items()}
        if signed != current:
            reasons.append("Evidence changed after sign off.")
    if workflow.open_holds(batch).exists():
        reasons.append("The batch is on HOLD.")
    if m.Certificate.objects.filter(batch=batch).exists():
        reasons.append("A certificate is already issued for this batch.")
    return reasons


# --- second approval ----------------------------------------------------------------


class SecondApprovalViewSet(mixins.ListModelMixin, AtomicViewSet):
    """Decision 3. The second approver is the person named in the
    second_approver_email setting (David is proposed, not confirmed). Q&C
    can see the queue; only the second approver decides, and never on their
    own request."""

    audit_record_type = "second_approval"
    http_method_names = ["get", "post", "head", "options"]

    def _is_approver(self, user):
        try:
            email = rules.get("second_approver_email")
        except rules.RuleNotSet:
            return False
        return bool(user.email) and user.email.strip().lower() == email.strip().lower()

    def get_queryset(self):
        user = self.request.user
        if not (self._is_approver(user) or permissions.has_role(user, "QC")):
            _refuse()
        return m.SecondApprovalRequest.objects.select_related("batch", "on_behalf_of").order_by("-requested_at")

    def _row(self, row):
        decision = row.decision
        return {
            "id": str(row.pk), "batch_id": str(row.batch_id), "batch_reference": row.batch.reference,
            "target_type": row.target_type, "target_id": row.target_id, "on_behalf_of": row.on_behalf_of.name,
            "requested_by": row.requested_by_name, "requested_at": _when(row.requested_at), "summary": row.summary,
            "status": row.status, "decided_by": decision.decided_by_name if decision else None,
            "decided_at": _when(decision.decided_at) if decision else None, "reason": decision.reason if decision else None,
        }

    def list(self, request, *args, **kwargs):
        qs = self.get_queryset()
        if request.query_params.get("status") == "pending":
            qs = qs.filter(decisions__isnull=True)
        page = self.paginate_queryset(qs)
        return self.get_paginated_response([self._row(row) for row in page])

    @action(detail=True, methods=["post"])
    def decide(self, request, pk=None):
        rules.get("second_approver_email")  # refuses with rule_not_set while a placeholder
        if not self._is_approver(request.user):
            _refuse("Only the second approver may decide this.")
        row = m.SecondApprovalRequest.objects.select_for_update().filter(pk=pk).first() if _is_uuid(pk) else None
        if row is None:
            raise ResourceNotFoundError("Approval request not found.")
        if row.requested_by_id == request.user.pk:
            _refuse("No one approves their own request.", "same_person")
        if row.decisions.exists():
            _conflict("This request is already decided.", "already_decided")
        body = bs.SecondApprovalDecisionInput(data=request.data)
        body.is_valid(raise_exception=True)
        m.SecondApprovalDecision.objects.create(
            request=row, decision=body.validated_data["decision"], reason=body.validated_data["reason"],
            decided_by_email=request.user.email, rule_version=rules.current_rule_version(),
            **workflow.actor_fields(request.user, "decided_by"),
        )
        self.audit_detail = {
            "record_label": row.batch.reference, "batch_id": str(row.batch_id), "reason": body.validated_data["reason"],
            "after": {"decision": body.validated_data["decision"], "target_type": row.target_type, "target_id": row.target_id},
        }
        workflow.sync(row.batch, request.user, request, reason="Second approval")
        return Response(self._row(row))
