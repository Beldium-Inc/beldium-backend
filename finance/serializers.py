from rest_framework import serializers
from django.core.exceptions import ValidationError as DjangoValidationError

from finance.models import Invoice, Payment, PaymentStatus


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = [
            "id", "invoice", "reference", "amount", "currency", "method",
            "external_reference", "status", "received_at", "recorded_by",
            "notes", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "reference", "recorded_by", "created_at", "updated_at"]
        extra_kwargs = {"currency": {"required": False}}

    def validate(self, attrs):
        """Run the same overpayment and currency checks as the model, so the API answers 400 with a clear field."""
        instance = self.instance
        invoice = attrs.get("invoice") or (instance.invoice if instance else None)
        if invoice is None:
            return attrs
        if instance is not None and "invoice" in attrs and attrs["invoice"].pk != instance.invoice_id:
            raise serializers.ValidationError({"invoice": "A payment cannot be moved to another invoice."})
        candidate = Payment(
            pk=instance.pk if instance else None,
            invoice=invoice,
            amount=attrs.get("amount", instance.amount if instance else None),
            # An omitted currency means the invoice's own currency.
            currency=attrs.get("currency", instance.currency if instance else invoice.currency),
            # The view records new payments as cleared, so check them as cleared.
            status=attrs.get("status", instance.status if instance else PaymentStatus.CLEARED),
        )
        if instance is None:
            candidate.status = PaymentStatus.CLEARED
        try:
            candidate.check_against_invoice(invoice)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict)
        if instance is None:
            attrs["currency"] = candidate.currency
        return attrs


class InvoiceSerializer(serializers.ModelSerializer):
    amount_paid = serializers.DecimalField(max_digits=15, decimal_places=2, read_only=True)
    amount_outstanding = serializers.DecimalField(max_digits=15, decimal_places=2, read_only=True)
    balance = serializers.DecimalField(max_digits=15, decimal_places=2, read_only=True)
    age_days = serializers.IntegerField(read_only=True)
    days_overdue = serializers.IntegerField(read_only=True)
    payments = PaymentSerializer(many=True, read_only=True)
    seller_organisation_name = serializers.CharField(source="seller_organisation.name", read_only=True)
    buyer_organisation_name = serializers.CharField(source="buyer_organisation.name", read_only=True)

    class Meta:
        model = Invoice
        fields = [
            "id", "reference", "seller_organisation", "seller_organisation_name",
            "buyer_organisation", "buyer_organisation_name", "transaction_reference",
            "description", "amount", "platform_fee_rate", "platform_fee_percent", "platform_fee_base_amount",
            "platform_fee_amount", "platform_fee_payer", "platform_fee_fixed_at",
            "currency", "advance_percent", "status",
            "issued_at", "due_at", "paid_at", "notes", "amount_paid",
            "amount_outstanding", "balance", "age_days", "days_overdue", "payments", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "reference", "platform_fee_rate", "platform_fee_percent", "platform_fee_base_amount", "platform_fee_amount", "platform_fee_payer", "platform_fee_fixed_at", "status", "paid_at", "created_at", "updated_at"]

    def validate(self, attrs):
        """An invoice cannot be cut below what has already been paid, or change currency once paid against."""
        instance = self.instance
        if instance is not None:
            for field in ("seller_organisation", "buyer_organisation"):
                if field in attrs and attrs[field].pk != getattr(instance, field + "_id"):
                    raise serializers.ValidationError({field: "An invoice's organisations cannot be changed."})
            if "amount" in attrs and attrs["amount"] < instance.amount_paid:
                raise serializers.ValidationError(
                    {"amount": f"Amount cannot be below the {instance.amount_paid} already paid."}
                )
            if "currency" in attrs and attrs["currency"] != instance.currency and instance.payments.exists():
                raise serializers.ValidationError({"currency": "Currency cannot change once payments exist."})
        return attrs
