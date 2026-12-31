from django.conf import settings
from urllib.parse import urlsplit

from accounts.models import User


def _sector_site_origins():
    origins = {"export": [], "processing": [], "warehousing": [], "insurance": [], "manufacturing": []}
    for origin in settings.SECTOR_OPERATOR_ORIGINS:
        host = urlsplit(origin).hostname or ""
        if host.startswith("export."):
            origins["export"].append(origin.rstrip("/"))
        elif host.startswith("processing."):
            origins["processing"].append(origin.rstrip("/"))
        elif host.startswith(("warehousing.", "warehouse.")):
            origins["warehousing"].append(origin.rstrip("/"))
        elif host.startswith("insurance."):
            origins["insurance"].append(origin.rstrip("/"))
        elif host.startswith("manufacturing."):
            origins["manufacturing"].append(origin.rstrip("/"))
    return {sector: tuple(values) for sector, values in origins.items()}


SECTOR_SITE_ORIGINS = _sector_site_origins()


def sector_site_for_origin(origin):
    origin = (origin or "").rstrip("/")
    if origin == getattr(settings, "FINANCE_PORTAL_URL", "").rstrip("/"):
        return "finance"
    if origin == getattr(settings, "MANUFACTURING_PORTAL_URL", "").rstrip("/"):
        return "manufacturing"
    return next((sector for sector, origins in SECTOR_SITE_ORIGINS.items() if origin in origins), "")


def portal_for_origin(origin: str) -> str:
    """Maps a request's Origin header to a User.Portal value.

    Returns "" (falsy, matching User.portal's blank default) when the origin
    is missing or not one of the configured frontends — callers decide
    whether that should block the request or fall back to some default.
    """
    origin = (origin or "").rstrip("/")
    sector = sector_site_for_origin(origin)
    if sector:
        return getattr(User.Portal, sector.upper())
    if origin in settings.COMPLIANCE_PORTAL_ORIGINS:
        return User.Portal.COMPLIANCE
    if origin in settings.MINER_PORTAL_ORIGINS:
        return User.Portal.MINER
    if origin in settings.LOGISTICS_PORTAL_ORIGINS:
        return User.Portal.LOGISTICS
    return ""


def portal_for_request(request) -> str:
    return portal_for_origin(request.META.get("HTTP_ORIGIN", "")) if request else ""
