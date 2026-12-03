"""«Bekor qilish»: the CANCELLED order status and OrderCancellation (why / refund)."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("order", "0025_backfill_location"),
        ("accounting", "0027_client_refund_category"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="historicalorder",
            name="status",
            field=models.CharField(
                choices=[
                    ("waiting", "Ожидание"),
                    ("created", "Создан"),
                    ("detailing", "Деталировка"),
                    ("working", "Заказ на сырье"),
                    ("assembly", "Сборка"),
                    ("installing", "Установка"),
                    ("done", "Готов"),
                    ("cancelled", "Отменён"),
                ],
                db_index=True,
                default="created",
                max_length=32,
                verbose_name="Статус",
            ),
        ),
        migrations.AlterField(
            model_name="order",
            name="status",
            field=models.CharField(
                choices=[
                    ("waiting", "Ожидание"),
                    ("created", "Создан"),
                    ("detailing", "Деталировка"),
                    ("working", "Заказ на сырье"),
                    ("assembly", "Сборка"),
                    ("installing", "Установка"),
                    ("done", "Готов"),
                    ("cancelled", "Отменён"),
                ],
                db_index=True,
                default="created",
                max_length=32,
                verbose_name="Статус",
            ),
        ),
        migrations.CreateModel(
            name="OrderCancellation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("from_status", models.CharField(max_length=32)),
                ("reason", models.TextField()),
                ("cancelled_at", models.DateTimeField(auto_now_add=True)),
                ("paid_uzs", models.DecimalField(decimal_places=2, default=0, max_digits=16)),
                ("spent_uzs", models.DecimalField(decimal_places=2, default=0, max_digits=16)),
                (
                    "suggested_refund",
                    models.DecimalField(decimal_places=2, default=0, max_digits=16),
                ),
                ("refund_amount", models.DecimalField(decimal_places=2, default=0, max_digits=16)),
                ("refund_currency", models.CharField(default="UZS", max_length=3)),
                (
                    "refund_orig",
                    models.DecimalField(blank=True, decimal_places=2, max_digits=16, null=True),
                ),
                ("restored_at", models.DateTimeField(blank=True, null=True)),
                (
                    "cancelled_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "order",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="cancellations",
                        to="order.order",
                    ),
                ),
                (
                    "refund_operation",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="accounting.operation",
                    ),
                ),
                (
                    "restored_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["-cancelled_at", "-id"],
            },
        ),
        migrations.AddConstraint(
            model_name="ordercancellation",
            constraint=models.UniqueConstraint(
                condition=models.Q(("restored_at__isnull", True)),
                fields=("order",),
                name="uniq_open_order_cancellation",
            ),
        ),
    ]
