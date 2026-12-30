from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ("manufacturing", "0004_manufacturingintegrationevent_delivery_attempts_and_more"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="manufacturingapplication",
            name="mfg_application_name_ci_unique",
        ),
        migrations.AddConstraint(
            model_name="manufacturingapplication",
            constraint=models.UniqueConstraint(
                models.functions.Lower("institution_name"),
                condition=~Q(status__in=["Declined", "Withdrawn"]),
                name="mfg_active_application_name_ci_unique",
            ),
        ),
    ]
