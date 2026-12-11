"""Input checks for the T-01 batch endpoints. Output is built in
quality/batch_views.py so each section is shown only to roles that may read it."""
import json
from decimal import Decimal

from rest_framework import serializers

from quality import models as m
from quality.serializers import validate_upload


class GpsInput(serializers.Serializer):
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=-90, max_value=90)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=-180, max_value=180)
    device_time = serializers.DateTimeField()


class DeclareBatchInput(serializers.Serializer):
    mine_site_id = serializers.UUIDField()
    mineral_code = serializers.CharField(max_length=40)
    declared_quantity_kg = serializers.DecimalField(max_digits=14, decimal_places=3, min_value=Decimal("0.001"))
    declared_grade = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    buyer_spec_id = serializers.UUIDField()
    # Only a Beldium person declaring for a supplier sends this.
    supplier_organisation_id = serializers.UUIDField(required=False)


class AssignInput(serializers.Serializer):
    kind = serializers.ChoiceField(choices=m.FieldAssignmentKind.choices)
    organisation_id = serializers.UUIDField()


class SiteInspectionInput(GpsInput):
    findings = serializers.CharField(required=False, allow_blank=True, default="")
    site_matches_declaration = serializers.BooleanField()


class SamplingRecordInput(GpsInput):
    seal_number = serializers.CharField(max_length=60)
    sample_mass_kg = serializers.DecimalField(max_digits=10, decimal_places=3, min_value=Decimal("0.001"))
    no_conflict_of_interest = serializers.BooleanField()
    notes = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_no_conflict_of_interest(self, value):
        if value is not True:
            raise serializers.ValidationError("The sampler must confirm there is no conflict of interest.")
        return value


class TestRequestInput(serializers.Serializer):
    laboratory_id = serializers.UUIDField()
    methods = serializers.ListField(child=serializers.CharField(max_length=80), required=False, default=list)


class HandoverInput(GpsInput):
    to_organisation_id = serializers.UUIDField()
    seal_number = serializers.CharField(max_length=60)
    seal_intact = serializers.BooleanField()


class ConfirmHandoverInput(GpsInput):
    seal_number = serializers.CharField(max_length=60)
    seal_intact = serializers.BooleanField()


class LabReceiptInput(serializers.Serializer):
    seal_number = serializers.CharField(max_length=60)
    seal_intact = serializers.BooleanField()
    condition_note = serializers.CharField(required=False, allow_blank=True, default="")


class AssayReportInput(serializers.Serializer):
    file = serializers.FileField()
    seal_number = serializers.CharField(max_length=60)
    # A JSON list of {analyte, method, value, unit, uncertainty}. Sent as text
    # because the report file makes this a multipart request.
    results = serializers.CharField()

    def validate_file(self, value):
        validate_upload(value)
        if not value.name.lower().endswith(".pdf"):
            raise serializers.ValidationError("The assay report must be a PDF.")
        return value

    def validate_results(self, value):
        try:
            rows = json.loads(value)
        except ValueError:
            raise serializers.ValidationError("Send the results as a JSON list.")
        if not isinstance(rows, list) or not rows:
            raise serializers.ValidationError("Send at least one result.")
        for row in rows:
            if not isinstance(row, dict) or not str(row.get("analyte", "")).strip():
                raise serializers.ValidationError("Every result needs an analyte.")
        return rows


class DecisionParameterInput(serializers.Serializer):
    analyte = serializers.CharField()
    outcome = serializers.ChoiceField(choices=m.DecisionOutcome.choices)


class DecisionInput(serializers.Serializer):
    parameters = DecisionParameterInput(many=True)
    note = serializers.CharField(required=False, allow_blank=True, default="")


class RaiseHoldInput(serializers.Serializer):
    detail = serializers.CharField()


class ReasonInput(serializers.Serializer):
    reason = serializers.CharField()


class EvidenceUploadInput(serializers.Serializer):
    item_key = serializers.CharField(max_length=200)
    file = serializers.FileField(validators=[validate_upload])
    on_behalf_of_id = serializers.UUIDField(required=False)


class EvidenceReviewInput(serializers.Serializer):
    verified = serializers.BooleanField()
    note = serializers.CharField(required=False, allow_blank=True, default="")


class SecondApprovalDecisionInput(serializers.Serializer):
    decision = serializers.ChoiceField(choices=[m.SecondApprovalStatus.APPROVED, m.SecondApprovalStatus.REJECTED])
    reason = serializers.CharField(required=False, allow_blank=True, default="")
