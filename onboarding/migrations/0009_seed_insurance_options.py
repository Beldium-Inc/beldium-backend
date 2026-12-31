from django.db import migrations


def seed(apps, schema_editor):
    Dashboard = apps.get_model("onboarding", "OnboardingDashboard")
    Option = apps.get_model("onboarding", "OnboardingOption")
    applicant, _ = Dashboard.objects.update_or_create(
        sector="insurance", key="applicant",
        defaults={"label": "Insurance Hub", "description": "Register an insurance institution, join a team or apply as an independent professional.", "order": 0, "enabled": True},
    )
    for key, kind, label, role, path, order in [
        ("register", "register", "Register an insurance institution", "participant", "new", 0),
        ("join", "join", "Join an existing institution", "participant", "existing", 1),
        ("professional", "specific", "Register as an independent insurance professional", "independent", "new", 2),
    ]:
        Option.objects.update_or_create(
            dashboard=applicant, key=key,
            defaults={"kind": kind, "label": label, "description": "Continue with the Insurance Hub application.", "role": role, "org_path": path, "order": order, "enabled": True},
        )
    partner, _ = Dashboard.objects.update_or_create(
        sector="insurance", key="partner",
        defaults={"label": "Insurance Compliance Hub", "description": "Beldium invited compliance reviewers and regulators.", "order": 1, "enabled": True},
    )
    Option.objects.update_or_create(
        dashboard=partner, key="regulatory",
        defaults={"kind": "regulatory", "label": "Regulatory access", "description": "Request read-only insurance oversight access, subject to Beldium approval.", "role": "regulator-org", "order": 0, "enabled": True},
    )


def unseed(apps, schema_editor):
    apps.get_model("onboarding", "OnboardingDashboard").objects.filter(sector="insurance").delete()


class Migration(migrations.Migration):
    dependencies = [("onboarding", "0008_participantequipment")]
    operations = [migrations.RunPython(seed, unseed)]
