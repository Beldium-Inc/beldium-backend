from django.test import TestCase

from accounts.models import User
from compliance.models import ComplianceApplication
from ecosystem.permissions import visible_organisation_filter
from organisations.models import Organisation, OrganisationMembership, OrganisationType


class EcosystemSectorScopeTests(TestCase):
    def test_logistics_partner_does_not_get_platform_wide_marketplace_access(self):
        user = User.objects.create_user("logistics.reviewer@example.test", "Password-2026!")
        partner = Organisation.objects.create(name="Logistics Review", organisation_type=OrganisationType.COMPLIANCE_PARTNER,
                                              verification_status="verified")
        ComplianceApplication.objects.create(organisation=partner, sector="logistics")
        OrganisationMembership.objects.create(organisation=partner, user=user, role="reviewer")
        self.assertEqual(visible_organisation_filter(user), {partner.pk})
