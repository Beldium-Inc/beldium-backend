"""The T-01 batch flow: stages S01 to S10, gates and HOLD.

sync() is the only code that changes a batch's stage. It moves the batch one
stage at a time for as long as the next gate is met, checks that the person
whose action caused the move holds the right for that stage, and writes the
stage change and the audit entry in the caller's transaction. fail() is the
one way to FAILED, and FAIL is final.

Every check reads its limit from the Q&C settings. A limit that is still a
placeholder refuses with rule_not_set; nothing is guessed. The one exception
is the HOLD deadline: a HOLD is a safety stop, so it is raised with no
deadline while hold_deadline_days is a placeholder.
"""
import math
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from common.exceptions import AppError, ConflictError
from quality import audit_log, permissions, rules
from quality import models as m

S = m.BatchStage
ORDER = [
    S.S01_DECLARED, S.S02_SITE_VERIFIED, S.S03_SAMPLING_ASSIGNED, S.S04_SAMPLED, S.S05_IN_CUSTODY,
    S.S06_RECEIVED, S.S07_ASSAYED, S.S08_DECIDED_PASS, S.S09_EVIDENCE_COMPLETE, S.S10_CERTIFIED,
]

# The access grid record type a move into each stage belongs to. The person
# moving the batch needs create or approve on it.
STAGE_RECORD_TYPE = {
    S.S02_SITE_VERIFIED: "site_inspection_report",
    S.S03_SAMPLING_ASSIGNED: "sampling_record",
    S.S04_SAMPLED: "sampling_record",
    S.S05_IN_CUSTODY: "chain_of_custody",
    S.S06_RECEIVED: "chain_of_custody",
    S.S07_ASSAYED: "assay_report",
    S.S08_DECIDED_PASS: "quality_decision",
    S.S09_EVIDENCE_COMPLETE: "evidence_package",
    S.S10_CERTIFIED: "verification_certificate",
    S.FAILED: "quality_decision",
}


# --- people and numbers --------------------------------------------------------


def actor_name(user):
    if user is None:
        return "System"
    return (getattr(user, "full_name", "") or "").strip() or user.email


def actor_fields(user, prefix):
    return {f"{prefix}_id": user.pk, f"{prefix}_name": actor_name(user)}


def distance_m(lat1, lng1, lat2, lng2):
    """Great circle distance in metres between two points."""
    lat1, lng1, lat2, lng2 = (math.radians(float(v)) for v in (lat1, lng1, lat2, lng2))
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(a))


# --- HOLD ---------------------------------------------------------------------


def open_holds(batch):
    return batch.holds.filter(release__isnull=True)


def raise_hold(batch, reason, detail, actor=None, request=None):
    try:
        deadline = timezone.now() + timezone.timedelta(days=rules.get("hold_deadline_days"))
    except rules.RuleNotSet:
        deadline = None  # TODO(Q&C Partner): HOLD deadline not given yet.
    hold = m.Hold.objects.create(
        batch=batch, reason=reason, detail=detail,
        raised_by_id=getattr(actor, "pk", None), raised_by_name=actor_name(actor) if actor else "System",
        deadline=deadline, rule_version=rules.current_rule_version(),
    )
    audit_log.record(
        actor=actor, action="batch.hold_raised", record_type="quality_decision", record_id=hold.pk,
        record_label=batch.reference, batch_id=batch.pk, reason=f"{reason}: {detail}",
        after={"reason": reason, "deadline": deadline.isoformat() if deadline else None},
        rule_version=hold.rule_version, request=request,
    )
    return hold


@transaction.atomic
def release_hold(hold, actor, reason, request=None):
    if hasattr(hold, "release"):
        raise ConflictError("This HOLD is already released.")
    if hold.batch.stage == S.FAILED:
        raise ConflictError("The batch has FAILED. FAIL is final.")
    release = m.HoldRelease.objects.create(
        hold=hold, reason=reason, rule_version=rules.current_rule_version(), **actor_fields(actor, "released_by"),
    )
    audit_log.record(
        actor=actor, action="batch.hold_released", record_type="quality_decision", record_id=hold.pk,
        record_label=hold.batch.reference, batch_id=hold.batch.pk, reason=reason,
        before={"reason": hold.reason}, rule_version=release.rule_version, request=request,
    )
    sync(hold.batch, actor, request=request, reason="HOLD released")
    return release


# --- checks that raise a HOLD ------------------------------------------------


def check_clock(batch, device_time, actor, request=None):
    """Compares the phone's clock with the server's."""
    limit = rules.get("device_clock_gap_seconds")
    gap = abs((timezone.now() - device_time).total_seconds())
    if gap > limit:
        raise_hold(batch, m.HoldReason.CLOCK_GAP, f"Phone clock is {int(gap)} s from the server clock. The limit is {limit} s.", actor, request)


def check_seal(batch, seal_number, intact, where, actor, request=None):
    """Compares a seal reading with the seal on the sampling record."""
    expected = batch.custody_header.seal_number if hasattr(batch, "custody_header") else None
    if expected is not None and seal_number.strip() != expected:
        raise_hold(batch, m.HoldReason.SEAL_MISMATCH, f"{where} read seal {seal_number}, the sampling record has {expected}.", actor, request)
    if not intact:
        raise_hold(batch, m.HoldReason.SEAL_BROKEN, f"{where} reported the seal not intact.", actor, request)


def last_custody_time(batch):
    """The time of the latest custody event: the sampling record, a handover or a confirmation."""
    times = [batch.custody_header.opened_at] if hasattr(batch, "custody_header") else []
    for transfer in batch.custody_transfers.all():
        times.append(transfer.server_time)
        if hasattr(transfer, "confirmation"):
            times.append(transfer.confirmation.server_time)
    return max(times) if times else None


def check_custody_gap(batch, actor, request=None):
    limit = rules.get("custody_time_gap_minutes")
    last = last_custody_time(batch)
    if last is None:
        return
    gap = (timezone.now() - last).total_seconds() / 60
    if gap > limit:
        raise_hold(batch, m.HoldReason.CUSTODY_TIME_GAP, f"{int(gap)} minutes since the last custody event. The limit is {limit}.", actor, request)


def seal_readings(batch, include_certificate_seal=None):
    """Every seal reading on the custody path (decision 7, five records):
    sampling record, custody header, each handover and confirmation, and
    the laboratory receipt. The certificate's own seal is added at issue."""
    readings = []
    record = latest_sampling_record(batch)
    if record:
        readings.append(("sampling record", record.seal_number))
    if hasattr(batch, "custody_header"):
        readings.append(("custody header", batch.custody_header.seal_number))
    for transfer in batch.custody_transfers.all():
        readings.append((f"handover {transfer.sequence}", transfer.seal_number))
        if hasattr(transfer, "confirmation"):
            readings.append((f"handover {transfer.sequence} receipt", transfer.confirmation.seal_number))
    if hasattr(batch, "lab_receipt"):
        readings.append(("laboratory receipt", batch.lab_receipt.seal_number))
    if include_certificate_seal is not None:
        readings.append(("certificate", include_certificate_seal))
    return readings


def evidence_seal_readings(batch):
    """The three records compared at evidence sign off (decision 7).
    TODO(Q&C Partner): the pack names three records; this reads them as the
    sampling record, the laboratory receipt and the assay report. Confirm."""
    record = latest_sampling_record(batch)
    report = latest_assay_report(batch)
    return [
        ("sampling record", record.seal_number if record else None),
        ("laboratory receipt", batch.lab_receipt.seal_number if hasattr(batch, "lab_receipt") else None),
        ("assay report", report.seal_number if report else None),
    ]


def seals_mismatch(readings):
    values = {value for _, value in readings}
    return len(values) != 1 or None in values


# --- latest records ----------------------------------------------------------


def latest_sampling_record(batch):
    return batch.sampling_records.order_by("-server_time").first()


def latest_assay_report(batch):
    return batch.assay_reports.filter(superseded_by__isnull=True).order_by("-submitted_at").first()


def latest_decision(batch):
    return batch.decisions.filter(superseded_by__isnull=True).order_by("-decided_at").first()


def current_holder(batch):
    """The organisation that holds the sample now: the sampler's
    organisation until the first confirmed handover, then the receiver of
    the latest confirmed handover."""
    holder = batch.custody_header.opened_by_organisation if hasattr(batch, "custody_header") else None
    for transfer in batch.custody_transfers.select_related("to_organisation").order_by("sequence"):
        if hasattr(transfer, "confirmation"):
            holder = transfer.to_organisation
    return holder


def pending_transfer(batch):
    return batch.custody_transfers.filter(confirmation__isnull=True).order_by("-sequence").first()


def declaration_approved(batch):
    if not batch.on_behalf:
        return True
    request = batch.second_approvals.filter(target_type="batch_declaration").first()
    return bool(request and request.status == m.SecondApprovalStatus.APPROVED)


def evidence_status(batch):
    """{item_key: {"item": EvidenceItem or None, "ready": bool, "why": text}}
    for every name in the evidence_package_items setting."""
    keys = rules.get("evidence_package_items")
    status = {}
    for key in keys:
        item = batch.evidence_items.filter(item_key=key, superseded_by__isnull=True).order_by("-uploaded_at").first()
        if item is None:
            status[key] = {"item": None, "ready": False, "why": "Not uploaded."}
            continue
        if item.on_behalf_of_id:
            approval = batch.second_approvals.filter(target_type="evidence_item", target_id=str(item.pk)).first()
            if not approval or approval.status != m.SecondApprovalStatus.APPROVED:
                status[key] = {"item": item, "ready": False, "why": "Uploaded on behalf of a company. Waiting for the second approver."}
                continue
        review = item.reviews.order_by("-reviewed_at").first()
        if review is None or not review.verified:
            status[key] = {"item": item, "ready": False, "why": "Not verified by Q&C."}
            continue
        status[key] = {"item": item, "ready": True, "why": ""}
    return status


# --- gates --------------------------------------------------------------------


def gate_blockers(batch, target):
    """Why the batch may not move into target, empty when it may."""
    reasons = []
    if target == S.S02_SITE_VERIFIED:
        if not declaration_approved(batch):
            reasons.append("The declaration was made on behalf of the supplier and waits for the second approver.")
        if not batch.site_inspections.exists():
            reasons.append("No site inspection report.")
    elif target == S.S03_SAMPLING_ASSIGNED:
        if not batch.assignments.filter(kind=m.FieldAssignmentKind.SAMPLING).exists():
            reasons.append("No sampler is assigned.")
    elif target == S.S04_SAMPLED:
        if not hasattr(batch, "custody_header"):
            reasons.append("No sampling record.")
    elif target == S.S05_IN_CUSTODY:
        if not batch.custody_transfers.filter(confirmation__isnull=False).exists():
            reasons.append("No confirmed custody handover.")
    elif target == S.S06_RECEIVED:
        if not hasattr(batch, "lab_receipt"):
            reasons.append("No laboratory receipt.")
    elif target == S.S07_ASSAYED:
        if latest_assay_report(batch) is None:
            reasons.append("No assay report.")
    elif target == S.S08_DECIDED_PASS:
        decision = latest_decision(batch)
        if decision is None or decision.outcome != m.DecisionOutcome.PASS:
            reasons.append("The quality decision is not PASS.")
    elif target == S.S09_EVIDENCE_COMPLETE:
        if not hasattr(batch, "evidence_sign_off"):
            reasons.append("The evidence package is not signed off.")
    elif target == S.S10_CERTIFIED:
        if not m.Certificate.objects.filter(batch=batch).exists():
            reasons.append("No certificate.")
    return reasons


def _may_move(actor, target):
    record_type = STAGE_RECORD_TYPE[target]
    return permissions.can(actor, record_type, "create") or permissions.can(actor, record_type, "approve")


def _move(batch, target, actor, reason, request):
    before = batch.stage
    batch.stage = target
    batch.save(update_fields=["stage", "updated_at"])
    version = rules.current_rule_version()
    m.BatchStageChange.objects.create(
        batch=batch, from_stage=before, to_stage=target, reason=reason, rule_version=version,
        **actor_fields(actor, "actor"),
    )
    audit_log.record(
        actor=actor, action="batch.stage_changed", record_type="batch_declaration", record_id=batch.pk,
        record_label=batch.reference, batch_id=batch.pk, reason=reason,
        before={"stage": before}, after={"stage": target}, rule_version=version, request=request,
    )


def sync(batch, actor, request=None, reason=""):
    """Moves the batch forward one stage at a time while the next gate is
    met, there is no open HOLD, and the actor holds the right for that
    stage. Returns the stages it moved through."""
    moved = []
    batch = m.Batch.objects.select_for_update().get(pk=batch.pk)
    while batch.stage in ORDER and batch.stage != S.S10_CERTIFIED:
        if open_holds(batch).exists():
            break
        target = ORDER[ORDER.index(batch.stage) + 1]
        if gate_blockers(batch, target) or not _may_move(actor, target):
            break
        _move(batch, target, actor, reason, request)
        moved.append(target)
    return moved


def fail(batch, actor, reason, request=None):
    """FAIL is final. There is no way back from FAILED.
    TODO(Q&C Partner): the FAIL dispute window with one retest at a second
    laboratory is not built, and must not be until the rule arrives."""
    if batch.stage != S.S07_ASSAYED:
        raise ConflictError("A batch can only FAIL at the quality decision.")
    if not _may_move(actor, S.FAILED):
        raise AppError("You do not have permission to perform this action.", code="permission_denied", status_code=403)
    _move(batch, S.FAILED, actor, reason, request)


def to_decimal(value):
    try:
        number = Decimal(str(value).strip())
    except Exception:
        return None
    return number if number.is_finite() else None
