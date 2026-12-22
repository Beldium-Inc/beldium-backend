from pathlib import Path

from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field
from drf_spectacular.types import OpenApiTypes

from logistics import models as m
from logistics.permissions import can_review, can_see_driver_details


def strings(value):
    if not isinstance(value, list) or not value or len(value) > 100:
        raise serializers.ValidationError('Supply between 1 and 100 values.')
    if any(not isinstance(x, str) or not x.strip() or len(x) > 100 for x in value):
        raise serializers.ValidationError('Values must be nonblank strings of at most 100 characters.')
    if len({x.strip().casefold() for x in value}) != len(value):
        raise serializers.ValidationError('Duplicate values are not allowed.')
    return [x.strip() for x in value]


def future_date(value):
    if value < timezone.localdate():
        raise serializers.ValidationError('The deadline cannot be in the past.')
    return value


def validity(dates):
    days = [(date - timezone.localdate()).days for date in dates if date]
    if any(day < 0 for day in days):
        return 'expired'
    return 'expiring' if any(day <= 30 for day in days) else 'current'


# The onboarding profile is stored as JSON, so its keys are fixed here. Anything
# else the client sends is refused rather than silently kept.
REPRESENTATIVE_KEYS = ('name', 'title', 'email', 'phone', 'relationship', 'signatory', 'authority')
OFFICER_KEYS = ('fleet_manager', 'operations_manager', 'transport_safety_manager', 'compliance_officer', 'maintenance_manager', 'dispatch_coordinator')
OPERATING_PROFILE_KEYS = (
    'primary_service', 'secondary_services', 'mineral_experience', 'minerals_transported', 'operating_states',
    'transport_corridors', 'fleet_ownership_model', 'service_coverage', 'operating_schedule', 'dispatch_capability',
    'monthly_capacity', 'typical_shipment', 'maximum_load', 'cargo_characteristics',
)


def declared_profile(keys, booleans=()):
    def validate(value):
        if not isinstance(value, dict):
            raise serializers.ValidationError('Supply an object of declared values.')
        unknown = set(value) - set(keys)
        if unknown:
            raise serializers.ValidationError(f'Unknown fields: {", ".join(sorted(unknown))}.')
        cleaned = {}
        for key, item in value.items():
            if key in booleans:
                if not isinstance(item, bool):
                    raise serializers.ValidationError({key: 'Use true or false.'})
                cleaned[key] = item
                continue
            if not isinstance(item, str) or len(item) > 500:
                raise serializers.ValidationError({key: 'Use text of at most 500 characters.'})
            cleaned[key] = item.strip()
        return cleaned
    return validate


def asset_validity(dates):
    """A vehicle or driver date left blank cannot be shown to be current."""
    status = validity(dates)
    return 'undeclared' if status != 'expired' and None in dates else status


def validate_file(value):
    allowed = {
        '.pdf': {'application/pdf'}, '.doc': {'application/msword'},
        '.docx': {'application/vnd.openxmlformats-officedocument.wordprocessingml.document'},
        '.jpg': {'image/jpeg'}, '.jpeg': {'image/jpeg'}, '.png': {'image/png'},
        '.xlsx': {'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'},
        '.zip': {'application/zip', 'application/x-zip-compressed'},
    }
    suffix = Path(value.name).suffix.lower()
    if suffix not in allowed or value.content_type not in allowed[suffix]:
        raise serializers.ValidationError('Use PDF, Word, JPEG, PNG, XLSX or ZIP with the matching content type.')
    if not 0 < value.size <= 20 * 1024 * 1024:
        raise serializers.ValidationError('Files must be nonempty and no larger than 20 MB.')
    return value


class OwnedSerializer(serializers.ModelSerializer):
    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value


class CompanySerializer(serializers.ModelSerializer):
    name = serializers.CharField(source='organisation.name', read_only=True)
    registration_number = serializers.CharField(source='organisation.registration_number', read_only=True)
    tax_identifier = serializers.CharField(source='organisation.tax_identifier', read_only=True)
    address = serializers.CharField(source='organisation.address', read_only=True)
    state = serializers.CharField(source='organisation.state', read_only=True)
    website = serializers.CharField(source='organisation.website', read_only=True)
    # A company is created on the first onboarding step, before its services are
    # chosen. Submission stays blocked until it has some (see services.progress).
    services = serializers.ListField(child=serializers.CharField(max_length=100), required=False)
    business_email = serializers.CharField(source='organisation.email', read_only=True)
    business_phone = serializers.CharField(source='organisation.phone_number', read_only=True)
    representative = serializers.JSONField(required=False)
    responsible_officers = serializers.JSONField(required=False)
    operating_profile = serializers.JSONField(required=False)

    class Meta:
        model = m.LogisticsCompany
        fields = ['id', 'organisation', 'reference', 'name', 'registration_number', 'tax_identifier', 'business_email', 'business_phone', 'address', 'state', 'website',
                  'contact_name', 'contact_email', 'contact_phone', 'incorporated_on', 'employees', 'annual_tonnage', 'services',
                  'local_government_area', 'year_established', 'logistics_type', 'business_description',
                  'representative', 'responsible_officers', 'operating_profile', 'created_at', 'updated_at']
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def validate_services(self, value):
        return strings(value) if value else []

    def validate_year_established(self, value):
        if value is not None and not 1900 <= value <= timezone.localdate().year:
            raise serializers.ValidationError('Enter a year between 1900 and this year.')
        return value

    def validate_representative(self, value):
        return declared_profile(REPRESENTATIVE_KEYS, booleans=('authority',))(value)

    def validate_responsible_officers(self, value):
        return declared_profile(OFFICER_KEYS)(value)

    def validate_operating_profile(self, value):
        return declared_profile(OPERATING_PROFILE_KEYS)(value)

    def validate_organisation(self, value):
        if self.instance and value.pk != self.instance.organisation_id:
            raise serializers.ValidationError('The organisation cannot be changed.')
        return value


class LocationSerializer(OwnedSerializer):
    class Meta:
        model = m.OperatingLocation
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']


class VehicleSerializer(OwnedSerializer):
    credential_status = serializers.SerializerMethodField()

    class Meta:
        model = m.Vehicle
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_credential_status(self, obj) -> str:
        return asset_validity([obj.insurance_expiry, obj.roadworthiness_expiry])

    def validate_year(self, value):
        if value > timezone.localdate().year + 1:
            raise serializers.ValidationError('Vehicle year cannot be more than one year ahead.')
        return value

    def validate_vin(self, value):
        # A blank VIN is stored as NULL so that several undeclared vehicles do not clash on the unique index.
        return value.strip() or None


class DriverSerializer(OwnedSerializer):
    credential_status = serializers.SerializerMethodField()
    training = serializers.ListField(child=serializers.CharField(max_length=100), required=False)

    class Meta:
        model = m.Driver
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        company = attrs.get('company', getattr(self.instance, 'company', None))
        vehicle = attrs.get('assigned_vehicle', getattr(self.instance, 'assigned_vehicle', None))
        if vehicle and (vehicle.company_id != company.pk or not vehicle.is_active):
            raise serializers.ValidationError({'assigned_vehicle': 'Choose an active vehicle belonging to this company.'})
        return attrs

    def get_credential_status(self, obj) -> str:
        return asset_validity([obj.licence_expiry, obj.medical_expiry])

    def to_representation(self, obj):
        result = super().to_representation(obj)
        if not can_see_driver_details(self.context['request'].user, obj.company):
            for field in ['national_id', 'medical_expiry', 'licence_number', 'phone', 'emergency_contact']:
                result.pop(field, None)
        return result


class GrantSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.LogisticsAccessGrant
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']


class DomainSerializer(serializers.ModelSerializer):
    pass_blockers = serializers.SerializerMethodField()

    def get_pass_blockers(self, obj):
        from logistics.services import pass_blockers
        return pass_blockers(obj.application, obj)

    class Meta:
        model = m.DomainReview
        fields = ['key', 'data', 'applicable', 'status', 'score', 'review_notes', 'reviewed_at', 'pass_blockers']
        read_only_fields = fields


class SectionInputSerializer(serializers.Serializer):
    data = serializers.DictField(allow_empty=False)


class DomainReviewInputSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=['passed', 'attention', 'failed'])
    score = serializers.IntegerField(min_value=0, max_value=100)
    notes = serializers.CharField()
    applicable = serializers.BooleanField(default=True)


class ConditionSerializer(serializers.ModelSerializer):
    is_overdue = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    cleared_by_name = serializers.SerializerMethodField()
    evidence = serializers.SerializerMethodField()

    class Meta:
        model = m.ApprovalCondition
        fields = ['id', 'application', 'title', 'description', 'due_date', 'service_scope',
                  'requested_document_type', 'domain', 'instructions', 'status',
                  'cleared_at', 'cleared_by', 'cleared_by_name', 'resolution_notes',
                  'resolved_document', 'resolved_version', 'is_overdue', 'evidence', 'created_at']
        read_only_fields = ['id', 'application', 'status', 'cleared_at', 'cleared_by', 'cleared_by_name',
                            'resolution_notes', 'resolved_document', 'resolved_version', 'is_overdue',
                            'evidence', 'created_at']

    def validate_due_date(self, value):
        return future_date(value)

    def validate(self, attrs):
        from compliance.logistics_documents import LOGISTICS_DOCUMENT_DOMAINS

        document_type = attrs.get('requested_document_type', '')
        expected = LOGISTICS_DOCUMENT_DOMAINS.get(document_type)
        if expected:
            if attrs.get('domain') and attrs['domain'] != expected:
                raise serializers.ValidationError({'domain': 'This document type belongs to a different review section.'})
            attrs['domain'] = expected
        return attrs

    def get_is_overdue(self, obj) -> bool:
        return not obj.cleared_at and obj.due_date < timezone.localdate()

    @extend_schema_field(serializers.ChoiceField(choices=['open', 'under_review', 'evidence_accepted', 'evidence_rejected', 'resolved']))
    def get_status(self, obj) -> str:
        return obj.status

    def get_cleared_by_name(self, obj) -> str:
        user = obj.cleared_by
        if user is None:
            return ''
        return ' '.join(part for part in [user.first_name, user.last_name] if part) or user.email

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    def get_evidence(self, obj):
        """Every version submitted against this condition, newest first.

        The same document rows the register lists, so nothing is duplicated.
        """
        request = self.context.get('request')
        if request is None:
            return []
        from logistics.views import visible_documents

        documents = visible_documents(request.user, obj.documents.all()).order_by('-version', '-created_at')
        return DocumentSerializer(documents, many=True, context=self.context).data


class DocumentUploadSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.LogisticsDocument
        fields = ['domain', 'document_type', 'title', 'issuer', 'reference', 'issued_on', 'expires_on', 'service_scope', 'vehicle', 'driver', 'condition', 'file']

    def validate_file(self, value):
        return validate_file(value)

    def validate(self, attrs):
        application = self.context['application']
        for field in ['driver', 'vehicle']:
            obj = attrs.get(field)
            if obj and obj.company_id != application.company_id:
                raise serializers.ValidationError({field: 'This record belongs to another company.'})
        condition = attrs.get('condition')
        if condition and (condition.application_id != application.pk or condition.cleared_at):
            raise serializers.ValidationError({'condition': 'Choose an outstanding condition for this application.'})
        if attrs.get('service_scope') and attrs['service_scope'] not in application.company.services:
            raise serializers.ValidationError({'service_scope': 'Select a declared company service.'})
        if attrs.get('issued_on') and attrs.get('expires_on') and attrs['expires_on'] < attrs['issued_on']:
            raise serializers.ValidationError({'expires_on': 'Expiry cannot precede issue date.'})
        return attrs


class ConditionEvidenceUploadSerializer(DocumentUploadSerializer):
    """Evidence for one condition. Domain and type default to what the condition asked for."""

    class Meta:
        model = m.LogisticsDocument
        fields = ['domain', 'document_type', 'title', 'issuer', 'reference', 'issued_on', 'expires_on', 'file']
        extra_kwargs = {'domain': {'required': False}, 'document_type': {'required': False}}

    def validate(self, attrs):
        condition = self.context['condition']
        if condition.requested_document_type:
            if attrs.get('document_type') and attrs['document_type'] != condition.requested_document_type:
                raise serializers.ValidationError({'document_type': 'Upload the document type this condition asks for.'})
            attrs['document_type'] = condition.requested_document_type
        if condition.domain:
            if attrs.get('domain') and attrs['domain'] != condition.domain:
                raise serializers.ValidationError({'domain': 'Upload this evidence to the section the condition names.'})
            attrs['domain'] = condition.domain
        if not attrs.get('document_type'):
            raise serializers.ValidationError({'document_type': 'This field is required.'})
        if not attrs.get('domain'):
            raise serializers.ValidationError({'domain': 'This field is required.'})
        return super().validate(attrs)


class ConditionLinkSerializer(serializers.Serializer):
    document = serializers.UUIDField()


class DocumentSerializer(serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()
    validity = serializers.SerializerMethodField()

    class Meta:
        model = m.LogisticsDocument
        exclude = ['file']
        read_only_fields = [field.name for field in m.LogisticsDocument._meta.fields]

    def get_download_url(self, obj) -> str:
        return self.context['request'].build_absolute_uri(reverse('logistics-document-download', args=[obj.pk]))

    def to_representation(self, obj):
        data = super().to_representation(obj)
        # The file checks advise the reviewer; the company that uploaded the
        # file, and a regulator reading the register, never receive them.
        company = obj.application.company
        allowed = self.context.setdefault('_file_checks', {})
        if company.pk not in allowed:
            allowed[company.pk] = can_review(self.context['request'].user, company)
        if not allowed[company.pk]:
            del data['file_metadata'], data['review_tags']
        return data

    def get_validity(self, obj) -> str:
        return validity([obj.expires_on])


class ChecklistItemSerializer(serializers.Serializer):
    document_type = serializers.CharField()
    title = serializers.CharField()
    required = serializers.BooleanField()
    applies_when = serializers.CharField(allow_blank=True)
    domain = serializers.CharField()
    status = serializers.ChoiceField(choices=['not_submitted', 'pending', 'verified', 'rejected', 'expired', 'restricted'])
    satisfied = serializers.BooleanField()
    document_id = serializers.UUIDField(allow_null=True)
    version = serializers.IntegerField(allow_null=True)
    expires_on = serializers.DateField(allow_null=True)


class MilestoneEmailSerializer(serializers.Serializer):
    """One row of the milestone email delivery log (LC-02). No message body."""

    id = serializers.UUIDField()
    event = serializers.CharField()
    status = serializers.CharField()
    recipient = serializers.EmailField()
    attempts = serializers.IntegerField()
    last_error = serializers.CharField()
    created_at = serializers.DateTimeField()
    sent_at = serializers.DateTimeField(allow_null=True)


class ApplicationSerializer(OwnedSerializer):
    sections = DomainSerializer(many=True, read_only=True)
    conditions = ConditionSerializer(many=True, read_only=True)
    progress = serializers.SerializerMethodField()
    risk = serializers.SerializerMethodField()
    reviewer_name = serializers.SerializerMethodField()
    milestone_emails = serializers.SerializerMethodField()

    class Meta:
        model = m.LogisticsApplication
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'created_by', 'reviewer', 'status', 'submitted_at', 'reviewed_at', 'rationale', 'policy_version', 'domain_weights']

    def get_reviewer_name(self, obj) -> str:
        reviewer = obj.reviewer
        if reviewer is None:
            return ''
        return ' '.join(part for part in [reviewer.first_name, reviewer.last_name] if part) or reviewer.email

    @extend_schema_field(MilestoneEmailSerializer(many=True))
    def get_milestone_emails(self, obj):
        from common.lifecycle import log_for
        return MilestoneEmailSerializer(log_for(obj).order_by('created_at'), many=True).data

    def get_progress(self, obj) -> dict:
        from logistics.services import progress
        return progress(obj)

    def get_risk(self, obj) -> dict:
        from logistics.services import risk
        return risk(obj)


class AssignReviewerSerializer(serializers.Serializer):
    reviewer = serializers.PrimaryKeyRelatedField(queryset=m.LogisticsApplication._meta.get_field('reviewer').remote_field.model.objects.filter(is_active=True))


class ReviewDocumentInputSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=['verified', 'rejected'])
    notes = serializers.CharField()


class DecisionSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=['approved', 'conditionally_approved', 'rejected'])
    rationale = serializers.CharField()
    conditions = ConditionSerializer(many=True, required=False)

    def validate(self, attrs):
        if attrs.get('conditions') and attrs['status'] != 'conditionally_approved':
            raise serializers.ValidationError('Conditions may only accompany conditional approval.')
        return attrs


class NoteSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.DocumentNote
        fields = ['id', 'body', 'internal', 'author', 'created_at']
        read_only_fields = ['id', 'author', 'created_at']


class RequestResponseSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.RequestResponse
        fields = ['id', 'message', 'documents', 'author', 'created_at']
        read_only_fields = ['id', 'author', 'created_at']


class InformationRequestSerializer(serializers.ModelSerializer):
    responses = RequestResponseSerializer(many=True, read_only=True)
    is_overdue = serializers.SerializerMethodField()
    items = serializers.ListField(child=serializers.CharField(max_length=100), allow_empty=False)

    class Meta:
        model = m.InformationRequest
        fields = ['id', 'application', 'reason', 'message', 'items', 'due_date', 'status', 'raised_by', 'review_notes', 'responses', 'is_overdue', 'created_at']
        read_only_fields = ['id', 'application', 'status', 'raised_by', 'review_notes', 'created_at']

    def validate_items(self, value):
        return strings(value)

    def validate_due_date(self, value):
        return future_date(value)

    def get_is_overdue(self, obj) -> bool:
        return obj.status != 'accepted' and obj.due_date < timezone.localdate()


class ResponseReviewSerializer(serializers.Serializer):
    accepted = serializers.BooleanField()
    notes = serializers.CharField()


class RequestWithdrawalSerializer(serializers.Serializer):
    notes = serializers.CharField(max_length=2000)


class RestrictionSerializer(OwnedSerializer):
    class Meta:
        model = m.ScopeRestriction
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at', 'automatic', 'source_document', 'source_condition', 'applied_by', 'resolved_at', 'resolved_by', 'resolution_notes']

    def validate(self, attrs):
        if attrs['service_scope'] not in attrs['company'].services:
            raise serializers.ValidationError({'service_scope': 'Select a declared service.'})
        return attrs


class ResolutionSerializer(serializers.Serializer):
    notes = serializers.CharField()


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.Notification
        ref_name = 'LogisticsNotification'
        fields = ['id', 'company', 'title', 'body', 'read_at', 'created_at']
        read_only_fields = fields


class AlertSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.MonitoringEvent
        ref_name = 'LogisticsAlert'
        fields = '__all__'


class ReportSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.LogisticsReport
        ref_name = 'LogisticsReport'
        fields = ['id', 'report_type', 'created_at']
        read_only_fields = fields


class SummarySerializer(serializers.Serializer):
    """Aggregate response; domain records have dedicated typed serializers."""
    data = serializers.DictField()


class TransportRequestSerializer(serializers.ModelSerializer):
    quantity_display = serializers.SerializerMethodField()

    class Meta:
        model = m.TransportRequest
        fields = '__all__'
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value

    def get_quantity_display(self, obj):
        return f'{obj.quantity:g} {obj.quantity_unit}'


class MovementSerializer(serializers.ModelSerializer):
    vehicle_registration = serializers.CharField(source='vehicle.registration', read_only=True)
    driver_name = serializers.CharField(source='driver.full_name', read_only=True)
    quantity_display = serializers.SerializerMethodField()

    class Meta:
        model = m.Movement
        fields = '__all__'
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value

    def get_quantity_display(self, obj):
        return f'{obj.quantity:g} {obj.quantity_unit}'


class DeliverySerializer(serializers.ModelSerializer):
    movement_reference = serializers.CharField(source='movement.reference', read_only=True)
    transaction_id = serializers.CharField(source='movement.transaction_id', read_only=True)
    variance = serializers.SerializerMethodField()

    class Meta:
        model = m.Delivery
        fields = '__all__'
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value

    def get_variance(self, obj):
        if obj.received_quantity is None:
            return None
        return obj.received_quantity - obj.expected_quantity


class LogisticsTransactionSerializer(serializers.ModelSerializer):
    movement_reference = serializers.CharField(source='movement.reference', read_only=True)

    class Meta:
        model = m.LogisticsTransaction
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value


class LogisticsPaymentSerializer(serializers.ModelSerializer):
    transaction_id = serializers.CharField(source='transaction.transaction_id', read_only=True)
    movement_reference = serializers.CharField(source='movement.reference', read_only=True)
    outstanding_amount = serializers.SerializerMethodField()

    class Meta:
        model = m.LogisticsPayment
        fields = '__all__'
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value

    def get_outstanding_amount(self, obj):
        return obj.due_amount - obj.paid_amount


class IncidentSerializer(serializers.ModelSerializer):
    movement_reference = serializers.CharField(source='movement.reference', read_only=True)
    vehicle_registration = serializers.CharField(source='movement.vehicle.registration', read_only=True)
    driver_name = serializers.CharField(source='movement.driver.full_name', read_only=True)

    class Meta:
        model = m.Incident
        fields = '__all__'
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value


class OperationsDocumentSerializer(serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = m.OperationsDocument
        fields = '__all__'
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at', 'original_name']

    def validate_file(self, value):
        return validate_file(value)

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value

    def get_download_url(self, obj):
        if not obj.file:
            return None
        return self.context['request'].build_absolute_uri(reverse('logistics-operations-document-download', args=[obj.pk]))


class ComplianceFindingSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.ComplianceFinding
        fields = '__all__'
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value


class QualityRecordSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.QualityRecord
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value


class OperationsEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = m.OperationsEvent
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value


class ActionItemSerializer(serializers.ModelSerializer):
    movement_reference = serializers.CharField(source='related_movement.reference', read_only=True)

    class Meta:
        model = m.ActionItem
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_company(self, value):
        if self.instance and value.pk != self.instance.company_id:
            raise serializers.ValidationError('The company cannot be changed.')
        return value


class TransportRequestDeclineSerializer(serializers.Serializer):
    reason = serializers.CharField()


class MovementAssignSerializer(serializers.Serializer):
    vehicle = serializers.PrimaryKeyRelatedField(queryset=m.Vehicle.objects.filter(is_active=True), required=False)
    driver = serializers.PrimaryKeyRelatedField(queryset=m.Driver.objects.filter(is_active=True), required=False)


class MovementStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=m.Movement._meta.get_field('status').choices)
    occurred_at = serializers.DateTimeField(required=False)
    eta_at = serializers.DateTimeField(required=False)
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, required=False)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, required=False)
    note = serializers.CharField(required=False, allow_blank=True)


class DeliveryCompleteSerializer(serializers.Serializer):
    received_quantity = serializers.DecimalField(max_digits=14, decimal_places=3)
    receipt_reference = serializers.CharField(max_length=80, required=False, allow_blank=True)
    custody_transferred_at = serializers.DateTimeField(required=False)


class IncidentResolveSerializer(serializers.Serializer):
    resolution = serializers.CharField()
    status = serializers.ChoiceField(choices=m.IncidentStatus.choices, default=m.IncidentStatus.RESOLVED)
