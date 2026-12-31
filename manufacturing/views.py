from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from manufacturing.models import (
    ASSESSMENT_AREAS, ApplicationStatus, AssessmentAssignment, CapacityAssessment,
    EvidenceRequest, ManufacturingApplication, ManufacturingAppeal,
    ManufacturingEligibilityRecord, ManufacturingNotification, MonitoringRecord,
    ProfessionalEligibilityRecord, RegisterRecord,
)
from manufacturing.permissions import (
    APPROVER, APPEALS, AUDITOR, CAPACITY, HEAD, INTAKE, MONITORING,
    ROLE_AREAS, application_visible, current_role, professional_record,
    record_visible, require_role, require_writer, scoped_application, scoped_record,
)
from manufacturing.serializers import (
    CapacityAssessmentSerializer, EligibilityRecordSerializer,
    EvidenceRequestSerializer, ManufacturingApplicationSerializer,
    MonitoringRecordSerializer, RegisterRecordSerializer,
)
from manufacturing.services import (
    ALLOWED_OUTCOMES, audit_action, capacity_faults, outcome_refusal,
    publish_hub_event, readiness_faults,
)


class ApplicationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk=None):
        role = current_role(request.user)
        if role not in {HEAD, INTAKE, AUDITOR} and not role:
            raise PermissionDenied("Manufacturing compliance access is required.")
        rows = ManufacturingApplication.objects.all()
        if pk:
            row = scoped_application(request.user, pk)
            return Response(ManufacturingApplicationSerializer(row).data)
        if role not in {HEAD, INTAKE, AUDITOR}:
            rows = [row for row in rows if application_visible(request.user, row)]
        status_filter = request.query_params.get("status")
        if status_filter:
            rows = rows.filter(status=status_filter) if hasattr(rows, "filter") else [row for row in rows if row.status == status_filter]
        return Response(ManufacturingApplicationSerializer(rows, many=True).data)

    def post(self, request, pk=None):
        require_writer(request.user, {HEAD, INTAKE})
        serializer = ManufacturingApplicationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                row = serializer.save(owner=request.user)
                audit_action(request.user, "Manufacturing application received", row.reference, "", row.status, details={"version": row.version})
        except IntegrityError:
            raise ValidationError({"institution_name": "Potential duplicate institution; application blocked."})
        return Response(ManufacturingApplicationSerializer(row).data, status=status.HTTP_201_CREATED)

    def patch(self, request, pk=None):
        role = require_writer(request.user, {HEAD, INTAKE})
        row = scoped_application(request.user, pk)
        serializer = ManufacturingApplicationSerializer(row, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        old = row.status
        row = serializer.save(owner=row.owner or request.user)
        if row.status != old:
            raise ValidationError({"status": "Use the outcome action to change the application status."})
        return Response(ManufacturingApplicationSerializer(row).data)

    def outcome(self, request, pk=None):
        role = require_writer(request.user, {HEAD, INTAKE})
        row = scoped_application(request.user, pk)
        outcome = str(request.data.get("outcome", ""))
        reason = str(request.data.get("reason", "")).strip()
        if outcome not in ALLOWED_OUTCOMES["applications"] or not reason:
            raise ValidationError("Choose an available application outcome and give the reason.")
        if role != HEAD and outcome == "Awaiting independent approval":
            raise PermissionDenied("Only the Head can move an application to independent approval.")
        previous = row.status
        row.status = outcome
        row.version += 1
        row.save(update_fields=["status", "version", "updated_at"])
        audit_action(request.user, "Application outcome recorded", row.reference, previous, outcome, reason, {"version": row.version})
        if row.owner_id:
            ManufacturingNotification.objects.create(user=row.owner, title="Manufacturing application updated", detail=f"{row.reference}: {outcome}")
        # The institution acts on these two: one returns its application and the
        # other closes it, so that it can start again.
        if outcome in {"Additional information required", "Withdrawn"} and row.source_hub_application:
            publish_hub_event("eligibility", row, request.user, {
                "value": outcome, "record": row.reference, "version": row.version,
                "reason": reason,
            }, correlation_reference=row.reference)
        return Response(ManufacturingApplicationSerializer(row).data)


class RegisterView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, kind):
        if kind not in RegisterRecord.Kind.values:
            raise NotFound()
        role = current_role(request.user)
        if not role:
            raise PermissionDenied("Active manufacturing professional access is required.")
        rows = RegisterRecord.objects.filter(kind=kind).select_related("application")
        if role != HEAD:
            rows = [row for row in rows if record_visible(request.user, row)]
        app_id = request.query_params.get("application")
        if app_id:
            rows = rows.filter(application_id=app_id) if hasattr(rows, "filter") else [row for row in rows if str(row.application_id) == app_id]
        return Response(RegisterRecordSerializer(rows, many=True).data)

    def post(self, request, kind):
        if kind not in RegisterRecord.Kind.values:
            raise NotFound()
        role = current_role(request.user)
        if not role or role in {"Data Protection Officer", AUDITOR, "System Administrator", "Financial Readiness Liaison", "Insurance Readiness Liaison"}:
            raise PermissionDenied("Your role cannot create or change assessment records.")
        data = request.data.copy()
        data["kind"] = kind
        serializer = RegisterRecordSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        app = values.get("application")
        if app and role != HEAD and role != INTAKE and not application_visible(request.user, app):
            raise NotFound()
        if kind == "assessments":
            area = values.get("area")
            if area not in ASSESSMENT_AREAS or (role != HEAD and area not in ROLE_AREAS.get(role, [])):
                raise PermissionDenied("Only the owning assessment role can create this assessment.")
            values["owning_role"] = role if role != HEAD else values.get("owning_role", "")
        row = serializer.save(**values)
        audit_action(request.user, "Manufacturing register record created", row.reference, "", row.status, details={"kind": kind, "version": row.version})
        return Response(RegisterRecordSerializer(row).data, status=status.HTTP_201_CREATED)


class RegisterOutcomeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        row = scoped_record(request.user, pk)
        role = current_role(request.user)
        outcome = str(request.data.get("outcome", ""))
        reason = str(request.data.get("reason", "")).strip()
        finding = str(request.data.get("finding", "")).strip()
        if not reason or not finding:
            raise ValidationError("Finding and rationale are required.")
        refusal = outcome_refusal(role, row, outcome)
        if refusal:
            raise PermissionDenied(refusal)
        if professional_record(request.user).status == "Conditionally approved":
            raise PermissionDenied("Supervised professionals may read their scope but cannot record outcomes.")
        previous = row.status
        row.status, row.finding, row.version = outcome, finding, row.version + 1
        row.save(update_fields=["status", "finding", "version", "updated_at"])
        audit_action(request.user, "Manufacturing register outcome recorded", row.reference, previous, outcome, reason, {"version": row.version, "finding": finding})
        if row.application_id and row.application.owner_id:
            ManufacturingNotification.objects.create(user=row.application.owner, title="Manufacturing assessment updated", detail=f"{row.reference}: {outcome}")
        if row.kind == "facilities" and row.application_id and row.application.organisation_id and outcome in {"Verified", "Restricted"}:
            hub_facility = str(row.data.get("hub_facility_reference", "")).strip()
            if hub_facility:
                try:
                    capacity = row.capacity_assessment
                except CapacityAssessment.DoesNotExist:
                    capacity = None
                publish_hub_event("facility", row.application, request.user, {
                    "facility": hub_facility, "status": "Operational" if outcome == "Verified" else "Restricted",
                    "verified_capacity": str(capacity.effective_input if capacity else 0),
                    "record": row.reference,
                }, correlation_reference=row.reference, record_version=row.version)
        return Response(RegisterRecordSerializer(row).data)


class EvidenceRequestView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        role = current_role(request.user)
        rows = EvidenceRequest.objects.select_related("application")
        if role not in {HEAD, INTAKE, AUDITOR}:
            if not role:
                raise PermissionDenied("Active manufacturing compliance access is required.")
            rows = [row for row in rows if application_visible(request.user, row.application)]
        return Response(EvidenceRequestSerializer(rows, many=True).data)

    def post(self, request, application_id):
        require_writer(request.user, {HEAD, INTAKE})
        application = scoped_application(request.user, application_id)
        reason = str(request.data.get("reason", "")).strip()
        evidence = request.data.get("required_evidence")
        deadline = request.data.get("deadline")
        if not reason or not deadline or not isinstance(evidence, list) or not evidence:
            raise ValidationError("Required evidence, reason and deadline are required.")
        try:
            from datetime import date
            due = date.fromisoformat(deadline)
        except (TypeError, ValueError):
            raise ValidationError({"deadline": "Enter a valid date."})
        if due < timezone.localdate():
            raise ValidationError({"deadline": "Deadline cannot be in the past."})
        with transaction.atomic():
            request_record = EvidenceRequest.objects.create(application=application, required_evidence=evidence, reason=reason, deadline=due, requested_by=request.user)
            previous = application.status
            application.status = "Additional information required"
            application.version += 1
            application.save(update_fields=["status", "version", "updated_at"])
            audit_action(request.user, "Manufacturing evidence requested", request_record.reference, previous, application.status, reason, {"application": application.reference, "deadline": due.isoformat(), "version": application.version})
            if application.source_hub_application:
                publish_hub_event("eligibility", application, request.user, {
                    "value": application.status, "record": application.reference,
                    "version": application.version, "reason": reason,
                    "required_evidence": evidence, "deadline": due.isoformat(),
                }, correlation_reference=request_record.reference)
            if application.owner_id:
                ManufacturingNotification.objects.create(user=application.owner, title="Additional manufacturing information required", detail=reason)
        return Response(EvidenceRequestSerializer(request_record).data, status=status.HTTP_201_CREATED)


class CapacityView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, facility_reference=None):
        role = current_role(request.user)
        rows = CapacityAssessment.objects.select_related("facility", "changed_by")
        if facility_reference:
            row = get_object_or_404(rows, facility__reference=facility_reference)
            if role != HEAD and not record_visible(request.user, row.facility):
                raise NotFound()
            return Response(CapacityAssessmentSerializer(row).data)
        if role != HEAD:
            if not role:
                raise PermissionDenied("Active manufacturing compliance access is required.")
            rows = [row for row in rows if record_visible(request.user, row.facility)]
        return Response(CapacityAssessmentSerializer(rows, many=True).data)

    def put(self, request, facility_reference):
        role = require_writer(request.user, {HEAD, CAPACITY})
        facility = get_object_or_404(RegisterRecord, reference=facility_reference, kind="facilities")
        if role != HEAD and not record_visible(request.user, facility):
            raise NotFound()
        if not request.data.get("written_evidence", "").strip() or not request.data.get("rationale", "").strip():
            raise ValidationError("Written evidence and rationale are required.")
        faults = capacity_faults(request.data)
        if faults:
            raise ValidationError({"capacity": faults})
        values = {key: Decimal(str(request.data[key])) for key in ("installed", "demonstrated", "effective", "shared", "committed", "reserved", "output")}
        with transaction.atomic():
            row = CapacityAssessment.objects.select_for_update().filter(facility=facility).first()
            previous = "" if row is None else str(row.version)
            if row is None:
                row = CapacityAssessment(facility=facility, written_evidence=request.data["written_evidence"], rationale=request.data["rationale"], changed_by=request.user, **values)
            else:
                for key, value in values.items():
                    setattr(row, key, value)
                row.written_evidence, row.rationale = request.data["written_evidence"], request.data["rationale"]
                row.changed_by = request.user
                row.version += 1
            row.save()
            audit_action(request.user, "Manufacturing capacity assessed", facility.reference, previous, str(row.version), row.rationale, {"version": row.version, "available_input": str(row.available_input)})
        return Response(CapacityAssessmentSerializer(row).data)


class ReadinessView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        role = current_role(request.user)
        if not role:
            raise PermissionDenied("Active manufacturing compliance access is required.")
        application = scoped_application(request.user, request.data.get("application"))
        values = request.data
        faults = readiness_faults(application, values)
        audit_action(request.user, "Manufacturing transaction readiness checked", values.get("transaction_reference", "TX-" + str(application.reference)), "Pending", "Not ready" if faults else "Ready", "; ".join(faults) or "All gates passed", {"application": application.reference, "faults": faults})
        return Response({"ready": not faults, "faults": faults})


class EligibilityView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, application_id=None):
        role = current_role(request.user)
        rows = ManufacturingEligibilityRecord.objects.select_related("application", "decided_by")
        if application_id:
            application = scoped_application(request.user, application_id)
            rows = rows.filter(application=application)
        elif role not in {HEAD, INTAKE, APPROVER, AUDITOR}:
            rows = [row for row in rows if application_visible(request.user, row.application)]
        return Response(EligibilityRecordSerializer(rows, many=True).data)

    def post(self, request, application_id):
        require_writer(request.user, {APPROVER})
        from accounts import mfa
        mfa.verify(mfa.confirmed_device(request.user), request.data.get("mfa_code"))
        return self._decide(request, application_id)

    @transaction.atomic
    def _decide(self, request, application_id):
        application = scoped_application(request.user, application_id)
        application = ManufacturingApplication.objects.select_for_update().get(pk=application.pk)
        outcome = request.data.get("outcome")
        reason = str(request.data.get("reason", "")).strip()
        if outcome not in {"Conditionally approved", "Restricted", "Deferred", "Declined"}:
            raise ValidationError({"outcome": "Choose a supported independent eligibility outcome."})
        if not reason or request.data.get("authority_confirmed") is not True:
            raise ValidationError("Confirm delegated authority and provide a written rationale.")
        assessments = list(RegisterRecord.objects.filter(application=application, kind="assessments"))
        if any(row.status == "Under review" for row in assessments):
            raise ValidationError("Resolve pending specialist findings before independent approval.")
        mandatory = {"Corporate verification", "Ownership and governance", "Regulatory compliance"}
        verified = {row.area for row in assessments if row.status == "Verified"}
        if not mandatory.issubset(verified):
            raise ValidationError("Corporate verification, ownership and governance, and regulatory compliance must be Verified.")
        facilities = list(RegisterRecord.objects.filter(application=application, kind="facilities"))
        requested = [row for row in facilities if row.data.get("requested_in_scope", True)]
        eligible_facilities = [row for row in requested if row.status == "Verified"]
        if not requested or len(eligible_facilities) != len(requested):
            raise ValidationError("Every requested facility must be independently Verified before a decision.")
        records = list(RegisterRecord.objects.filter(application=application, kind__in=["lines", "capabilities"], status="Verified"))
        scope = {"facilities": [r.reference for r in eligible_facilities], "lines": [r.reference for r in records if r.kind == "lines"], "capabilities": [r.reference for r in records if r.kind == "capabilities"]}
        limit = sum((getattr(f, "capacity_assessment", None).effective_input for f in eligible_facilities if hasattr(f, "capacity_assessment")), Decimal("0"))
        previous = application.status
        version = (application.eligibility_records.order_by("-version").values_list("version", flat=True).first() or 0) + 1
        participants = [str(value) for value in ManufacturingEligibilityRecord.objects.filter(application=application).values_list("decided_by_id", flat=True)]
        assessment_refs = RegisterRecord.objects.filter(application=application).values("reference")
        from manufacturing.models import ComplianceAuditEvent
        participants.extend(str(value) for value in ComplianceAuditEvent.objects.filter(
            action="Manufacturing register outcome recorded", record_reference__in=assessment_refs,
            actor_id__isnull=False,
        ).values_list("actor_id", flat=True))
        if str(request.user.id) not in participants:
            participants.append(str(request.user.id))
        record = ManufacturingEligibilityRecord.objects.create(
            application=application, organisation=application.organisation, scope=scope, status=outcome,
            rationale=reason, capacity_limit=limit, version=version, decided_by=request.user,
            decision_participants=participants,
        )
        application.status = outcome
        application.version += 1
        application.save(update_fields=["status", "version", "updated_at"])
        audit_action(request.user, "Manufacturing eligibility decision issued", record.reference, previous, outcome, reason, {"version": version, "application": application.reference, "scope": scope})
        publish_hub_event("eligibility", application, request.user, {
            "value": outcome, "record": record.reference, "version": version,
            "scope": scope, "capacity_limit": str(limit), "reason": reason,
        }, correlation_reference=record.reference)
        return Response(EligibilityRecordSerializer(record).data, status=status.HTTP_201_CREATED)


class MonitoringView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk=None):
        role = current_role(request.user)
        if not role:
            raise PermissionDenied("Active manufacturing compliance access is required.")
        rows = MonitoringRecord.objects.select_related("application", "created_by", "reviewed_by")
        if role not in {HEAD, INTAKE, AUDITOR, MONITORING}:
            rows = [row for row in rows if not row.application_id or application_visible(request.user, row.application)]
        if pk:
            if isinstance(rows, list):
                row = next((item for item in rows if str(item.pk) == str(pk)), None)
                if row is None:
                    raise NotFound()
            else:
                row = get_object_or_404(rows, pk=pk)
            return Response(MonitoringRecordSerializer(row).data)
        return Response(MonitoringRecordSerializer(rows, many=True).data)

    def post(self, request):
        role = require_writer(request.user, {HEAD, MONITORING, APPEALS})
        data = request.data.copy()
        if data.get("kind") not in {"monitoring", "corrective"}:
            raise ValidationError({"kind": "Choose monitoring or corrective."})
        data["status"] = "Open" if data["kind"] == "corrective" else "Under review"
        serializer = MonitoringRecordSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        row = serializer.save(created_by=request.user)
        audit_action(request.user, "Manufacturing monitoring record created", row.reference, "", row.status, row.finding)
        return Response(MonitoringRecordSerializer(row).data, status=status.HTTP_201_CREATED)

    def patch(self, request, pk):
        row = get_object_or_404(MonitoringRecord, pk=pk)
        if row.application_id and current_role(request.user) != MONITORING and not application_visible(request.user, row.application):
            raise NotFound()
        role = current_role(request.user)
        outcome = str(request.data.get("outcome", "")).strip()
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            raise ValidationError({"reason": "A rationale is required."})
        allowed = ALLOWED_OUTCOMES.get(row.kind, set())
        if outcome not in allowed:
            raise ValidationError({"outcome": "This outcome is not available for the record."})
        if row.kind == "corrective" and outcome == "Closed" and (role != MONITORING or row.status != "Under review"):
            raise PermissionDenied("Only a Continuous Monitoring Officer may close a corrective action after review.")
        if role not in {HEAD, MONITORING, APPEALS}:
            raise PermissionDenied("Monitoring authority is required.")
        require_writer(request.user, {HEAD, MONITORING, APPEALS})
        previous = row.status
        row.status = outcome
        row.reviewed_by = request.user if outcome == "Under review" or outcome == "Closed" else row.reviewed_by
        row.save(update_fields=["status", "reviewed_by", "updated_at"])
        audit_action(request.user, "Manufacturing monitoring outcome recorded", row.reference, previous, outcome, reason)
        return Response(MonitoringRecordSerializer(row).data)


class AppealView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk=None):
        role = current_role(request.user)
        rows = ManufacturingAppeal.objects.select_related("application", "decision", "submitted_by", "decided_by")
        if role not in {HEAD, APPEALS, AUDITOR}:
            rows = rows.filter(submitted_by=request.user)
        if pk:
            row = get_object_or_404(rows, pk=pk)
            return Response(self.serialize(row))
        return Response([self.serialize(row) for row in rows])

    @staticmethod
    def serialize(row):
        return {"id": str(row.id), "reference": row.reference, "application": row.application.reference, "decision": row.decision.reference if row.decision_id else None, "grounds": row.grounds, "evidence": row.evidence, "status": row.status, "decision_reason": row.decision_reason}

    def post(self, request, pk=None):
        if pk is None:
            app = get_object_or_404(ManufacturingApplication, pk=request.data.get("application"))
            if not app.organisation_id or not app.organisation.memberships.filter(user=request.user, is_active=True).exists():
                raise NotFound()
            grounds = str(request.data.get("grounds", "")).strip()
            evidence = request.data.get("evidence", [])
            decision = get_object_or_404(ManufacturingEligibilityRecord, pk=request.data.get("decision"), application=app) if request.data.get("decision") else None
            if not grounds or not isinstance(evidence, list):
                raise ValidationError("Appeal grounds and evidence references are required.")
            row = ManufacturingAppeal.objects.create(application=app, decision=decision, grounds=grounds, evidence=evidence, submitted_by=request.user)
            audit_action(request.user, "Manufacturing appeal submitted", row.reference, "", row.status, grounds)
            return Response(self.serialize(row), status=status.HTTP_201_CREATED)
        row = get_object_or_404(ManufacturingAppeal.objects.select_related("decision"), pk=pk)
        role = require_writer(request.user, {HEAD, APPEALS})
        if role not in {HEAD, APPEALS}:
            raise PermissionDenied("Appeals authority required.")
        if row.status != "Under review":
            raise ValidationError("Only an appeal under review can receive an outcome.")
        # An appeal that names no decision is about the application, so everyone
        # who took part in any of its decisions is kept away from it.
        decisions = [row.decision] if row.decision_id else list(row.application.eligibility_records.all())
        participants = set()
        for decision in decisions:
            participants.update(decision.decision_participants)
            participants.add(str(decision.decided_by_id))
        assessment_refs = RegisterRecord.objects.filter(application=row.application).values("reference")
        from manufacturing.models import ComplianceAuditEvent
        participants.update(str(value) for value in ComplianceAuditEvent.objects.filter(
            action="Manufacturing register outcome recorded", record_reference__in=assessment_refs,
            actor_id__isnull=False,
        ).values_list("actor_id", flat=True))
        if str(request.user.id) in participants:
            raise PermissionDenied("Nobody who took part in the decision may decide its appeal.")
        outcome = request.data.get("outcome")
        reason = str(request.data.get("reason", "")).strip()
        if outcome not in {"Deferred", "Referred for reassessment"} or not reason:
            raise ValidationError("Choose Deferred or Referred for reassessment and give the reason.")
        row.status, row.decided_by, row.decision_reason = outcome, request.user, reason
        row.save(update_fields=["status", "decided_by", "decision_reason", "updated_at"])
        audit_action(request.user, "Manufacturing appeal decided", row.reference, "Under review", outcome, reason)
        return Response(self.serialize(row))


class AuditView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        require_role(request.user, {HEAD, AUDITOR})
        from manufacturing.models import ComplianceAuditEvent
        rows = ComplianceAuditEvent.objects.all().order_by("created_at")
        return Response([{"id": str(row.id), "time": row.created_at, "person": str(row.actor_id) if row.actor_id else None, "role": row.role, "action": row.action, "record": row.record_reference, "previous": row.previous_status, "new": row.new_status, "reason": row.reason, "details": row.details} for row in rows])


class IntegrationEventView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        require_role(request.user, {HEAD})
        from manufacturing.models import ManufacturingIntegrationEvent
        return Response([{"id": str(row.event_id), "type": row.event_type, "source": row.source, "record": row.record_reference, "version": row.record_version, "schema_version": row.schema_version, "time": row.created_at, "correlation_reference": row.correlation_reference, "payload": row.payload, "signature": row.signature, "status": row.delivery_status} for row in ManufacturingIntegrationEvent.objects.order_by("created_at")])


class IntegrationEventRetryView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, event_id):
        require_role(request.user, {HEAD})
        from manufacturing.models import ManufacturingIntegrationEvent
        from manufacturing.services import deliver_manufacturing_event

        with transaction.atomic():
            event = get_object_or_404(
                ManufacturingIntegrationEvent.objects.select_for_update(), event_id=event_id,
            )
            if event.event_type not in {"eligibility", "facility"} or not event.signature:
                raise ValidationError("Only signed eligibility and facility events can be retried.")
            if event.delivery_status != "failed":
                raise ValidationError("Only failed integration events can be retried.")
            event.delivery_status = "pending"
            event.save(update_fields=["delivery_status", "updated_at"])
        deliver_manufacturing_event(event.event_id, allow_exhausted=True)
        event.refresh_from_db()
        audit_action(
            request.user, "Manufacturing Hub event sent again", event.record_reference, "failed", event.delivery_status,
            details={"event": str(event.event_id), "attempts": event.delivery_attempts},
        )
        return Response({"id": str(event.event_id), "status": event.delivery_status, "attempts": event.delivery_attempts})


class ConfigView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not current_role(request.user):
            raise PermissionDenied("Active manufacturing compliance access is required.")
        from manufacturing.models import ManufacturingConfigNote
        return Response({row.key: {"note": row.note, "updated_at": row.updated_at} for row in ManufacturingConfigNote.objects.all()})

    def put(self, request):
        require_role(request.user, {HEAD})
        from manufacturing.models import ManufacturingConfigNote
        key, note = str(request.data.get("key", "")).strip(), str(request.data.get("note", "")).strip()
        if not key or not note:
            raise ValidationError("Configuration key and note are required.")
        row, _ = ManufacturingConfigNote.objects.update_or_create(key=key, defaults={"note": note, "updated_by": request.user})
        audit_action(request.user, "Manufacturing configuration note updated", key, "Previous", "Updated")
        return Response({"key": row.key, "note": row.note, "updated_at": row.updated_at})


class NotificationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        rows = ManufacturingNotification.objects.filter(user=request.user).order_by("-created_at")
        return Response([{"id": str(row.id), "title": row.title, "detail": row.detail, "read": bool(row.read_at), "created_at": row.created_at} for row in rows])

    def post(self, request):
        rows = ManufacturingNotification.objects.filter(user=request.user, read_at__isnull=True)
        rows.update(read_at=timezone.now())
        return Response({"updated": rows.count()})


class RegulatorReadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from organisations.models import OrganisationType
        memberships = request.user.organisation_memberships.filter(is_active=True, organisation__organisation_type=OrganisationType.REGULATOR).select_related("organisation")
        if not memberships.exists():
            raise PermissionDenied("An active regulator membership is required.")
        from organisations.rights import granted_sectors
        if not any("manufacturing" in (granted_sectors(m.organisation) or []) for m in memberships):
            raise PermissionDenied("The regulator has not been granted manufacturing access.")
        kind = request.query_params.get("kind", "applications")
        if kind == "applications":
            rows = ManufacturingApplication.objects.all()
            return Response(ManufacturingApplicationSerializer(rows, many=True).data)
        if kind == "eligibility":
            rows = ManufacturingEligibilityRecord.objects.all()
            return Response(EligibilityRecordSerializer(rows, many=True).data)
        if kind in RegisterRecord.Kind.values:
            rows = RegisterRecord.objects.filter(kind=kind)
            return Response(RegisterRecordSerializer(rows, many=True).data)
        if kind in {"monitoring", "corrective"}:
            rows = MonitoringRecord.objects.filter(kind=kind)
            return Response(MonitoringRecordSerializer(rows, many=True).data)
        if kind == "appeals":
            from manufacturing.views import AppealView
            return Response([AppealView.serialize(row) for row in ManufacturingAppeal.objects.all()])
        raise ValidationError({"kind": "Choose a read-only regulator register."})
