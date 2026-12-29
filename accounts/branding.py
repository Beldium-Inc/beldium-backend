"""Which Beldium workspace an account email speaks for.

Every sector has its own name for its workspace. An email that names the
wrong one (an invitation to a Quality & Control team headed "Beldium Mining
Compliance") confuses the person and looks like phishing, so the name comes
from the stored organisation or account, never from a fixed string.
"""
from email.utils import formataddr, parseaddr

from django.conf import settings

BRANDS = {
    "mining": "Beldium Mining Compliance",
    "processing": "Beldium Processing Compliance",
    "export": "Beldium Export Compliance",
    "quality": "Beldium Quality & Control",
    "warehousing": "Beldium Warehousing Compliance",
    "logistics": "Beldium Logistics Compliance",
    "marketplace": "Beldium Marketplace Compliance",
    "finance": "Beldium Finance Compliance",
    "insurance": "Beldium Insurance Compliance",
    "manufacturing": "Beldium Manufacturing Compliance",
}
OPERATOR_BRANDS = {
    "mining": "Beldium Mining", "logistics": "Beldium Logistics",
    "export": "Beldium Export",
    "processing": "Beldium Processing",
    "warehousing": "Beldium Warehousing",
    "marketplace": "Beldium Marketplace",
    "insurance": "Beldium Insurance",
    "manufacturing": "Beldium Manufacturing",
}
# Used when no sector is known yet, for example a verification code sent
# before the person has chosen or joined anything. Never guesses a sector.
NEUTRAL_BRAND = "Beldium"

_PORTAL_SECTOR = {"miner": "mining", "logistics": "logistics"}


def brand_for_sector(sector):
    return BRANDS.get(sector or "", NEUTRAL_BRAND)


def sector_for_user(user):
    """The sector an account works in: its organisation's, else its portal's, else ""."""
    from organisations.models import OrganisationMembership
    from organisations.rights import organisation_sector

    if user is None:
        return ""
    memberships = OrganisationMembership.objects.filter(user=user, is_active=True).select_related("organisation")
    for membership in memberships.order_by("created_at"):
        sector = organisation_sector(membership.organisation)
        if sector:
            return sector
    return _PORTAL_SECTOR.get(getattr(user, "portal", "") or "", "")


def brand_for_user(user):
    from organisations.models import OrganisationType

    sector = "manufacturing" if getattr(user, "portal", "") == "manufacturing" else sector_for_user(user)
    operator_types = {
        OrganisationType.MINING_COMPANY, OrganisationType.LOGISTICS_COMPANY,
        OrganisationType.PROCESSING_COMPANY, OrganisationType.WAREHOUSE_OPERATOR,
        OrganisationType.EXPORTER, OrganisationType.MARKET_PARTICIPANT,
        OrganisationType.INSURANCE_INSTITUTION,
        OrganisationType.MANUFACTURING_INSTITUTION,
    }
    if getattr(user, "portal", "") in {"miner", "logistics"}:
        return OPERATOR_BRANDS.get(sector, NEUTRAL_BRAND)
    if user and user.organisation_memberships.filter(is_active=True, organisation__organisation_type__in=operator_types).exists():
        return OPERATOR_BRANDS.get(sector, NEUTRAL_BRAND)
    return brand_for_sector(sector)


def brand_for_organisation(organisation, sector):
    from organisations.models import OrganisationType

    if organisation and organisation.organisation_type in {
        OrganisationType.EXPORTER, OrganisationType.PROCESSING_COMPANY,
        OrganisationType.WAREHOUSE_OPERATOR, OrganisationType.LOGISTICS_COMPANY,
        OrganisationType.MANUFACTURING_INSTITUTION,
    }:
        return OPERATOR_BRANDS.get(sector, NEUTRAL_BRAND)
    return brand_for_sector(sector)


def portal_url_for_organisation(organisation, sector):
    from organisations.models import OrganisationType

    operator_urls = {
        OrganisationType.EXPORTER: getattr(settings, "EXPORT_PORTAL_URL", ""),
        OrganisationType.PROCESSING_COMPANY: getattr(settings, "PROCESSING_PORTAL_URL", ""),
        OrganisationType.WAREHOUSE_OPERATOR: getattr(settings, "WAREHOUSING_PORTAL_URL", ""),
        OrganisationType.MANUFACTURING_INSTITUTION: getattr(settings, "MANUFACTURING_PORTAL_URL", ""),
    }
    if organisation and organisation.organisation_type in operator_urls:
        return operator_urls[organisation.organisation_type] or sector_portal_url(sector)
    return sector_portal_url(sector)


def sector_portal_url(sector):
    """Where an invited person should open the link: the sector's own site when it has one."""
    if sector == "quality" and getattr(settings, "QUALITY_PORTAL_URL", ""):
        return settings.QUALITY_PORTAL_URL
    if sector == "finance" and getattr(settings, "FINANCE_PORTAL_URL", ""):
        return settings.FINANCE_PORTAL_URL
    if sector == "insurance" and getattr(settings, "INSURANCE_PORTAL_URL", ""):
        return settings.INSURANCE_PORTAL_URL
    if sector == "manufacturing" and getattr(settings, "MANUFACTURING_PORTAL_URL", ""):
        return settings.MANUFACTURING_PORTAL_URL
    return settings.FRONTEND_URL


def onboarding_link(user):
    sector = sector_for_user(user)
    path = getattr(user, "registration_path", "") or ""
    if getattr(user, "portal", "") == "logistics":
        suffix = {"organisation": "/application", "independent": "/independent/onboarding", "join": "/portal"}.get(path, "/auth")
        return f"{settings.LOGISTICS_PORTAL_URL.rstrip('/')}{suffix}"
    if getattr(user, "portal", "") == "miner":
        return f"{settings.MINER_PORTAL_URL.rstrip('/')}{'/join' if path == 'join' else '/application'}"
    return f"{sector_portal_url(sector).rstrip('/')}/onboarding"


def sender_for(brand):
    """DEFAULT_FROM_EMAIL with the sector's name as the display name."""
    _, address = parseaddr(settings.DEFAULT_FROM_EMAIL)
    if not address or not brand:
        return settings.DEFAULT_FROM_EMAIL
    return formataddr((brand, address))
