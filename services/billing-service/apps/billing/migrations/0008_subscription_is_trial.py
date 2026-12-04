from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0007_plan_change"),
    ]

    operations = [
        migrations.AddField(
            model_name="subscription",
            name="is_trial",
            field=models.BooleanField(default=False),
        ),
    ]
