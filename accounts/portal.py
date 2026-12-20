from django.conf import settings

from accounts.models import User


SECTOR_SITE_ORIGINS = {
    "export": ("https://export.beldium.com", "http://export.localhost:8080"),
    "processing": ("https://processing.beldium.com", "http://processing.localhost:8080"),
    "warehousing": ("https://warehousing.beldium.com", "https://warehouse.beldium.com", "http://warehousing.localhost:8080"),
}


def sector_site_for_origin(origin):
    origin = (origin or "").rstrip("/")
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
