from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0008_subscription_is_trial"),
    ]

    operations = [
        migrations.AddField(
            model_name="wallettransaction",
            name="idempotency_key",
            field=models.CharField(blank=True, max_length=80, null=True, unique=True),
        ),
    ]
