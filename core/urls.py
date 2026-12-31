from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from accounts.admin_login import AdminLoginForm

# The admin asks for the account's authenticator code after the password and
# limits failed sign-ins (accounts/admin_login.py).
admin.site.login_form = AdminLoginForm
admin.site.login_template = "admin/beldium_login.html"

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/auth/", include("accounts.urls")),
    path("api/v1/", include("organisations.urls")),
    path("api/v1/onboarding/", include("onboarding.urls")),
    path("api/v1/", include("compliance.urls")),
    path("api/v1/processing/", include("processing.urls")),
    path("api/v1/logistics/", include("logistics.urls")),
    path("api/v1/export/", include("export.urls")),
    path("api/v1/warehousing/", include("warehousing.urls")),
    path("api/v1/mining/", include("mining.urls")),
    path("api/v1/marketplace/", include("marketplace.urls")),
    path("api/v1/quality/", include("quality.urls")),
    path("api/v1/finance/", include("finance.urls")),
    path("api/v1/insurance/", include("insurance.urls")),
    path("api/v1/manufacturing/compliance/", include("manufacturing.urls")),
    path("api/v1/manufacturing/hub/", include("manufacturing_hub.urls")),
    path("api/v1/ecosystem/", include("ecosystem.urls")),
    path("api/v1/careers/", include("careers.urls")),
    path("api/v1/vault/", include("vault.urls")),
    path("api/v1/governance/", include("governance.urls")),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
]

# MEDIA_ROOT is deliberately not routed here. Compliance uploads are private, and
# django.views.static.serve applies no access control at all, so every stored
# document would be readable by URL. They are served instead by the authenticated
# download actions on ComplianceApplicationViewSet.
