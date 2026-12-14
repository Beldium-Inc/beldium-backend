from django.db import migrations


def seed(apps, schema_editor):
    Dashboard = apps.get_model("onboarding", "OnboardingDashboard")
    Option = apps.get_model("onboarding", "OnboardingOption")
    partner, _ = Dashboard.objects.update_or_create(
        sector="finance", key="partner",
        defaults={"label": "Finance compliance partner", "description": "Firms reviewing finance applications for Beldium.", "order": 0, "enabled": True},
    )
    Option.objects.update_or_create(
        dashboard=partner, key="register",
        defaults={"kind": "register", "label": "Register a finance compliance firm", "description": "Create your firm's account and complete its application.", "role": "compliance-org", "org_path": "new", "order": 0, "enabled": True},
    )
    operator, _ = Dashboard.objects.update_or_create(
        sector="finance", key="applicant",
        defaults={"label": "Financing institution", "description": "Institutions applying to participate in Beldium Finance.", "order": 1, "enabled": True},
    )
    Option.objects.update_or_create(
        dashboard=operator, key="register",
        defaults={"kind": "register", "label": "Register a financing institution", "description": "Create your institution's account and begin its application.", "role": "finance-institution", "org_path": "new", "order": 0, "enabled": True},
    )
    # Regulators request access through the existing approved, read-only flow.
    Option.objects.update_or_create(
        dashboard=partner, key="regulatory",
        defaults={"kind": "regulatory", "label": "Regulatory access", "description": "Request read-only finance access for your agency, subject to Beldium approval.", "role": "regulator-org", "order": 1, "enabled": True},
    )


def unseed(apps, schema_editor):
    apps.get_model("onboarding", "OnboardingDashboard").objects.filter(sector="finance").delete()


class Migration(migrations.Migration):
    dependencies = [("onboarding", "0003_alter_onboardingdashboard_sector_and_more")]
    operations = [migrations.RunPython(seed, unseed)]
