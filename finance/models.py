"""Settlement and invoicing domain.

``marketplace.MarketplaceOrder`` already carries a lightweight
``payment_status`` for its own buy-now flow; this app is the fuller
settlement ledger for the cross-domain transaction spine in ``ecosystem`` —
an ``Invoice`` raised against a ``Transaction`` and the ``Payment`` rows
received against it. It keeps the same status vocabulary shape
(pending/paid/...) so a dashboard summing "outstanding" across both concepts
reads consistently.

``Invoice`` has no hard FK to ``ecosystem.Transaction`` — it only carries the
transaction's reference string — so this app has no import-time dependency on
``ecosystem``. The FK lives the other way round instead
(``ecosystem.Transaction.finance_invoice``), which is the direction the
dashboard actually queries.
"""
import secrets

from django.conf import settings
from decimal import Decimal, ROUND_HALF_UP
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction as db_transaction
from django.utils import timezone

from common.models import TimeStampedModel


def invoice_reference():
    return f"INV-{timezone.now().year}-{secrets.token_hex(4).upper()}"


def payment_reference():
    return f"PMT-{timezone.now().year}-{secrets.token_hex(4).upper()}"


class InvoiceStatus(models.TextChoices):
    DRAFT = "draft", "Draft"
    ISSUED = "issued", "Issued"
    PARTIALLY_PAID = "partially_paid", "Partially paid"
    PAID = "paid", "Paid"
    OVERDUE = "overdue", "Overdue"
    DISPUTED = "disputed", "Disputed"
    CANCELLED = "cancelled", "Cancelled"


class PaymentMethod(models.TextChoices):
    BANK_TRANSFER = "bank_transfer", "Bank transfer"
    LETTER_OF_CREDIT = "letter_of_credit", "Letter of credit"
    ESCROW = "escrow", "Escrow"
    CARD = "card", "Card"
    CASH = "cash", "Cash"
    OTHER = "other", "Other"


class PaymentStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    CLEARED = "cleared", "Cleared"
    FAILED = "failed", "Failed"
    REVERSED = "reversed", "Reversed"


class PlatformFeeRate(TimeStampedModel):
    """Append-only fee policy; each issued record keeps its chosen version."""
    version = models.PositiveIntegerField(unique=True)
    rate_percent = models.DecimalField(max_digits=7, decimal_places=4, validators=[MinValueValidator(0)])
    effective_from = models.DateTimeField(db_index=True)
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-effective_from", "-version"]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValueError("Fee rate versions are append only.")
        return super().save(*args, **kwargs)

    @classmethod
    def current(cls):
        return cls.objects.filter(effective_from__lte=timezone.now()).first()


def fee_amount(base, rate_percent):
    return (Decimal(base) * Decimal(rate_percent) / Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP,
    )


class Invoice(TimeStampedModel):
    reference = models.CharField(max_length=50, unique=True, default=invoice_reference, editable=False)
    seller_organisation = models.ForeignKey(
        "organisations.Organisation", on_delete=models.PROTECT, related_name="invoices_issued"
    )
    buyer_organisation = models.ForeignKey(
        "organisations.Organisation", on_delete=models.PROTECT, related_name="invoices_received"
    )
    transaction_reference = models.CharField(max_length=50, blank=True, db_index=True)
    description = models.CharField(max_length=255, blank=True)
    amount = models.DecimalField(max_digits=15, decimal_places=2, validators=[MinValueValidator(0)])
    platform_fee_rate = models.ForeignKey(
        PlatformFeeRate, on_delete=models.PROTECT, null=True, blank=True, related_name="invoices",
    )
    platform_fee_percent = models.DecimalField(max_digits=7, decimal_places=4, null=True, blank=True)
    platform_fee_amount = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    platform_fee_base_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    platform_fee_payer = models.ForeignKey(
        "organisations.Organisation", on_delete=models.PROTECT, null=True, blank=True,
        related_name="platform_fee_invoices",
    )
    platform_fee_fixed_at = models.DateTimeField(null=True, blank=True)
    currency = models.CharField(max_length=3, default="USD")
    advance_percent = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=20, choices=InvoiceStatus.choices, default=InvoiceStatus.DRAFT, db_index=True)
    issued_at = models.DateTimeField(null=True, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.reference

    @property
    def amount_paid(self):
        """Confirmed money only: payments that have cleared."""
        total = self.payments.filter(status=PaymentStatus.CLEARED).aggregate(models.Sum("amount"))["amount__sum"]
        return Decimal(total or 0).quantize(Decimal("0.01"))

    @property
    def balance(self):
        """Amount minus confirmed payments. Overpayment is refused on write, so this is never negative."""
        return self.amount - self.amount_paid

    @property
    def amount_outstanding(self):
        return max(self.balance, Decimal("0.00"))

    @property
    def age_days(self):
        """Whole days since the invoice was issued (created, if never issued)."""
        start = self.issued_at or self.created_at
        return max((timezone.now() - start).days, 0) if start else None

    @property
    def days_overdue(self):
        if not self.due_at or self.due_at >= timezone.now():
            return 0
        return (timezone.now() - self.due_at).days

    def refresh_status(self):
        """Recompute status from confirmed payments. Called after each payment write.

        Draft, cancelled and disputed invoices keep their status: a person put
        them there and only a person takes them out.
        """
        if self.status in {InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT, InvoiceStatus.DISPUTED}:
            return
        paid = self.amount_paid
        if self.amount > 0 and paid >= self.amount:
            self.status = InvoiceStatus.PAID
            self.paid_at = self.paid_at or timezone.now()
        else:
            # A reversed payment can take a paid invoice back, so clear paid_at.
            self.paid_at = None
            if paid > 0:
                self.status = InvoiceStatus.PARTIALLY_PAID
            elif self.due_at and self.due_at < timezone.now():
                self.status = InvoiceStatus.OVERDUE
            else:
                self.status = InvoiceStatus.ISSUED
        self.save(update_fields=["status", "paid_at", "updated_at"])


class Payment(TimeStampedModel):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="payments")
    reference = models.CharField(max_length=50, unique=True, default=payment_reference, editable=False)
    amount = models.DecimalField(max_digits=15, decimal_places=2, validators=[MinValueValidator(0)])
    currency = models.CharField(max_length=3, default="USD")
    method = models.CharField(max_length=20, choices=PaymentMethod.choices, default=PaymentMethod.BANK_TRANSFER)
    external_reference = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=20, choices=PaymentStatus.choices, default=PaymentStatus.PENDING, db_index=True)
    received_at = models.DateTimeField(null=True, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.reference

    def check_against_invoice(self, invoice):
        """Refuse a payment the invoice cannot take: wrong currency, cancelled invoice, or overpayment."""
        if (self.currency or "").upper() != (invoice.currency or "").upper():
            raise ValidationError({
                "currency": f"Payment is in {self.currency} but invoice {invoice.reference} is in {invoice.currency}.",
            })
        if invoice.status == InvoiceStatus.CANCELLED:
            raise ValidationError({"invoice": f"Invoice {invoice.reference} is cancelled and cannot take payments."})
        if self.status == PaymentStatus.CLEARED:
            others = invoice.payments.filter(status=PaymentStatus.CLEARED)
            if self.pk:
                others = others.exclude(pk=self.pk)
            already = others.aggregate(models.Sum("amount"))["amount__sum"] or Decimal("0.00")
            balance = invoice.amount - already
            if Decimal(self.amount) > balance:
                raise ValidationError({
                    "amount": f"Payment of {self.amount} {invoice.currency} is more than the balance due "
                              f"({max(balance, Decimal('0.00'))} {invoice.currency}) on invoice {invoice.reference}.",
                })

    def save(self, *args, **kwargs):
        # Lock the invoice so two payments recorded at once cannot both fit the same balance.
        with db_transaction.atomic():
            invoice = Invoice.objects.select_for_update().get(pk=self.invoice_id)
            self.amount = Decimal(self.amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            self.check_against_invoice(invoice)
            super().save(*args, **kwargs)
            invoice.refresh_status()
