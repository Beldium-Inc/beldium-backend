from django.utils import timezone
from collections import OrderedDict
from decimal import Decimal

from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import PermissionDenied

from finance.models import Invoice, InvoiceStatus, Payment
from finance.permissions import IsFinanceParticipant, can_write_for_seller, party_organisation_ids
from finance.serializers import InvoiceSerializer, PaymentSerializer
from organisations.access import is_regulator as _is_regulator


class InvoiceViewSet(viewsets.ModelViewSet):
    serializer_class = InvoiceSerializer
    permission_classes = [IsAuthenticated, IsFinanceParticipant]

    def get_queryset(self):
        user = self.request.user
        qs = Invoice.objects.select_related("seller_organisation", "buyer_organisation").prefetch_related("payments")
        if user.is_staff or user.is_superuser or _is_regulator(user):
            return qs
        org_ids = party_organisation_ids(user)
        return qs.filter(models_q(org_ids))

    def perform_create(self, serializer):
        seller_id = serializer.validated_data["seller_organisation"].id
        if not can_write_for_seller(self.request.user, seller_id):
            raise PermissionDenied("Only seller finance administrators or Beldium staff may issue invoices.")
        serializer.save(created_by=self.request.user, status=InvoiceStatus.ISSUED, issued_at=timezone.now())

    @action(detail=False, methods=["get"], url_path="outstanding")
    def outstanding(self, request):
        """Invoices that still have a balance, oldest first, with balance and age.

        Same visibility as the invoice list. Optional ``?currency=USD``.
        Totals are per currency because balances in different currencies cannot be added.
        """
        qs = self.get_queryset().exclude(
            status__in=[InvoiceStatus.DRAFT, InvoiceStatus.PAID, InvoiceStatus.CANCELLED]
        )
        currency = request.query_params.get("currency")
        if currency:
            qs = qs.filter(currency=currency.upper())
        rows = [inv for inv in qs.order_by("issued_at", "created_at") if inv.balance > 0]
        totals = OrderedDict()
        for inv in rows:
            totals[inv.currency] = totals.get(inv.currency, Decimal("0.00")) + inv.balance
        page = self.paginate_queryset(rows)
        data = self.get_serializer(page if page is not None else rows, many=True).data
        payload = OrderedDict(
            count=len(rows),
            totals_by_currency={cur: str(total) for cur, total in totals.items()},
            results=data,
        )
        return Response(payload)


class PaymentViewSet(viewsets.ModelViewSet):
    serializer_class = PaymentSerializer
    permission_classes = [IsAuthenticated, IsFinanceParticipant]

    def get_queryset(self):
        user = self.request.user
        qs = Payment.objects.select_related("invoice")
        if user.is_staff or user.is_superuser or _is_regulator(user):
            return qs
        org_ids = party_organisation_ids(user)
        return qs.filter(models_q(org_ids, prefix="invoice__"))

    def perform_create(self, serializer):
        invoice = serializer.validated_data["invoice"]
        if not can_write_for_seller(self.request.user, invoice.seller_organisation_id):
            raise PermissionDenied("Only seller finance administrators or Beldium staff may record payments.")
        serializer.save(recorded_by=self.request.user, status="cleared", received_at=timezone.now())


def models_q(org_ids, prefix=""):
    from django.db.models import Q

    return Q(**{f"{prefix}seller_organisation_id__in": org_ids}) | Q(**{f"{prefix}buyer_organisation_id__in": org_ids})
