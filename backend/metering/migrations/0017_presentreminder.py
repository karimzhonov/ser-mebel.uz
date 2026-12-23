import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("metering", "0016_offer_stage2"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PresentReminder",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("text", models.CharField(max_length=500, verbose_name="Vazifa")),
                ("remind_at", models.DateTimeField(verbose_name="Qachon eslatish")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("done_at", models.DateTimeField(blank=True, null=True)),
                ("notified_at", models.DateTimeField(blank=True, null=True)),
                (
                    "assigned_to",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="present_reminders",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="Kimga",
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "done_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "metering",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="present_reminders",
                        to="metering.metering",
                    ),
                ),
            ],
            options={
                "verbose_name": "Mijoz bo'yicha eslatma",
                "verbose_name_plural": "Mijoz bo'yicha eslatmalar",
                "ordering": ["remind_at", "pk"],
                "indexes": [
                    models.Index(fields=["metering", "done_at"], name="met_prm_open"),
                    models.Index(
                        condition=models.Q(done_at__isnull=True, notified_at__isnull=True),
                        fields=["remind_at"],
                        name="met_prm_pending",
                    ),
                ],
            },
        ),
    ]
