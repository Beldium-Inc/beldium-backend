# Transaction evidence access follows the platform fee migrations.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('ecosystem', '0004_transaction_platform_fee_base_amount_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='transaction',
            name='compliance_partners',
            field=models.ManyToManyField(blank=True, related_name='transactions_as_compliance_partner', to='organisations.organisation'),
        ),
        migrations.AddField(
            model_name='transactionstageevent',
            name='actor_role',
            field=models.CharField(blank=True, max_length=40),
        ),
    ]
