from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("manufacturing_hub", "0002_hubbid_facility"),
    ]

    operations = [
        migrations.AddField(
            model_name="hubjourney",
            name="delivered_quantity",
            field=models.DecimalField(decimal_places=3, default=0, max_digits=14),
        ),
    ]
