"""«Bekor qilish» (order cancellation): the category the client's refund is booked in.

«💸 Mijozga qaytarildi» is an expense of the owner's wallet that is NOT a company expense
(excluded) and not an order cost: it lowers what the client has paid (accounting.services
order_stats / summary)."""

from django.db import migrations


def forward(apps, schema_editor):
    Category = apps.get_model("accounting", "FinanceCategory")
    Category.objects.get_or_create(
        code="mijozga_qaytarish",
        defaults=dict(
            kind="expense",
            emoji="💸",
            name="Mijozga qaytarildi (bekor qilingan buyurtma)",
            keywords=[],
            color="#DC2626",
            ordering=997,
            is_active=True,
            no_order=False,
            admin_only=True,
            excluded=True,
        ),
    )


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0026_overhead"),
    ]

    operations = [
        migrations.RunPython(forward, migrations.RunPython.noop),
    ]
