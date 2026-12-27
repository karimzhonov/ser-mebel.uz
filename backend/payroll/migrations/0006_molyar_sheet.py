"""«Molyar» salary sheet: painted work per order ID in $ (the office's Excel sheet of a
painter — Jasur, Ahmadilla), minus fines, absent days, deductions and advances."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("payroll", "0005_salary_period_follows_next_month_pay_day"),
    ]

    operations = [
        migrations.AlterField(
            model_name="salarysheet",
            name="kind",
            field=models.CharField(
                choices=[
                    ("oddiy", "Oddiy oylik (fiksa)"),
                    ("sborka", "Sborka / ishbay (buyurtmalar bo'yicha)"),
                    ("ofis", "Ofis xodimi (oklad + bonus)"),
                    ("menejer", "Menejer (fiksa + bonus)"),
                    ("sotuv", "Sotuv (fiksa + bonuslar)"),
                    ("zamer", "Zamer (fiksa + bonuslar)"),
                    ("molyar", "Molyar (bo'yalgan ishlar, $)"),
                ],
                max_length=16,
                verbose_name="Turi",
            ),
        ),
        migrations.AlterField(
            model_name="sheetline",
            name="section",
            field=models.CharField(
                choices=[
                    ("job", "Bajarilgan ish (so'm)"),
                    ("taken", "Olingan zakaz ($)"),
                    ("delivered", "Topshirilgan zakaz ($)"),
                    ("collect", "Pul yechish bonusi"),
                    ("deduction", "Ushlanma"),
                    ("car", "Mashina puli"),
                    ("paint", "Bo'yalgan ish ($)"),
                ],
                max_length=16,
            ),
        ),
    ]
