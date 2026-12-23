"""Finance is bilateral; seller finance roles and Beldium staff control writes."""
from rest_framework.permissions import SAFE_METHODS, BasePermission

from organisations.access import is_regulator, organisation_ids
from organisations.models import MembershipRole, OrganisationMembership


FINANCE_WRITE_ROLES = (
    MembershipRole.OWNER, MembershipRole.ADMIN, MembershipRole.COMPLIANCE_MANAGER,
)


def can_write_for_seller(user, seller_organisation_id):
    if not user.is_authenticated or not user.is_active:
        return False
    if user.is_staff or user.is_superuser:
        return True
    return OrganisationMembership.objects.filter(
        user=user, is_active=True, organisation_id=seller_organisation_id,
        role__in=FINANCE_WRITE_ROLES,
    ).exists()


def audience(user):
    if not user.is_authenticated:
        return None
    if user.is_staff or user.is_superuser:
        return "operator"
    if is_regulator(user):
        return "regulator"
    return "party"


def party_organisation_ids(user):
    return set(organisation_ids(user))


class IsFinanceParticipant(BasePermission):
    message = "You do not have access to this financial record."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        user = request.user
        if user.is_staff or user.is_superuser:
            return True
        if is_regulator(user):
            return request.method in SAFE_METHODS
        org_ids = party_organisation_ids(user)
        invoice = obj if hasattr(obj, "seller_organisation_id") else obj.invoice
        is_party = invoice.seller_organisation_id in org_ids or invoice.buyer_organisation_id in org_ids
        if not is_party:
            return False
        if request.method in SAFE_METHODS:
            return True
        # Only the seller (the party being paid) may issue/edit invoices or
        # record payments against them.
        return can_write_for_seller(user, invoice.seller_organisation_id)
