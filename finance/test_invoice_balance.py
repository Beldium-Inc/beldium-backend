"""B2 (OR-009): balance, part paid / paid status, overpayment and currency refusals, outstanding list."""
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from finance.models import Invoice, InvoiceStatus, Payment, PaymentStatus
from organisations.models import Organisation, OrganisationMembership


class InvoiceBalanceTests(APITestCase):
    def setUp(self):
        self.seller = Organisation.objects.create(name="Seller", organisation_type="mining_company")
        self.buyer = Organisation.objects.create(name="Buyer", organisation_type="market_participant")
        self.other = Organisation.objects.create(name="Other", organisation_type="mining_company")
        self.seller_user = User.objects.create_user("seller@example.com", "Password-2026!")
        self.buyer_user = User.objects.create_user("buyer@example.com", "Password-2026!")
        self.other_user = User.objects.create_user("other@example.com", "Password-2026!")
        OrganisationMembership.objects.create(organisation=self.seller, user=self.seller_user, role="admin")
        OrganisationMembership.objects.create(organisation=self.buyer, user=self.buyer_user, role="admin")
        OrganisationMembership.objects.create(organisation=self.other, user=self.other_user, role="admin")
        self.invoice = self.make_invoice("1000.00")

    def make_invoice(self, amount, **extra):
        defaults = dict(
            seller_organisation=self.seller, buyer_organisation=self.buyer, amount=Decimal(amount),
            status=InvoiceStatus.ISSUED, issued_at=timezone.now() - timedelta(days=10),
            due_at=timezone.now() + timedelta(days=20),
        )
        defaults.update(extra)
        return Invoice.objects.create(**defaults)

    def pay(self, invoice, amount, status=PaymentStatus.CLEARED):
        return Payment.objects.create(invoice=invoice, amount=Decimal(amount), status=status,
                                      currency=invoice.currency, received_at=timezone.now())

    # -- status and balance -------------------------------------------------

    def test_part_payment_then_full_payment_moves_status_on_its_own(self):
        self.assertEqual(self.invoice.balance, Decimal("1000.00"))
        self.pay(self.invoice, "400.00")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, InvoiceStatus.PARTIALLY_PAID)
        self.assertEqual(self.invoice.amount_paid, Decimal("400.00"))
        self.assertEqual(self.invoice.balance, Decimal("600.00"))
        self.assertIsNone(self.invoice.paid_at)
        self.pay(self.invoice, "600.00")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, InvoiceStatus.PAID)
        self.assertEqual(self.invoice.balance, Decimal("0.00"))
        self.assertIsNotNone(self.invoice.paid_at)

    def test_only_confirmed_payments_count(self):
        self.pay(self.invoice, "300.00", status=PaymentStatus.PENDING)
        self.pay(self.invoice, "200.00", status=PaymentStatus.FAILED)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.balance, Decimal("1000.00"))
        self.assertEqual(self.invoice.status, InvoiceStatus.ISSUED)

    def test_reversing_a_payment_takes_the_invoice_back(self):
        payment = self.pay(self.invoice, "1000.00")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, InvoiceStatus.PAID)
        payment.status = PaymentStatus.REVERSED
        payment.save()
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, InvoiceStatus.ISSUED)
        self.assertIsNone(self.invoice.paid_at)
        self.assertEqual(self.invoice.balance, Decimal("1000.00"))

    def test_unpaid_past_due_invoice_is_overdue_and_cancelled_is_left_alone(self):
        late = self.make_invoice("500.00", due_at=timezone.now() - timedelta(days=3))
        late.refresh_status()
        self.assertEqual(late.status, InvoiceStatus.OVERDUE)
        self.assertEqual(late.days_overdue, 3)
        cancelled = self.make_invoice("500.00", status=InvoiceStatus.CANCELLED)
        cancelled.refresh_status()
        self.assertEqual(cancelled.status, InvoiceStatus.CANCELLED)

    # -- overpayment and currency -------------------------------------------

    def test_overpayment_is_refused_in_the_model(self):
        self.pay(self.invoice, "900.00")
        with self.assertRaises(ValidationError):
            self.pay(self.invoice, "100.01")
        self.assertEqual(self.invoice.payments.count(), 1)

    def test_overpayment_is_refused_by_the_api_with_the_balance_in_the_message(self):
        self.client.force_authenticate(self.seller_user)
        url = reverse("finance-payment-list")
        ok = self.client.post(url, {"invoice": str(self.invoice.id), "amount": "700.00"}, format="json")
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(ok.json()["currency"], "USD")
        over = self.client.post(url, {"invoice": str(self.invoice.id), "amount": "300.01"}, format="json")
        self.assertEqual(over.status_code, 400)
        self.assertIn("300.00", str(over.json()["error"]["details"]["amount"]))
        self.assertEqual(self.invoice.payments.count(), 1)
        exact = self.client.post(url, {"invoice": str(self.invoice.id), "amount": "300.00"}, format="json")
        self.assertEqual(exact.status_code, 201)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, InvoiceStatus.PAID)

    def test_raising_a_pending_payment_to_cleared_cannot_overpay(self):
        self.pay(self.invoice, "800.00")
        pending = self.pay(self.invoice, "300.00", status=PaymentStatus.PENDING)
        self.client.force_authenticate(self.seller_user)
        response = self.client.patch(
            reverse("finance-payment-detail", args=[pending.id]), {"status": "cleared"}, format="json",
        )
        self.assertEqual(response.status_code, 400)
        pending.refresh_from_db()
        self.assertEqual(pending.status, PaymentStatus.PENDING)

    def test_currency_mismatch_is_refused(self):
        with self.assertRaises(ValidationError):
            Payment.objects.create(invoice=self.invoice, amount=Decimal("10.00"), currency="EUR",
                                   status=PaymentStatus.CLEARED)
        self.client.force_authenticate(self.seller_user)
        response = self.client.post(
            reverse("finance-payment-list"),
            {"invoice": str(self.invoice.id), "amount": "10.00", "currency": "EUR"}, format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("currency", response.json()["error"]["details"])
        self.assertEqual(self.invoice.payments.count(), 0)

    def test_omitted_currency_takes_the_invoice_currency(self):
        eur = self.make_invoice("100.00", currency="EUR")
        self.client.force_authenticate(self.seller_user)
        response = self.client.post(
            reverse("finance-payment-list"), {"invoice": str(eur.id), "amount": "40.00"}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["currency"], "EUR")

    def test_cancelled_invoice_takes_no_payment(self):
        cancelled = self.make_invoice("100.00", status=InvoiceStatus.CANCELLED)
        with self.assertRaises(ValidationError):
            self.pay(cancelled, "10.00")

    def test_invoice_cannot_be_cut_below_what_was_paid(self):
        self.pay(self.invoice, "600.00")
        self.client.force_authenticate(self.seller_user)
        response = self.client.patch(
            reverse("finance-invoice-detail", args=[self.invoice.id]), {"amount": "500.00"}, format="json",
        )
        self.assertEqual(response.status_code, 400)

    # -- API fields and outstanding list ------------------------------------

    def test_invoice_api_shows_balance_and_age(self):
        self.pay(self.invoice, "250.00")
        self.client.force_authenticate(self.buyer_user)
        data = self.client.get(reverse("finance-invoice-detail", args=[self.invoice.id])).json()
        self.assertEqual(data["balance"], "750.00")
        self.assertEqual(data["amount_paid"], "250.00")
        self.assertEqual(data["status"], "partially_paid")
        self.assertEqual(data["age_days"], 10)

    def test_outstanding_lists_only_invoices_with_a_balance_oldest_first(self):
        self.pay(self.invoice, "400.00")
        older = self.make_invoice("200.00", issued_at=timezone.now() - timedelta(days=40),
                                  due_at=timezone.now() - timedelta(days=10))
        older.refresh_status()
        paid = self.make_invoice("50.00")
        self.pay(paid, "50.00")
        self.make_invoice("75.00", status=InvoiceStatus.DRAFT)
        self.make_invoice("75.00", status=InvoiceStatus.CANCELLED)
        self.make_invoice("10.00", currency="EUR")
        self.client.force_authenticate(self.seller_user)
        data = self.client.get(reverse("finance-invoice-outstanding")).json()
        self.assertEqual([row["reference"] for row in data["results"][:2]], [older.reference, self.invoice.reference])
        self.assertEqual(data["count"], 3)
        self.assertEqual(data["totals_by_currency"], {"USD": "800.00", "EUR": "10.00"})
        self.assertEqual(data["results"][0]["balance"], "200.00")
        self.assertEqual(data["results"][0]["age_days"], 40)
        self.assertEqual(data["results"][0]["days_overdue"], 10)
        only_usd = self.client.get(reverse("finance-invoice-outstanding"), {"currency": "usd"}).json()
        self.assertEqual(only_usd["count"], 2)

    def test_outstanding_is_scoped_to_the_callers_organisations(self):
        self.client.force_authenticate(self.other_user)
        data = self.client.get(reverse("finance-invoice-outstanding")).json()
        self.assertEqual(data["count"], 0)
        self.client.force_authenticate(self.buyer_user)
        self.assertEqual(self.client.get(reverse("finance-invoice-outstanding")).json()["count"], 1)

    def test_outstanding_requires_sign_in(self):
        self.assertEqual(self.client.get(reverse("finance-invoice-outstanding")).status_code, 401)

    def test_only_seller_finance_roles_or_staff_can_issue_invoice(self):
        viewer = User.objects.create_user("viewer@example.com", "Password-2026!")
        OrganisationMembership.objects.create(organisation=self.seller, user=viewer, role="read_only")
        partner = Organisation.objects.create(
            name="Finance Partner", organisation_type="compliance_partner", verification_status="verified",
        )
        reviewer = User.objects.create_user("reviewer@example.com", "Password-2026!")
        OrganisationMembership.objects.create(organisation=partner, user=reviewer, role="reviewer")
        payload = {
            "seller_organisation": str(self.seller.id),
            "buyer_organisation": str(self.buyer.id), "amount": "100.00",
        }
        for user in (self.buyer_user, self.other_user, viewer, reviewer):
            with self.subTest(user=user.email):
                self.client.force_authenticate(user)
                self.assertEqual(self.client.post(reverse("finance-invoice-list"), payload, format="json").status_code, 403)
        self.client.force_authenticate(self.seller_user)
        self.assertEqual(self.client.post(reverse("finance-invoice-list"), payload, format="json").status_code, 201)
        staff = User.objects.create_user("finance-staff@example.com", "Password-2026!", is_staff=True)
        self.client.force_authenticate(staff)
        self.assertEqual(self.client.post(reverse("finance-invoice-list"), payload, format="json").status_code, 201)

    def test_buyer_wrong_company_and_seller_viewer_cannot_record_payment(self):
        viewer = User.objects.create_user("viewer@example.com", "Password-2026!")
        OrganisationMembership.objects.create(organisation=self.seller, user=viewer, role="read_only")
        payload = {"invoice": str(self.invoice.id), "amount": "10.00"}
        for user in (self.buyer_user, self.other_user, viewer):
            with self.subTest(user=user.email):
                self.client.force_authenticate(user)
                self.assertEqual(self.client.post(reverse("finance-payment-list"), payload, format="json").status_code, 403)
        self.assertFalse(self.invoice.payments.exists())

    def test_invoice_parties_cannot_be_changed_after_creation(self):
        self.client.force_authenticate(self.seller_user)
        for field, organisation in (("seller_organisation", self.other), ("buyer_organisation", self.other)):
            with self.subTest(field=field):
                response = self.client.patch(
                    reverse("finance-invoice-detail", args=[self.invoice.id]),
                    {field: str(organisation.id)}, format="json",
                )
                self.assertEqual(response.status_code, 400)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.seller_organisation_id, self.seller.id)
        self.assertEqual(self.invoice.buyer_organisation_id, self.buyer.id)
