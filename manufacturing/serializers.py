from datetime import date

from django.contrib.auth import get_user_model
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework import serializers

from manufacturing.models import (
    ASSESSMENT_AREAS, CLASSIFICATIONS, COMPLIANCE_ROLES, ApplicationStatus,
    CapacityAssessment, EvidenceRequest, ExternalAssessmentInstitution,
    ManufacturingApplication, ManufacturingAppeal, ManufacturingEligibilityRecord,
    MonitoringRecord, ProfessionalAccessRequest, ProfessionalApplication,
    ProfessionalEligibilityRecord, ProfessionalInvitation, RegisterRecord,
)

User = get_user_model()


def required_object(value, label):
    if not isinstance(value, dict):
        raise serializers.ValidationError(f"{label} must be an object.")
    if len(value) > 60:
        raise serializers.ValidationError(f"{label} has too many fields.")
    return value


class ManufacturingApplicationSerializer(serializers.ModelSerializer):
    class Meta:
        model = ManufacturingApplication
        fields = "__all__"
        read_only_fields = ["reference", "owner", "received_at", "version", "created_at", "updated_at"]

    def validate_institution_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Enter the institution name.")
        qs = ManufacturingApplication.objects.annotate(name_lower=Lower("institution_name")).filter(name_lower=value.lower())
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("Potential duplicate institution; application blocked.")
        return value

    def validate(self, attrs):
        if self.instance and "status" in attrs and attrs["status"] != self.instance.status:
            raise serializers.ValidationError({"status": "Use the recorded outcome action to change application status."})
        return attrs


class RegisterRecordSerializer(serializers.ModelSerializer):
    class Meta:
        model = RegisterRecord
        fields = "__all__"
        read_only_fields = ["reference", "status", "version", "created_at", "updated_at"]

    def validate(self, attrs):
        evidence = attrs.get("evidence", [])
        if not isinstance(evidence, list) or not all(isinstance(x, str) for x in evidence):
            raise serializers.ValidationError({"evidence": "Use a list of evidence references."})
        if attrs.get("area") and attrs["area"] not in ASSESSMENT_AREAS:
            raise serializers.ValidationError({"area": "Choose a manufacturing assessment area."})
        return attrs


class ProfessionalInvitationCreateSerializer(serializers.Serializer):
    email = serializers.EmailField()
    name = serializers.CharField(max_length=200)
    role = serializers.ChoiceField(choices=[(v, v) for v in COMPLIANCE_ROLES])
    institution = serializers.CharField(max_length=255)
    classification = serializers.ChoiceField(choices=[(v, v) for v in CLASSIFICATIONS])
    jurisdiction = serializers.CharField(max_length=100)
    competency_scope = serializers.CharField()
    proposed_authority = serializers.CharField(max_length=100, required=False, allow_blank=True)
    expires_at = serializers.DateTimeField()

    def validate_expires_at(self, value):
        if value <= timezone.now():
            raise serializers.ValidationError("Choose an expiry in the future.")
        return value


class ProfessionalAccessRequestSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProfessionalAccessRequest
        fields = ["id", "reference", "name", "email", "institution", "classification", "role", "discipline", "manufacturing_years", "assessment_years", "jurisdiction", "evidence_reference", "reason", "status", "decision_reason", "created_at"]
        read_only_fields = ["id", "reference", "status", "decision_reason", "created_at"]

    def validate_email(self, value):
        value = value.lower().strip()
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("Existing identity detected. Request entitlement instead.")
        if ProfessionalAccessRequest.objects.filter(email__iexact=value).exclude(status="Declined").exists():
            raise serializers.ValidationError("An active request already exists.")
        return value


class ProfessionalStageSerializer(serializers.Serializer):
    fields = serializers.JSONField()

    def validate_fields(self, value):
        return required_object(value, "Stage answers")


class ProfessionalDecisionSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(choices=[("Recommend approval", "Recommend approval"), ("Recommend conditional approval", "Recommend conditional approval"), ("Additional evidence required", "Additional evidence required"), ("Declined", "Declined")])
    gates = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    reason = serializers.CharField()


class ProfessionalApprovalSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(choices=[("Approved", "Approved"), ("Conditionally approved", "Conditionally approved"), ("Declined", "Declined"), ("Additional evidence required", "Additional evidence required")])
    authority = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    valid_until = serializers.DateField(required=False, allow_null=True)
    supervisor_id = serializers.UUIDField(required=False, allow_null=True)
    jurisdiction = serializers.CharField(max_length=100)
    reason = serializers.CharField()


class ExternalInstitutionSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExternalAssessmentInstitution
        fields = ["id", "reference", "eligibility_reference", "name", "email", "jurisdiction", "registration_reference", "accreditation_reference", "accreditation_expiry", "mandate", "technical_scope", "independence_evidence", "status", "created_at"]
        read_only_fields = ["id", "reference", "eligibility_reference", "status", "created_at"]

    def validate(self, attrs):
        for field in ("name", "email"):
            value = attrs.get(field, "")
            if ExternalAssessmentInstitution.objects.filter(**{f"{field}__iexact": value}).exists():
                raise serializers.ValidationError({field: "An institution with this value is already registered."})
        if attrs.get("accreditation_expiry") and attrs["accreditation_expiry"] < date.today():
            raise serializers.ValidationError({"accreditation_expiry": "Accreditation must not already be expired."})
        return attrs


class CapacityAssessmentSerializer(serializers.ModelSerializer):
    effective_input = serializers.DecimalField(max_digits=14, decimal_places=3, read_only=True)
    available_input = serializers.DecimalField(max_digits=14, decimal_places=3, read_only=True)

    class Meta:
        model = CapacityAssessment
        fields = ["id", "facility", "installed", "demonstrated", "effective", "shared", "committed", "reserved", "output", "effective_input", "available_input", "written_evidence", "rationale", "version", "changed_by", "created_at", "updated_at"]
        read_only_fields = ["id", "version", "changed_by", "created_at", "updated_at"]


class EvidenceRequestSerializer(serializers.ModelSerializer):
    class Meta:
        model = EvidenceRequest
        fields = "__all__"
        read_only_fields = ["reference", "requested_by", "created_at", "updated_at"]


class EligibilityRecordSerializer(serializers.ModelSerializer):
    class Meta:
        model = ManufacturingEligibilityRecord
        fields = "__all__"
        read_only_fields = ["reference", "version", "decided_by", "created_at", "updated_at"]


class MonitoringRecordSerializer(serializers.ModelSerializer):
    class Meta:
        model = MonitoringRecord
        fields = "__all__"
        read_only_fields = ["reference", "created_by", "reviewed_by", "created_at", "updated_at"]


class AppealSerializer(serializers.ModelSerializer):
    class Meta:
        model = ManufacturingAppeal
        fields = "__all__"
        read_only_fields = ["reference", "submitted_by", "decided_by", "decision_reason", "created_at", "updated_at"]
