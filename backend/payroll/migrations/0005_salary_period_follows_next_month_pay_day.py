"""A pay day early in the month (1–24) now pays the PREVIOUS month's salary (owner:
«noyabr oyligi dekabrda beriladi»), so the period of a sheet moves one month on: pay
day 5, November = 6 Nov – 5 Dec (was 6 Oct – 5 Nov). Sheets that still carry the
old default period get the new one; a period typed by hand is left alone. Drafts and
sheets waiting for approval get their totals again; an approved sheet keeps its
frozen numbers until the boss returns and approves it again."""

from datetime import date, timedelta

from django.db import migrations

SAME_MONTH_PAY_DAY = 25


def _add_months(d: date, k: int) -> date:
    m = d.month - 1 + k
    return date(d.year + m // 12, m % 12 + 1, 1)


def _pay(first: date, day: int) -> date:
    last = (_add_months(first, 1) - timedelta(days=1)).day
    return first.replace(day=min(day, last))


def _old_period(month: date, day: int) -> tuple[date, date]:
    return _pay(_add_months(month, -1), day) + timedelta(days=1), _pay(month, day)


def _new_period(month: date, day: int) -> tuple[date, date]:
    return _pay(month, day) + timedelta(days=1), _pay(_add_months(month, 1), day)


def shift(apps, schema_editor):
    SalarySheet = apps.get_model("payroll", "SalarySheet")
    to_refresh = []
    for sh in SalarySheet.objects.select_related("worker").filter(
        worker__pay_day__isnull=False, worker__pay_day__lt=SAME_MONTH_PAY_DAY
    ):
        day = int(sh.worker.pay_day)
        month = sh.month.replace(day=1)
        if (sh.period_start, sh.period_end) != _old_period(month, day):
            continue  # typed by hand
        sh.period_start, sh.period_end = _new_period(month, day)
        sh.save(update_fields=["period_start", "period_end"])
        if sh.status != "approved":
            to_refresh.append(sh.pk)
    if to_refresh:
        from payroll.models import SalarySheet as Live
        from payroll.services import refresh_totals

        for sheet in Live.objects.filter(pk__in=to_refresh):
            refresh_totals(sheet)


class Migration(migrations.Migration):
    dependencies = [("payroll", "0004_book_costs_of_approved_sheets"), ("accounting", "0017_worker_salary")]

    operations = [migrations.RunPython(shift, migrations.RunPython.noop)]
