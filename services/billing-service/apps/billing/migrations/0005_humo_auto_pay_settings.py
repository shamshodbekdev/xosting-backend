from django.db import migrations, models


def create_singleton(apps, schema_editor):
    apps.get_model("billing", "HumoAutoPaySettings").objects.get_or_create(pk=1)


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0004_card_transfers"),
    ]

    operations = [
        migrations.CreateModel(
            name="HumoAutoPaySettings",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "is_enabled",
                    models.BooleanField(
                        default=True,
                        help_text=(
                            "Offer HUMO transfers with automatic confirmation via @HUMOcardbot."
                        ),
                        verbose_name="HUMO Auto Pay enabled",
                    ),
                ),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "HUMO Auto Pay settings",
                "verbose_name_plural": "HUMO Auto Pay settings",
            },
        ),
        migrations.RunPython(create_singleton, migrations.RunPython.noop),
    ]
