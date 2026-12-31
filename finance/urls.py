from rest_framework.routers import DefaultRouter

from finance.views import InvoiceViewSet, PaymentViewSet
from finance.views import (
    FinanceEvidenceRequirementsView, FinanceApplicationView, FinanceEvidenceView,
    FinanceEvidenceDownloadView, FinanceComplianceCaseView,
    FinanceEvidenceUploadStartView, FinanceEvidenceUploadCompleteView,
    FinanceInstitutionInvitationsView, FinanceInvitationAcceptView, FinanceMembershipRequestView,
    FinanceMembershipDecisionView, FinanceAuthorityProposalView, FinanceAuthorityDecisionView,
    FinanceProductView, FinanceTransactionsView, FinanceSectorEventView, FinanceTransactionActionView,
    FinanceProductReviewView,
    FinanceComplianceResponseView,
    FinanceComplianceCasesView, FinanceComplianceCaseDetailView,
    FinanceProductListView, FinanceProductDetailView,
    FinanceTransactionListView, FinanceTransactionDetailView,
)
from django.urls import path

router = DefaultRouter()
router.register("invoices", InvoiceViewSet, basename="finance-invoice")
router.register("payments", PaymentViewSet, basename="finance-payment")

urlpatterns = [
    path("evidence/requirements/", FinanceEvidenceRequirementsView.as_view(), name="finance-evidence-requirements"),
    path("applications/current/", FinanceApplicationView.as_view(), name="finance-application-current"),
    path("applications/current/evidence/", FinanceEvidenceView.as_view(), name="finance-application-evidence"),
    path("applications/current/evidence/uploads/", FinanceEvidenceUploadStartView.as_view(), name="finance-evidence-upload-start"),
    path("applications/current/evidence/uploads/<uuid:upload_id>/complete/", FinanceEvidenceUploadCompleteView.as_view(), name="finance-evidence-upload-complete"),
    path("evidence/<uuid:document_id>/download/", FinanceEvidenceDownloadView.as_view(), name="finance-evidence-download"),
    path("compliance/cases/", FinanceComplianceCasesView.as_view(), name="finance-compliance-cases"),
    path("compliance/cases/<uuid:case_id>/", FinanceComplianceCaseDetailView.as_view(), name="finance-compliance-case-detail"),
    path("compliance/requests/<uuid:request_id>/respond/", FinanceComplianceResponseView.as_view(), name="finance-compliance-request-response"),
    path("institutions/<uuid:institution_id>/invitations/", FinanceInstitutionInvitationsView.as_view(), name="finance-invitations"),
    path("invitations/accept/", FinanceInvitationAcceptView.as_view(), name="finance-invitation-accept"),
    path("institutions/<uuid:institution_id>/membership-requests/", FinanceMembershipRequestView.as_view(), name="finance-membership-request"),
    path("membership-requests/<uuid:request_id>/decision/", FinanceMembershipDecisionView.as_view(), name="finance-membership-decision"),
    path("institutions/<uuid:institution_id>/authority/", FinanceAuthorityProposalView.as_view(), name="finance-authority-proposals"),
    path("authority/<uuid:proposal_id>/decision/", FinanceAuthorityDecisionView.as_view(), name="finance-authority-decision"),
    path("institutions/<uuid:institution_id>/products/", FinanceProductListView.as_view(), name="finance-products"),
    path("institutions/<uuid:institution_id>/products/<uuid:product_id>/", FinanceProductDetailView.as_view(), name="finance-product-detail"),
    path("products/<uuid:product_id>/review/", FinanceProductReviewView.as_view(), name="finance-product-review"),
    path("transactions/", FinanceTransactionListView.as_view(), name="finance-transactions"),
    path("transactions/<uuid:transaction_id>/", FinanceTransactionDetailView.as_view(), name="finance-transaction-detail"),
    path("transactions/<uuid:transaction_id>/actions/<str:action>/", FinanceTransactionActionView.as_view(), name="finance-transaction-action"),
    path("sector-events/", FinanceSectorEventView.as_view(), name="finance-sector-event"),
] + router.urls
