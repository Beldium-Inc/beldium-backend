from django.urls import path
from rest_framework.routers import DefaultRouter

from quality import batch_views, views

router = DefaultRouter()
router.register("applications", views.QualityApplicationViewSet, basename="quality-application")
router.register("professional-applications", views.QualityProfessionalApplicationViewSet, basename="quality-professional-application")
router.register("samples", views.SampleViewSet, basename="quality-sample")
router.register("certificates", views.CertificateViewSet, basename="quality-certificate")
router.register("buyer-specs", views.BuyerSpecViewSet, basename="quality-buyer-spec")
router.register("non-conformities", views.NonConformityViewSet, basename="quality-non-conformity")
router.register("roles", views.QualityRoleViewSet, basename="quality-role")
router.register("role-assignments", views.QualityRoleAssignmentViewSet, basename="quality-role-assignment")
router.register("audit-log", views.QualityAuditLogViewSet, basename="quality-audit-log")
router.register("settings", views.QualitySettingViewSet, basename="quality-setting")
router.register("notifications", views.QualityNotificationViewSet, basename="quality-notification")
router.register("batches", batch_views.BatchViewSet, basename="quality-batch")
router.register("second-approvals", batch_views.SecondApprovalViewSet, basename="quality-second-approval")

urlpatterns = [
    path("me/", views.SummaryView.as_view(), {"kind": "me"}, name="quality-me"),
    path("dashboard/", views.SummaryView.as_view(), {"kind": "dashboard"}, name="quality-dashboard"),
    path("certificates/verify/<str:verification_hash>/", views.CertificateVerificationView.as_view(), name="quality-certificate-verify"),
] + router.urls
