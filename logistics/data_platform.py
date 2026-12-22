"""Validated Data and Platform answers and the configurable review gate."""
from django.conf import settings
from rest_framework import serializers

BOOLEAN_FIELDS = {"data_protection_declaration", "data_sharing_consent", "driver_tracking_notice"}
CHOICES = {
    "active_tracking": {"yes", "no"},
    "platform_integration": {"manual", "api", "tracker_feed"},
    "ndpc_registration_status": {"registered", "not_required", "in_progress"},
}
TEXT_FIELDS = {"tracking_provider", "data_protection_contact_name", "data_protection_contact_email", "ndpc_registration_number"}


def validate(data):
    for key in BOOLEAN_FIELDS & data.keys():
        if not isinstance(data[key], bool):
            raise serializers.ValidationError({key: "Enter true or false."})
    for key, choices in CHOICES.items():
        if key in data and (not isinstance(data[key], str) or data[key] not in choices):
            raise serializers.ValidationError({key: f"Choose one of: {', '.join(sorted(choices))}."})
    for key in TEXT_FIELDS & data.keys():
        if not isinstance(data[key], str) or len(data[key]) > 255:
            raise serializers.ValidationError({key: "Enter text of at most 255 characters."})
    if data.get("data_protection_contact_email"):
        try:
            serializers.EmailField().run_validation(data["data_protection_contact_email"])
        except serializers.ValidationError:
            raise serializers.ValidationError({"data_protection_contact_email": "Enter a valid email address."})
    return data


def missing(data):
    reasons = []
    if getattr(settings, "LOGISTICS_DATA_DECLARATION_REQUIRED", True) and data.get("data_protection_declaration") is not True:
        reasons.append("data_protection_declaration")
    if getattr(settings, "LOGISTICS_DATA_SHARING_CONSENT_REQUIRED", True) and data.get("data_sharing_consent") is not True:
        reasons.append("data_sharing_consent")
    if not isinstance(data.get("active_tracking"), str) or data.get("active_tracking") not in CHOICES["active_tracking"]:
        reasons.append("active_tracking")
    if data.get("active_tracking") == "yes" and getattr(settings, "LOGISTICS_DRIVER_TRACKING_NOTICE_REQUIRED", True) and data.get("driver_tracking_notice") is not True:
        reasons.append("driver_tracking_notice")
    if getattr(settings, "LOGISTICS_DATA_CONTACT_REQUIRED", False):
        reasons.extend(key for key in ("data_protection_contact_name", "data_protection_contact_email") if not data.get(key))
    if getattr(settings, "LOGISTICS_NDPC_STATUS_REQUIRED", False) and data.get("ndpc_registration_status") not in CHOICES["ndpc_registration_status"]:
        reasons.append("ndpc_registration_status")
    if getattr(settings, "LOGISTICS_PLATFORM_INTEGRATION_REQUIRED", False) and data.get("platform_integration") not in CHOICES["platform_integration"]:
        reasons.append("platform_integration")
    return reasons
