from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("manufacturing_hub", "0003_hubjourney_delivered_quantity"),
    ]

    operations = [
        migrations.AlterField(
            model_name="institutionapplication",
            name="status",
            field=models.CharField(
                choices=[
                    ("Draft", "Draft"),
                    ("Pending independent assessment", "Pending independent assessment"),
                    ("Additional information required", "Additional information required"),
                    ("Approved", "Approved"),
                    ("Conditionally approved", "Conditionally approved"),
                    ("Suspended", "Suspended"),
                    ("Deferred", "Deferred"),
                    ("Declined", "Declined"),
                    ("Withdrawn", "Withdrawn"),
                ],
                db_index=True,
                default="Draft",
                max_length=50,
            ),
        ),
    ]
