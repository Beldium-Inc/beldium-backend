# Adds the two settings the T-01 batch flow needs, both as placeholders, under
# a new rule version. Copied here so a later edit of quality/rules.py cannot
# change history.

from django.db import migrations
from django.utils import timezone

SEED = [
    ("evidence_package_items", "The 12 evidence package items", "", "text_list", "Q&C Partner", None,
     "TODO(Q&C Partner): send the 12 item checklist. Exactly 12 names."),
    ("second_approver_email", "Second approver for decisions and uploads on behalf of a company", "", "text",
     "Q&C Partner", None,
     "Decision 3. TODO(Q&C Partner): David is proposed for the pilot, not confirmed. Enter his account email once confirmed."),
]


def seed(apps, schema_editor):
    Setting = apps.get_model("quality", "QualitySetting")
    Change = apps.get_model("quality", "QualitySettingChange")
    Version = apps.get_model("quality", "QualityRuleVersion")
    missing = [row for row in SEED if not Setting.objects.filter(pk=row[0]).exists()]
    if not missing:
        return
    now = timezone.now()
    latest = Version.objects.order_by("-number").first()
    version = Version.objects.create(number=(latest.number + 1) if latest else 1, effective_from=now)
    for key, label, unit, value_type, owner, value, note in missing:
        setting = Setting.objects.create(key=key, label=label, unit=unit, value_type=value_type, owner=owner, note=note)
        Change.objects.create(
            setting=setting, value=value, effective_from=now, changed_at=now, rule_version=version,
            reason="Placeholder. Value not given yet.",
        )


class Migration(migrations.Migration):

    dependencies = [
        ("quality", "0015_batch_append_only_triggers"),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
