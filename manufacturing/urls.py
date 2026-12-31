from django.urls import path

from manufacturing.access_views import (
    AccessRequestView, AssignmentView, ExternalInstitutionView,
    InvitationView, ProfessionalApplicationMeView, ProfessionalReviewView,
    ProfessionalStageView, ProfessionalSubmitView, ProfessionalRenewalView,
    ResumeEvidenceView, ExternalInstitutionPeopleView, ProfessionalBootstrapView,
    ProfessionalBootstrapCancelView,
)
from manufacturing.views import (
    AppealView, ApplicationView, AuditView, CapacityView, ConfigView,
    EligibilityView, EvidenceRequestView, IntegrationEventRetryView, IntegrationEventView,
    MonitoringView, NotificationView, ReadinessView, RegisterOutcomeView,
    RegisterView, RegulatorReadView,
)


class InvitationAcceptEndpoint(InvitationView):
    def post(self, request):
        return self.accept(request)


class InvitationRevokeEndpoint(InvitationView):
    def post(self, request, pk):
        return self.patch(request, pk)


class ApplicationOutcomeEndpoint(ApplicationView):
    def post(self, request, pk):
        return self.outcome(request, pk)


class AccessRequestReviewEndpoint(AccessRequestView):
    def post(self, request, pk):
        return super().post(request, pk=pk)


class ExternalInstitutionAcceptEndpoint(ExternalInstitutionView):
    def post(self, request):
        return self.accept_administrator(request)


urlpatterns = [
    path("applications/", ApplicationView.as_view(), name="manufacturing-applications"),
    path("applications/<uuid:pk>/", ApplicationView.as_view(), name="manufacturing-application-detail"),
    path("applications/<uuid:pk>/outcome/", ApplicationOutcomeEndpoint.as_view(), name="manufacturing-application-outcome"),
    path("applications/<uuid:application_id>/evidence-requests/", EvidenceRequestView.as_view(), name="manufacturing-evidence-request"),
    path("registers/<str:kind>/", RegisterView.as_view(), name="manufacturing-register"),
    path("registers/records/<uuid:pk>/outcome/", RegisterOutcomeView.as_view(), name="manufacturing-register-outcome"),
    path("capacity/", CapacityView.as_view(), name="manufacturing-capacity-list"),
    path("capacity/<str:facility_reference>/", CapacityView.as_view(), name="manufacturing-capacity-detail"),
    path("transactions/readiness/", ReadinessView.as_view(), name="manufacturing-readiness"),
    path("applications/<uuid:application_id>/eligibility/", EligibilityView.as_view(), name="manufacturing-eligibility"),
    path("monitoring/", MonitoringView.as_view(), name="manufacturing-monitoring"),
    path("monitoring/<uuid:pk>/", MonitoringView.as_view(), name="manufacturing-monitoring-detail"),
    path("appeals/", AppealView.as_view(), name="manufacturing-appeals"),
    path("appeals/<uuid:pk>/", AppealView.as_view(), name="manufacturing-appeal-detail"),
    path("professionals/me/", ProfessionalApplicationMeView.as_view(), name="manufacturing-professional-me"),
    path("professionals/bootstrap/", ProfessionalBootstrapView.as_view(), name="manufacturing-professional-bootstrap"),
    path("professionals/bootstrap/<uuid:pk>/cancel/", ProfessionalBootstrapCancelView.as_view(), name="manufacturing-professional-bootstrap-cancel"),
    path("professionals/me/stages/<int:stage>/", ProfessionalStageView.as_view(), name="manufacturing-professional-stage"),
    path("professionals/me/submit/", ProfessionalSubmitView.as_view(), name="manufacturing-professional-submit"),
    path("professionals/me/resume-evidence/", ResumeEvidenceView.as_view(), name="manufacturing-professional-resume-evidence"),
    path("professionals/me/renewal/", ProfessionalRenewalView.as_view(), name="manufacturing-professional-renewal"),
    path("professionals/", ProfessionalReviewView.as_view(), name="manufacturing-professionals"),
    path("professionals/<uuid:pk>/", ProfessionalReviewView.as_view(), name="manufacturing-professional-detail"),
    path("professional-invitations/", InvitationView.as_view(), name="manufacturing-professional-invitations"),
    path("professional-invitations/accept/", InvitationAcceptEndpoint.as_view(), name="manufacturing-professional-invitation-accept"),
    path("professional-invitations/<uuid:pk>/revoke/", InvitationRevokeEndpoint.as_view(), name="manufacturing-professional-invitation-revoke"),
    path("professional-access-requests/", AccessRequestView.as_view(), name="manufacturing-access-requests"),
    path("professional-access-requests/<uuid:pk>/review/", AccessRequestReviewEndpoint.as_view(), name="manufacturing-access-request-review"),
    path("external-institutions/", ExternalInstitutionView.as_view(), name="manufacturing-external-institutions"),
    path("external-institutions/personnel/", ExternalInstitutionPeopleView.as_view(), name="manufacturing-external-institution-personnel"),
    path("external-institutions/accept/", ExternalInstitutionAcceptEndpoint.as_view(), name="manufacturing-external-institution-accept"),
    path("external-institutions/<uuid:pk>/", ExternalInstitutionView.as_view(), name="manufacturing-external-institution-detail"),
    path("assignments/", AssignmentView.as_view(), name="manufacturing-assignments"),
    path("audit/", AuditView.as_view(), name="manufacturing-audit"),
    path("events/", IntegrationEventView.as_view(), name="manufacturing-events"),
    path("events/<uuid:event_id>/retry/", IntegrationEventRetryView.as_view(), name="manufacturing-event-retry"),
    path("configuration/", ConfigView.as_view(), name="manufacturing-configuration"),
    path("notifications/", NotificationView.as_view(), name="manufacturing-notifications"),
    path("regulator/", RegulatorReadView.as_view(), name="manufacturing-regulator-read"),
]
