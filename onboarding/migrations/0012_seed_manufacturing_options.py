from django.db import migrations


def seed_manufacturing(apps, schema_editor):
    Dashboard = apps.get_model("onboarding", "OnboardingDashboard")
    Option = apps.get_model("onboarding", "OnboardingOption")
    partner, _ = Dashboard.objects.get_or_create(
        sector="manufacturing", key="partner",
        defaults={"label": "Manufacturing compliance", "description": "Read only regulator access and approved professional access.", "order": 1},
    )
    applicant, _ = Dashboard.objects.get_or_create(
        sector="manufacturing", key="applicant",
        defaults={"label": "Manufacturing institution", "description": "Register a manufacturing institution or join one that is already on Beldium.", "order": 0},
    )
    rows = [
        (partner, "regulatory", "regulatory", "Regulatory access", "For a government regulator or oversight agency. Request read only access to manufacturing.", "regulator-org", "", "Read only · approved by Beldium"),
        (partner, "regulator-officer", "specific", "Join your agency's regulator account", "Your agency already has manufacturing access. Enter the join code shared by its administrator.", "regulator-officer", "existing", "Read only"),
        (applicant, "register", "register", "Register a new manufacturing institution", "Create an institutional identity and submit for independent assessment.", "participant", "new", "You become the administrator"),
        (applicant, "join", "join", "Join an existing manufacturing institution", "Use your institution's join code or invitation link.", "participant-member", "existing", "Membership is approved by the institution"),
    ]
    for order, (dashboard, key, kind, label, description, role, org_path, note) in enumerate(rows):
        Option.objects.update_or_create(
            dashboard=dashboard, key=key,
            defaults={"kind": kind, "label": label, "description": description, "role": role, "org_path": org_path, "note": note, "order": order},
        )


def unseed_manufacturing(apps, schema_editor):
    Dashboard = apps.get_model("onboarding", "OnboardingDashboard")
    Dashboard.objects.filter(sector="manufacturing").delete()


class Migration(migrations.Migration):
    dependencies = [("onboarding", "0011_alter_onboardingdashboard_sector_and_more")]
    operations = [migrations.RunPython(seed_manufacturing, unseed_manufacturing)]
