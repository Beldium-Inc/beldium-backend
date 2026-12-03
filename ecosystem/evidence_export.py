"""Structured transaction evidence for Beldium staff and vetted partners."""
from django.db.models import Q

from accounts.models import AccountAuditEvent
from finance.models import Invoice
from organisations.models import OrganisationMembership


EXPORT_ROLES = {
    "owner", "admin", "compliance_manager", "mining_compliance_officer",
    "reviewer", "inspector",
}


def verified_compliance_partner_ids(user):
    if not user.is_authenticated or not user.is_active:
        return []
    return list(OrganisationMembership.objects.filter(
        user=user, is_active=True, role__in=EXPORT_ROLES,
        organisation__organisation_type="compliance_partner",
        organisation__verification_status="verified",
    ).values_list("organisation_id", flat=True))


def can_export(user, transaction=None):
    if not user.is_authenticated or not user.is_active:
        return False
    if user.is_staff or user.is_superuser:
        return True
    partner_ids = verified_compliance_partner_ids(user)
    if transaction is None:
        return bool(partner_ids)
    return transaction.compliance_partners.filter(id__in=partner_ids).exists()


def actor_role_for_transaction(user, transaction):
    if user is None:
        return ""
    if user.is_staff or user.is_superuser:
        return "beldium_staff"
    organisation_ids = [transaction.seller_organisation_id, transaction.buyer_organisation_id]
    if transaction.mine_site.organisation_id:
        organisation_ids.append(transaction.mine_site.organisation_id)
    membership = OrganisationMembership.objects.filter(
        user=user, is_active=True, organisation_id__in=organisation_ids,
    ).first()
    if membership:
        return membership.role
    membership = OrganisationMembership.objects.filter(
        user=user, is_active=True, organisation__organisation_type="compliance_partner",
        organisation__verification_status="verified",
    ).first()
    return membership.role if membership else ""


def stage_event_data(event, transaction):
    role = event.actor_role or actor_role_for_transaction(event.actor, transaction)
    return {
        "id": str(event.id), "stage": event.stage,
        "occurred_at": event.occurred_at.isoformat(), "note": event.note,
        "actor_id": str(event.actor_id) if event.actor_id else None,
        "actor_email": event.actor.email if event.actor_id else None,
        "actor_name": event.actor.full_name if event.actor_id else None,
        "actor_role": role or None,
        "actor_role_source": "at_event" if event.actor_role else (
            "current_membership" if role else "not_recorded"
        ),
    }


def build_evidence(transaction):
    """Return references only; document bytes remain behind their own access checks."""
    documents = []
    if transaction.warehousing_lot_id:
        documents.extend({"sector": "warehousing", "id": str(doc.id), "type": doc.document_type,
                          "title": doc.title, "reference": doc.reference, "version": doc.version,
                          "status": doc.status}
                         for doc in transaction.warehousing_lot.documents.all())
    if transaction.export_shipment_id:
        documents.extend({"sector": "export", "id": str(doc.id), "type": doc.document_type,
                          "title": doc.title, "reference": doc.reference, "version": doc.version,
                          "status": doc.status}
                         for doc in transaction.export_shipment.documents.all())
    certificates = []
    if transaction.quality_sample_id:
        certificates = [
            {"id": str(cert.id), "reference": cert.reference, "status": cert.status,
             "valid_until": cert.valid_until.isoformat() if cert.valid_until else None}
            for cert in transaction.quality_sample.certificates.all()
        ]
    invoice = None
    if transaction.finance_invoice_id:
        invoice = transaction.finance_invoice
    else:
        invoice = Invoice.objects.filter(
            transaction_reference=transaction.reference,
            seller_organisation_id=transaction.seller_organisation_id,
            buyer_organisation_id=transaction.buyer_organisation_id,
        ).order_by("created_at", "id").first()
    invoice_data = None
    payments = []
    if invoice:
        invoice_data = {
            "id": str(invoice.id), "reference": invoice.reference,
            "amount": str(invoice.amount), "currency": invoice.currency,
            "status": invoice.status,
            "amount_paid": str(invoice.amount_paid),
            "balance": str(invoice.balance),
            "age_days": invoice.age_days,
            "days_overdue": invoice.days_overdue,
            "issued_at": invoice.issued_at.isoformat() if invoice.issued_at else None,
            "due_at": invoice.due_at.isoformat() if invoice.due_at else None,
            "paid_at": invoice.paid_at.isoformat() if invoice.paid_at else None,
            "created_at": invoice.created_at.isoformat(),
        }
        payments = [
            {"id": str(payment.id), "reference": payment.reference,
             "amount": str(payment.amount), "currency": payment.currency,
             "status": payment.status, "method": payment.method,
             "received_at": payment.received_at.isoformat() if payment.received_at else None,
             "created_at": payment.created_at.isoformat()}
            for payment in invoice.payments.all().order_by("created_at", "id")
        ]
    audit_rows = AccountAuditEvent.objects.filter(
        Q(metadata__transaction_id=str(transaction.id)) |
        Q(metadata__transaction_reference=transaction.reference)
    ).order_by("created_at", "id")
    return {
        "transaction": {
            "id": str(transaction.id),
            "reference": transaction.reference,
            "rfq_reference": transaction.rfq.reference,
            "buyer_organisation_id": str(transaction.buyer_organisation_id),
            "seller_organisation_id": str(transaction.seller_organisation_id),
            "mine_site_id": str(transaction.mine_site_id),
            "mineral": transaction.mineral,
            "committed_tonnes": str(transaction.committed_tonnes),
            "aggregated_tonnes": str(transaction.aggregated_tonnes),
            "unit_price": str(transaction.unit_price),
            "currency": transaction.currency,
            "stage": transaction.stage,
            "platform_fee_rate_version": (
                transaction.platform_fee_rate.version
                if getattr(transaction, "platform_fee_rate_id", None) else None
            ),
            "platform_fee_percent": (
                str(transaction.platform_fee_percent)
                if getattr(transaction, "platform_fee_percent", None) is not None else None
            ),
            "platform_fee_base_amount": (
                str(transaction.platform_fee_base_amount)
                if getattr(transaction, "platform_fee_base_amount", None) is not None else None
            ),
            "platform_fee_amount": (
                str(transaction.platform_fee_amount)
                if getattr(transaction, "platform_fee_amount", None) is not None else None
            ),
            "platform_fee_payer_id": (
                str(transaction.platform_fee_payer_id)
                if getattr(transaction, "platform_fee_payer_id", None) else None
            ),
            "platform_fee_fixed_at": (
                transaction.platform_fee_fixed_at.isoformat()
                if getattr(transaction, "platform_fee_fixed_at", None) else None
            ),
            "created_at": transaction.created_at.isoformat(),
        },
        "stage_events": [stage_event_data(event, transaction) for event in
                         transaction.stage_events.select_related("actor").order_by("occurred_at", "id")],
        "linked_records": {
            "quality_sample_id": str(transaction.quality_sample_id) if transaction.quality_sample_id else None,
            "warehousing_lot_id": str(transaction.warehousing_lot_id) if transaction.warehousing_lot_id else None,
            "processing_run_id": str(transaction.processing_run_id) if transaction.processing_run_id else None,
            "export_shipment_id": str(transaction.export_shipment_id) if transaction.export_shipment_id else None,
            "finance_invoice_id": str(transaction.finance_invoice_id) if transaction.finance_invoice_id else None,
            "batch_ids": [str(batch.id) for batch in transaction.batches.all()],
            "logistics_move_ids": [str(move.id) for move in transaction.logistics_moves.all()],
        },
        "document_references": documents,
        "certificate_references": certificates,
        "invoice": invoice_data,
        "payments": payments,
        "audit_log": [
            {"id": str(row.id), "event_type": row.event_type,
             "actor_id": str(row.actor_id) if row.actor_id else None,
             "actor_email": row.actor_email or None,
             "actor_name": row.actor_name or None,
             "created_at": row.created_at.isoformat(), "metadata": row.metadata}
            for row in audit_rows
        ],
    }
