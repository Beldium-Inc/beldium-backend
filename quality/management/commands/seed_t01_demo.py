"""Sets up people, organisations, a mine site and a buyer spec for walking
one T-01 batch through S01 to S10 by hand on a local database.

Refused outside ci, local and development: it creates accounts. With
--fill-placeholders it also enters made up TEST values for every Q&C setting
that is still a placeholder, each with the reason "LOCAL TEST VALUE, not
from Q&C", so the flow can run. Never use those values anywhere real.
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.models import User
from common.environment_guard import require_safe_environment
from mining.models import MineSite
from organisations.models import MembershipRole, Organisation, OrganisationMembership, OrganisationType
from quality import rules
from quality import models as m

PASSWORD = "Pilot-Test-2026!"
SITE = ("9.896527", "8.858331")
TWELVE = [f"Test evidence item {n}" for n in range(1, 13)]

ORGS = {
    "supplier": ("T01 Demo Supplier Mine", OrganisationType.MINING_COMPANY),
    "inspector": ("T01 Demo Inspection Body", OrganisationType.INSPECTION_BODY),
    "sampler": ("T01 Demo Sampling Company", OrganisationType.COMPLIANCE_PARTNER),
    "logistics": ("T01 Demo Logistics", OrganisationType.COMPLIANCE_PARTNER),
    "lab": ("T01 Demo Laboratory", OrganisationType.LABORATORY),
    "buyer": ("T01 Demo Buyer", OrganisationType.COMPLIANCE_PARTNER),
}
# email, organisation key or None, stored role code or None, is_staff
PEOPLE = {
    "qc": ("t01.qc@beldium.local", None, "QC", True),
    "qc2": ("t01.qc2@beldium.local", None, "QC", True),
    "approver": ("t01.approver@beldium.local", None, "CEO", True),
    "supplier": ("t01.supplier@beldium.local", "supplier", None, False),
    "inspector": ("t01.inspector@beldium.local", "inspector", None, False),
    "sampler": ("t01.sampler@beldium.local", "sampler", "SMP", False),
    "driver": ("t01.driver@beldium.local", "logistics", "LOG", False),
    "lab": ("t01.lab@beldium.local", "lab", None, False),
    "buyer": ("t01.buyer@beldium.local", "buyer", "BYR", False),
}


def test_values(approver_email):
    return {
        "mineral_codes": ["SN", "AU"],
        "id_sequence_rule": {kind: {"prefix": f"TEST-{kind.upper()}", "digits": 6}
                             for kind in ("batch", "sample", "assignment", "test_request", "certificate")},
        "seal_number_prefix": "TEST-GS-",
        "assignment_number_prefix": "TEST-ASG",
        "device_clock_gap_seconds": 600,
        "custody_time_gap_minutes": 1440,
        "gps_tolerance_site_verification_m": 200,
        "gps_tolerance_custody_m": 100,
        "hold_deadline_days": 14,
        "borderline_rule": {"Sn": "TEST RULE", "As": "TEST RULE"},
        "evidence_package_items": TWELVE,
        "second_approver_email": approver_email,
    }


class Command(BaseCommand):
    help = "Local only: people, organisations and data for a hand run of one T-01 batch."

    def add_arguments(self, parser):
        parser.add_argument("--fill-placeholders", action="store_true",
                            help="Enter made up TEST values for every Q&C placeholder setting.")

    def handle(self, *args, **options):
        require_safe_environment("seed_t01_demo")
        orgs = {}
        for key, (name, org_type) in ORGS.items():
            orgs[key], _ = Organisation.objects.get_or_create(name=name, defaults={
                "organisation_type": org_type, "registration_number": f"T01-{key.upper()}",
                "verification_status": "verified",
            })
        people = {}
        for key, (email, org_key, code, is_staff) in PEOPLE.items():
            user = User.objects.filter(email=email).first()
            if user is None:
                user = User.objects.create_user(email=email, password=PASSWORD, is_staff=is_staff,
                                                email_verified_at=timezone.now())
            people[key] = user
            organisation = orgs.get(org_key) if org_key else None
            if organisation:
                OrganisationMembership.objects.get_or_create(
                    organisation=organisation, user=user, defaults={"role": MembershipRole.OWNER})
            if code and not m.QualityRoleAssignment.objects.filter(user=user, role_id=code).exists():
                m.QualityRoleAssignment.objects.create(
                    user=user, role_id=code, organisation=organisation, status=m.RoleAssignmentStatus.ACTIVE,
                    valid_from=timezone.localdate(), decision_reason="Local T-01 demo",
                )
        site, _ = MineSite.objects.get_or_create(
            name="T01 Demo Pit", organisation=orgs["supplier"],
            defaults={"mineral": "tin", "latitude": SITE[0], "longitude": SITE[1]},
        )
        spec, _ = m.BuyerSpec.objects.get_or_create(name="T01 Demo Tin Spec", defaults={
            "buyer_org": orgs["buyer"].name, "buyer_organisation": orgs["buyer"], "material": "tin",
            "limits": [
                {"analyte": "Sn", "unit": "%", "min": "60", "max": "", "method": "XRF"},
                {"analyte": "As", "unit": "%", "min": "", "max": "0.5", "method": "ICP-MS"},
            ],
        })
        if options["fill_placeholders"]:
            for key, value in test_values(people["approver"].email).items():
                if not rules.is_placeholder(key):
                    continue
                rules.change(m.QualitySetting.objects.get(pk=key), value=value, effective_from=timezone.now(),
                             reason="LOCAL TEST VALUE, not from Q&C", user=people["qc"])
                self.stdout.write(f"Test value entered for {key}")
        self.stdout.write(f"Password for every t01.*@beldium.local account: {PASSWORD}")
        for key, org in orgs.items():
            self.stdout.write(f"{key}_org_id={org.pk}")
        self.stdout.write(f"mine_site_id={site.pk}")
        self.stdout.write(f"buyer_spec_id={spec.pk}")
