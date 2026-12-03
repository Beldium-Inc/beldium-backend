import csv
import io
import json
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import AccountAuditEvent, User
from ecosystem.models import Rfq, Transaction, TransactionStageEvent
from finance.models import Invoice, Payment
from mining.models import MineSite
from organisations.models import Organisation, OrganisationMembership


class TransactionEvidenceExportTests(APITestCase):
    def setUp(self):
        self.seller = Organisation.objects.create(name="Seller", organisation_type="mining_company")
        self.buyer = Organisation.objects.create(name="Buyer", organisation_type="market_participant")
        self.other = Organisation.objects.create(name="Other", organisation_type="mining_company")
        self.site = MineSite.objects.create(organisation=self.seller, name="Site", mineral="Lithium")
        self.rfq = Rfq.objects.create(
            buyer_organisation=self.buyer, seller_organisation=self.seller,
            mineral="Lithium", quantity_requested=10,
        )
        self.transaction = Transaction.objects.create(
            rfq=self.rfq, mine_site=self.site, buyer_organisation=self.buyer,
            seller_organisation=self.seller, mineral="Lithium", committed_tonnes=10,
        )
        TransactionStageEvent.objects.create(
            transaction=self.transaction, stage="rfq_received", note="Evidence checked",
        )
        self.admin = User.objects.create_user("admin@example.com", "Password-2026!")
        self.beldium_staff = User.objects.create_user("beldium@example.com", "Password-2026!")
        self.beldium_staff.is_staff = True
        self.beldium_staff.save(update_fields=["is_staff"])
        self.staff = User.objects.create_user("staff@example.com", "Password-2026!")
        self.outsider = User.objects.create_user("outsider@example.com", "Password-2026!")
        OrganisationMembership.objects.create(organisation=self.seller, user=self.admin, role="admin")
        OrganisationMembership.objects.create(organisation=self.seller, user=self.staff, role="member")
        OrganisationMembership.objects.create(organisation=self.other, user=self.outsider, role="admin")
        self.url = reverse("ecosystem-transaction-evidence-export", args=[self.transaction.id])

    def test_staff_can_export_json_and_csv_with_full_evidence_and_each_is_logged(self):
        self.client.force_authenticate(self.beldium_staff)
        self.transaction.advance_stage("aggregation", actor=self.admin, note="Evidence checked")
        invoice = Invoice.objects.create(
            seller_organisation=self.seller, buyer_organisation=self.buyer,
            transaction_reference=self.transaction.reference, amount=Decimal("100.00"), status="issued",
        )
        Payment.objects.create(invoice=invoice, amount=Decimal("25.00"), status="cleared", received_at=timezone.now())
        AccountAuditEvent.objects.create(
            actor=self.admin, event_type="ecosystem.transaction_updated",
            metadata={"transaction_id": str(self.transaction.id), "note": "=SUM(1,1)"},
        )
        json_response = self.client.get(self.url)
        self.assertEqual(json_response.status_code, 200)
        self.assertIn("attachment", json_response["Content-Disposition"])
        self.assertIn(self.transaction.reference, json_response.content.decode())
        self.assertIn("Evidence checked", json_response.content.decode())
        evidence = json.loads(json_response.content)
        self.assertIn("platform_fee_amount", evidence["transaction"])
        self.assertEqual(evidence["stage_events"][-1]["actor_role"], "admin")
        self.assertEqual(evidence["stage_events"][-1]["actor_role_source"], "at_event")
        self.assertEqual(evidence["invoice"]["amount"], "100.00")
        self.assertEqual(evidence["payments"][0]["status"], "cleared")
        self.assertEqual(evidence["invoice"]["amount_paid"], "25.00")
        self.assertEqual(evidence["invoice"]["balance"], "75.00")
        self.assertEqual(evidence["invoice"]["status"], "partially_paid")
        self.assertEqual(evidence["audit_log"][0]["event_type"], "ecosystem.transaction_updated")
        csv_response = self.client.get(self.url, {"file_format": "csv"})
        self.assertEqual(csv_response.status_code, 200)
        rows = list(csv.reader(io.StringIO(csv_response.content.decode())))
        self.assertEqual(rows[0], ["section", "field", "value"])
        self.assertTrue(any(row[1] == "reference" and row[2] == self.transaction.reference for row in rows))
        self.assertTrue(any(row[0] == "audit_log_1" and row[1] == "metadata" and "=SUM" in row[2] for row in rows))
        self.assertEqual(AccountAuditEvent.objects.filter(
            event_type="ecosystem.transaction_evidence_exported", actor=self.beldium_staff,
        ).count(), 2)

    def test_company_admin_member_and_wrong_organisation_cannot_export(self):
        for user in (self.admin, self.staff, self.outsider):
            with self.subTest(user=user.email):
                self.client.force_authenticate(user)
                self.assertIn(self.client.get(self.url).status_code, (403, 404))
        self.assertFalse(AccountAuditEvent.objects.filter(
            event_type="ecosystem.transaction_evidence_exported",
        ).exists())

    def test_invalid_format_is_not_logged(self):
        self.client.force_authenticate(self.beldium_staff)
        self.assertEqual(self.client.get(self.url, {"file_format": "pdf"}).status_code, 400)
        self.assertFalse(AccountAuditEvent.objects.filter(
            event_type="ecosystem.transaction_evidence_exported",
        ).exists())

    def test_verified_compliance_reviewer_can_export(self):
        partner = Organisation.objects.create(
            name="Compliance Desk", organisation_type="compliance_partner",
            verification_status="verified",
        )
        reviewer = User.objects.create_user("reviewer@example.com", "Password-2026!")
        OrganisationMembership.objects.create(organisation=partner, user=reviewer, role="reviewer")
        self.transaction.compliance_partners.add(partner)
        self.client.force_authenticate(reviewer)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_verified_partner_cannot_export_unlinked_transaction(self):
        partner = Organisation.objects.create(
            name="Unlinked Compliance", organisation_type="compliance_partner",
            verification_status="verified",
        )
        reviewer = User.objects.create_user("unlinked@example.com", "Password-2026!")
        OrganisationMembership.objects.create(organisation=partner, user=reviewer, role="reviewer")
        other_transaction = Transaction.objects.create(
            rfq=self.rfq, mine_site=self.site, buyer_organisation=self.buyer,
            seller_organisation=self.seller, mineral="Lithium", committed_tonnes=5,
        )
        other_transaction.compliance_partners.add(partner)
        self.client.force_authenticate(reviewer)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(reverse("ecosystem-transaction-evidence-export", args=[other_transaction.id])).status_code, 200)
        today = timezone.localdate().isoformat()
        response = self.client.get(reverse("ecosystem-transaction-evidence-export-range"), {
            "start_date": today, "end_date": today,
        })
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual({row[0] for row in rows[1:]}, {other_transaction.reference})

    def test_range_csv_includes_all_transactions_and_logs_once(self):
        another = Transaction.objects.create(
            rfq=self.rfq, mine_site=self.site, buyer_organisation=self.buyer,
            seller_organisation=self.seller, mineral="Lithium", committed_tonnes=5,
        )
        self.client.force_authenticate(self.beldium_staff)
        today = timezone.localdate().isoformat()
        url = reverse("ecosystem-transaction-evidence-export-range")
        response = self.client.get(url, {"start_date": today, "end_date": today})
        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0], ["transaction_reference", "section", "field", "value"])
        self.assertEqual({row[0] for row in rows[1:]}, {self.transaction.reference, another.reference})
        self.assertEqual(AccountAuditEvent.objects.filter(
            event_type="ecosystem.transaction_evidence_range_exported",
        ).count(), 1)
        self.assertEqual(self.client.get(url, {"start_date": today, "end_date": "bad"}).status_code, 400)
        self.assertEqual(AccountAuditEvent.objects.filter(
            event_type="ecosystem.transaction_evidence_range_exported",
        ).count(), 1)

    def test_company_admin_cannot_export_range(self):
        self.client.force_authenticate(self.admin)
        url = reverse("ecosystem-transaction-evidence-export-range")
        self.assertEqual(self.client.get(url, {
            "start_date": (timezone.localdate() - timedelta(days=1)).isoformat(),
            "end_date": timezone.localdate().isoformat(),
        }).status_code, 403)

    def test_range_is_limited_to_92_calendar_days(self):
        self.client.force_authenticate(self.beldium_staff)
        url = reverse("ecosystem-transaction-evidence-export-range")
        today = timezone.localdate()
        self.assertEqual(self.client.get(url, {
            "start_date": (today - timedelta(days=91)).isoformat(),
            "end_date": today.isoformat(),
        }).status_code, 200)
        self.assertEqual(self.client.get(url, {
            "start_date": (today - timedelta(days=92)).isoformat(),
            "end_date": today.isoformat(),
        }).status_code, 400)
