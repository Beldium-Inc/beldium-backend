from django.urls import path

from manufacturing_hub.views import (
    HubAppointmentView, HubAuditView, HubBidView, HubContextView, HubCostView, HubDraftRecordView,
    HubDiscrepancyView, HubFacilityView, HubIntegrationEventOutboxView, HubIntegrationView,
    HubInvitationView, HubJourneyView, HubProfessionalApplicationView,
    HubRequirementView, InstitutionApplicationView,
)


class InvitationAcceptEndpoint(HubInvitationView):
    def post(self, request):
        return self.accept(request)


class ProfessionalSubmitEndpoint(HubProfessionalApplicationView):
    def post(self, request):
        return self.submit(request)


class ProfessionalDecisionEndpoint(HubProfessionalApplicationView):
    def post(self, request, pk):
        return self.decide(request, pk)


class AppointmentEndEndpoint(HubAppointmentView):
    http_method_names = ["post", "options"]

    def post(self, request, pk):
        return self.end(request, pk)


class InstitutionDocumentEndpoint(InstitutionApplicationView):
    def post(self, request):
        return self.add_document(request)


class InstitutionSubmitEndpoint(InstitutionApplicationView):
    def post(self, request):
        return self.submit(request)


class InstitutionReopenEndpoint(InstitutionApplicationView):
    def post(self, request):
        return self.reopen(request)


class InstitutionWithdrawEndpoint(InstitutionApplicationView):
    def post(self, request):
        return self.withdraw(request)


class ProfessionalDocumentEndpoint(HubProfessionalApplicationView):
    def post(self, request):
        return self.add_document(request)


class JourneyStepEndpoint(HubJourneyView):
    def post(self, request, reference_value):
        return self.step(request, reference_value)


class DiscrepancyEndpoint(HubDiscrepancyView):
    def patch(self, request, reference_value):
        return super().patch(request, reference_value)


urlpatterns = [
    path("context/", HubContextView.as_view(), name="manufacturing-hub-context"),
    path("applications/institution/", InstitutionApplicationView.as_view(), name="manufacturing-hub-institution-application"),
    path("applications/institution/documents/", InstitutionDocumentEndpoint.as_view(), name="manufacturing-hub-institution-documents"),
    path("applications/institution/submit/", InstitutionSubmitEndpoint.as_view(), name="manufacturing-hub-institution-submit"),
    path("applications/institution/reopen/", InstitutionReopenEndpoint.as_view(), name="manufacturing-hub-institution-reopen"),
    path("applications/institution/withdraw/", InstitutionWithdrawEndpoint.as_view(), name="manufacturing-hub-institution-withdraw"),
    path("invitations/", HubInvitationView.as_view(), name="manufacturing-hub-invitations"),
    path("invitations/accept/", InvitationAcceptEndpoint.as_view(), name="manufacturing-hub-invitation-accept"),
    path("professionals/", HubProfessionalApplicationView.as_view(), name="manufacturing-hub-professionals"),
    path("professionals/stages/<int:stage>/", HubProfessionalApplicationView.as_view(), name="manufacturing-hub-professional-stage"),
    path("professionals/documents/", ProfessionalDocumentEndpoint.as_view(), name="manufacturing-hub-professional-documents"),
    path("professionals/submit/", ProfessionalSubmitEndpoint.as_view(), name="manufacturing-hub-professional-submit"),
    path("professionals/<uuid:pk>/decision/", ProfessionalDecisionEndpoint.as_view(), name="manufacturing-hub-professional-decision"),
    path("appointments/", HubAppointmentView.as_view(), name="manufacturing-hub-appointments"),
    path("appointments/<uuid:pk>/end/", AppointmentEndEndpoint.as_view(), name="manufacturing-hub-appointment-end"),
    path("facilities/", HubFacilityView.as_view(), name="manufacturing-hub-facilities"),
    path("journeys/", HubJourneyView.as_view(), name="manufacturing-hub-journeys"),
    path("journeys/<str:reference_value>/steps/", JourneyStepEndpoint.as_view(), name="manufacturing-hub-journey-step"),
    path("bids/", HubBidView.as_view(), name="manufacturing-hub-bids"),
    path("discrepancies/", HubDiscrepancyView.as_view(), name="manufacturing-hub-discrepancies"),
    path("discrepancies/<str:reference_value>/", DiscrepancyEndpoint.as_view(), name="manufacturing-hub-discrepancy-detail"),
    path("requirements/", HubRequirementView.as_view(), name="manufacturing-hub-requirements"),
    path("costs/", HubCostView.as_view(), name="manufacturing-hub-costs"),
    path("registers/", HubDraftRecordView.as_view(), name="manufacturing-hub-registers"),
    path("audit/", HubAuditView.as_view(), name="manufacturing-hub-audit"),
    path("events/", HubIntegrationEventOutboxView.as_view(), name="manufacturing-hub-events"),
    path("integrations/<str:kind>/", HubIntegrationView.as_view(), name="manufacturing-hub-integration"),
]
