import csv
import json
from datetime import date

from django.db.models import Q, Sum
from django.http import HttpResponse
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ecosystem.models import (
    BatchStage,
    Commitment,
    LifecycleStage,
    LogisticsMove,
    MaterialBatch,
    Rfq,
    RfqStatus,
    Transaction,
    TransactionStageEvent,
    stage_index,
)
from ecosystem.evidence_export import build_evidence, can_export, verified_compliance_partner_ids
from ecosystem.permissions import IsEcosystemParticipant, visible_organisation_filter
from accounts.audit import record_account_event
from ecosystem.serializers import (
    CommitmentSerializer,
    LogisticsMoveSerializer,
    MaterialBatchSerializer,
    RfqSerializer,
    StageAdvanceSerializer,
    TransactionListSerializer,
    TransactionSerializer,
)
from finance.models import Invoice, InvoiceStatus


def _org_filter(user, buyer_field="buyer_organisation_id", seller_field="seller_organisation_id"):
    org_ids = visible_organisation_filter(user)
    if org_ids is None:
        return Q()
    return Q(**{f"{buyer_field}__in": org_ids}) | Q(**{f"{seller_field}__in": org_ids})


def _transaction_queryset(user):
    qs = Transaction.objects.select_related(
        "rfq", "mine_site", "buyer_organisation", "seller_organisation"
    ).prefetch_related("stage_events", "batches", "logistics_moves")
    org_ids = visible_organisation_filter(user)
    if org_ids is None:
        return qs
    return qs.filter(_org_filter(user) | Q(mine_site__organisation_id__in=org_ids))


def _evidence_csv_rows(evidence):
    def safe(value):
        value = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
        text = "" if value is None else str(value)
        return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text

    for section, items in evidence.items():
        if isinstance(items, dict):
            for field, value in items.items():
                yield section, field, safe(value)
        elif isinstance(items, list):
            for index, item in enumerate(items, 1):
                for field, value in item.items():
                    yield f"{section}_{index}", field, safe(value)


class RfqViewSet(viewsets.ModelViewSet):
    serializer_class = RfqSerializer
    permission_classes = [IsAuthenticated, IsEcosystemParticipant]

    def get_queryset(self):
        qs = Rfq.objects.select_related("buyer_organisation", "seller_organisation")
        return qs.filter(_org_filter(self.request.user))


class TransactionViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, IsEcosystemParticipant]

    def get_serializer_class(self):
        return TransactionListSerializer if self.action == "list" else TransactionSerializer

    def get_queryset(self):
        if self.action in {"evidence_export", "evidence_export_range"} and can_export(self.request.user):
            qs = Transaction.objects.select_related("rfq", "mine_site", "finance_invoice")
            if self.request.user.is_staff or self.request.user.is_superuser:
                return qs
            return qs.filter(compliance_partners__id__in=verified_compliance_partner_ids(self.request.user)).distinct()
        return _transaction_queryset(self.request.user)

    @action(detail=True, methods=["get"], url_path="evidence-export")
    def evidence_export(self, request, pk=None):
        if not can_export(request.user):
            raise PermissionDenied("Only Beldium staff and verified compliance partners may export evidence.")
        transaction = self.get_object()
        if not can_export(request.user, transaction):
            raise PermissionDenied("Your firm is not linked to this transaction.")
        export_format = request.query_params.get("file_format", "json").lower()
        if export_format not in {"json", "csv"}:
            return Response({"detail": "Format must be json or csv."}, status=400)
        evidence = build_evidence(transaction)
        if export_format == "json":
            response = HttpResponse(json.dumps(evidence, ensure_ascii=False), content_type="application/json")
        else:
            response = HttpResponse(content_type="text/csv")
            writer = csv.writer(response)
            writer.writerow(["section", "field", "value"])
            writer.writerows(_evidence_csv_rows(evidence))
        response["Content-Disposition"] = f'attachment; filename="{transaction.reference}-evidence.{export_format}"'
        record_account_event(request, "ecosystem.transaction_evidence_exported",
                             transaction_id=str(transaction.id), format=export_format)
        return response

    @action(detail=False, methods=["get"], url_path="evidence-export-range")
    def evidence_export_range(self, request):
        if not can_export(request.user):
            raise PermissionDenied("Only Beldium staff and verified compliance partners may export evidence.")
        try:
            start_raw = request.query_params["start_date"]
            end_raw = request.query_params["end_date"]
            start_date = date.fromisoformat(start_raw)
            end_date = date.fromisoformat(end_raw)
            if start_raw != start_date.isoformat() or end_raw != end_date.isoformat():
                raise ValueError("Dates must use YYYY-MM-DD")
        except (KeyError, ValueError):
            return Response({"detail": "start_date and end_date must be YYYY-MM-DD."}, status=400)
        if end_date < start_date:
            return Response({"detail": "end_date must be on or after start_date."}, status=400)
        if (end_date - start_date).days >= 92:
            return Response({"detail": "Date range cannot exceed 92 calendar days."}, status=400)
        transactions = self.get_queryset().filter(
            created_at__date__range=(start_date, end_date)
        ).order_by("created_at", "id")
        response = HttpResponse(content_type="text/csv")
        writer = csv.writer(response)
        writer.writerow(["transaction_reference", "section", "field", "value"])
        count = 0
        for transaction in transactions.iterator():
            count += 1
            for section, field, value in _evidence_csv_rows(build_evidence(transaction)):
                writer.writerow([transaction.reference, section, field, value])
        response["Content-Disposition"] = (
            f'attachment; filename="transaction-evidence-{start_date}-{end_date}.csv"'
        )
        record_account_event(
            request, "ecosystem.transaction_evidence_range_exported",
            start_date=start_date.isoformat(), end_date=end_date.isoformat(),
            transaction_count=count, format="csv",
        )
        return response


class TransactionAdvanceStageView(APIView):
    permission_classes = [IsAuthenticated, IsEcosystemParticipant]

    def post(self, request, pk):
        transaction = _transaction_queryset(request.user).get(pk=pk)
        serializer = StageAdvanceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            transaction.advance_stage(
                serializer.validated_data["stage"],
                actor=request.user,
                note=serializer.validated_data.get("note", ""),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response(TransactionSerializer(transaction).data, status=200)


class MaterialBatchViewSet(viewsets.ModelViewSet):
    serializer_class = MaterialBatchSerializer
    permission_classes = [IsAuthenticated, IsEcosystemParticipant]

    def get_queryset(self):
        qs = MaterialBatch.objects.select_related("mine_site", "transaction")
        org_ids = visible_organisation_filter(self.request.user)
        if org_ids is None:
            return qs
        return qs.filter(mine_site__organisation_id__in=org_ids)


class LogisticsMoveViewSet(viewsets.ModelViewSet):
    serializer_class = LogisticsMoveSerializer
    permission_classes = [IsAuthenticated, IsEcosystemParticipant]

    def get_queryset(self):
        qs = LogisticsMove.objects.select_related("transaction", "batch", "carrier_company")
        org_ids = visible_organisation_filter(self.request.user)
        if org_ids is None:
            return qs
        return qs.filter(
            Q(transaction__buyer_organisation_id__in=org_ids)
            | Q(transaction__seller_organisation_id__in=org_ids)
        )


class CommitmentViewSet(viewsets.ModelViewSet):
    serializer_class = CommitmentSerializer
    permission_classes = [IsAuthenticated, IsEcosystemParticipant]

    def get_queryset(self):
        qs = Commitment.objects.select_related("transaction", "mine_site", "transaction__rfq")
        org_ids = visible_organisation_filter(self.request.user)
        if org_ids is None:
            return qs
        return qs.filter(mine_site__organisation_id__in=org_ids)


class EcosystemDashboardView(APIView):
    """Aggregate dashboard shape the Miner Hub prototype's dashboard needs,
    computed live from real querysets rather than hardcoded."""

    permission_classes = [IsAuthenticated, IsEcosystemParticipant]

    def get(self, request):
        user = request.user
        org_ids = visible_organisation_filter(user)

        rfq_qs = Rfq.objects.all()
        tx_qs = _transaction_queryset(user)
        batch_qs = MaterialBatch.objects.select_related("mine_site")
        invoice_qs = Invoice.objects.all()
        event_qs = TransactionStageEvent.objects.select_related("transaction")

        if org_ids is not None:
            rfq_qs = rfq_qs.filter(_org_filter(user))
            batch_qs = batch_qs.filter(mine_site__organisation_id__in=org_ids)
            invoice_qs = invoice_qs.filter(
                Q(seller_organisation_id__in=org_ids) | Q(buyer_organisation_id__in=org_ids)
            )
            event_qs = event_qs.filter(
                Q(transaction__buyer_organisation_id__in=org_ids)
                | Q(transaction__seller_organisation_id__in=org_ids)
                | Q(transaction__mine_site__organisation_id__in=org_ids)
            )

        active_tx = [tx for tx in tx_qs if not tx.is_closed]

        available_inventory = batch_qs.filter(stage=BatchStage.STOCKPILE).aggregate(t=Sum("tonnes"))["t"] or 0
        in_transit = batch_qs.filter(stage=BatchStage.IN_TRANSIT).aggregate(t=Sum("tonnes"))["t"] or 0
        in_processing = batch_qs.filter(stage=BatchStage.PROCESSING).aggregate(t=Sum("tonnes"))["t"] or 0
        export_ready = batch_qs.filter(stage=BatchStage.EXPORT_READY).aggregate(t=Sum("tonnes"))["t"] or 0

        outstanding_invoices = invoice_qs.exclude(status=InvoiceStatus.PAID).exclude(status=InvoiceStatus.CANCELLED)
        outstanding_payments = sum((inv.amount_outstanding for inv in outstanding_invoices), start=0)

        actions_required = []
        for r in rfq_qs.filter(status=RfqStatus.OPEN):
            actions_required.append({
                "id": f"act-rfq-{r.id}",
                "title": f"Respond to {r.reference}",
                "detail": f"{r.buyer_organisation.name} requests {r.quantity_requested} {r.unit} of {r.mineral}.",
                "domain": "marketplace",
                "severity": "high",
                "due_at": r.respond_by,
                "transaction_id": None,
            })
        for tx in active_tx:
            if tx.aggregated_tonnes < tx.committed_tonnes:
                pct = round((tx.aggregated_tonnes / tx.committed_tonnes) * 100) if tx.committed_tonnes else 0
                actions_required.append({
                    "id": f"act-agg-{tx.id}",
                    "title": f"Aggregate {tx.committed_tonnes - tx.aggregated_tonnes} for {tx.reference}",
                    "detail": f"{tx.buyer_organisation.name} commitment is {pct}% aggregated.",
                    "domain": "marketplace",
                    "severity": "medium",
                    "due_at": None,
                    "transaction_id": str(tx.id),
                })
            if tx.stage == LifecycleStage.IN_TRANSIT:
                actions_required.append({
                    "id": f"act-tr-{tx.id}",
                    "title": f"Confirm warehouse receipt for {tx.reference}",
                    "detail": "Bulk consignment en route.",
                    "domain": "logistics",
                    "severity": "medium",
                    "due_at": None,
                    "transaction_id": str(tx.id),
                })
        for inv in outstanding_invoices.filter(status=InvoiceStatus.OVERDUE):
            actions_required.append({
                "id": f"act-pay-{inv.id}",
                "title": f"Chase settlement for {inv.reference}",
                "detail": f"{inv.amount_outstanding} {inv.currency} overdue since {inv.due_at}.",
                "domain": "finance",
                "severity": "high",
                "due_at": inv.due_at,
                "transaction_id": None,
            })

        activity_feed = list(
            event_qs.order_by("-occurred_at")[:20].values(
                "id", "stage", "occurred_at", "note", "transaction__reference", "transaction__mineral"
            )
        )

        # Compliance status folds in the mine site's own compliance_score
        # (already tracked by the existing mining app), not restated here.
        from mining.models import MineSite

        site_qs = MineSite.objects.all()
        if org_ids is not None:
            site_qs = site_qs.filter(organisation_id__in=org_ids)
        site_scores = list(site_qs.values_list("compliance_score", flat=True))
        compliance_status = round(sum(site_scores) / len(site_scores)) if site_scores else None

        data = {
            "compliance_status": compliance_status,
            "active_rfqs": rfq_qs.filter(status=RfqStatus.OPEN).count(),
            "active_supply_commitments": len(active_tx),
            "aggregated_to_date": tx_qs.aggregate(t=Sum("aggregated_tonnes"))["t"] or 0,
            "available_inventory": available_inventory,
            "in_transit": in_transit,
            "in_processing": in_processing,
            "export_ready": export_ready,
            "active_transactions": len(active_tx),
            "outstanding_payments": outstanding_payments,
            "unread_notifications": 0,
            "actions_required": actions_required,
            "action_centre_items": actions_required,
            "live_ecosystem_activity": [
                {
                    "id": str(e["id"]),
                    "at": e["occurred_at"],
                    "stage": e["stage"],
                    "message": e["note"] or f"{e['transaction__mineral']} moved to {e['stage']}",
                    "reference": e["transaction__reference"],
                }
                for e in activity_feed
            ],
        }
        return Response(data)
