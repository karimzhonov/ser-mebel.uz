"""«Molyar» salary sheet (payroll MOLYAR, the office's Excel sheet of a painter):
painted work per order ID in $ × the sheet's rate, minus fines / absent days /
deductions / advances; rows come from the team's finished «Molyar» parts of the
period, and the approved sheet costs those clients."""

from datetime import date, datetime
from decimal import Decimal

import pytest
from constance import config
from djmoney.money import Money

from accounting import services as S
from accounting.models import Worker
from order.painter.models import Painter, PainterPart, PainterType
from payroll.models import SheetCost

pytestmark = pytest.mark.django_db

URL = "/api/v1/finance/salary-sheets/"
RATE = 12000


@pytest.fixture(autouse=True)
def _rate(db):
    config.FIN_USD_RATE = float(RATE)


@pytest.fixture
def jasur(db):
    return Worker.objects.create(group="Molyarka", name="Jasur", position="molyar")


@pytest.fixture
def teams(db, make_staff):
    own = PainterType.objects.create(
        name="Jasur", price=Money(3, "USD"), user=make_staff(name="Jasur molyar")
    )
    other = PainterType.objects.create(
        name="Autsors", price=Money(2, "USD"), user=make_staff(name="Boshqa"), outsource=True
    )
    return own, other


def _part(order, team, square, *, done_on=None):
    """A part priced like order.painter.services._part_price (whole units: the column
    has 0 decimals); finished at noon of `done_on` (naive — USE_TZ is off)."""
    painter, _ = Painter.objects.get_or_create(order=order, defaults={"square": square})
    amount = (Decimal(str(team.price.amount)) * Decimal(str(square))).quantize(Decimal(1))
    part = PainterPart.objects.create(
        painter=painter, type=team, square=square, price=Money(amount, str(team.price.currency))
    )
    if done_on:
        at = datetime(done_on.year, done_on.month, done_on.day, 12, 0)
        PainterPart.objects.filter(pk=part.pk).update(done=True, done_at=at)
    return part


@pytest.fixture
def jobs(order_factory, teams):
    own, other = teams
    a, b, c, d = (order_factory() for _ in range(4))
    _part(a, own, 10, done_on=date(2026, 10, 5))  # 30 $
    _part(b, own, 20.5, done_on=date(2026, 10, 31))  # 61.5 → 62 $ (whole units), last day
    _part(c, own, 7, done_on=date(2026, 11, 3))  # after the period
    _part(c, other, 5, done_on=date(2026, 10, 10))  # another team
    _part(d, own, 4)  # not finished
    return a, b, c, d


def new(client, worker, month="2026-10"):
    r = client.post(URL, {"worker": worker.pk, "kind": "molyar", "month": month}, format="json")
    assert r.status_code == 201, r.data
    return r.data


def test_new_molyar_sheet_takes_the_teams_finished_parts_of_the_period(admin_api, jasur, jobs):
    a, b, _, _ = jobs
    s = new(admin_api, jasur)
    assert s["period_start"] == "2026-10-01" and s["period_end"] == "2026-10-31"
    paint = [x for x in s["lines"] if x["section"] == "paint"]
    assert [(x["order_ref"], Decimal(x["amount"]), x["currency"]) for x in paint] == [
        (str(a.order_number), Decimal("30"), "USD"),
        (str(b.order_number), Decimal("62"), "USD"),
    ]
    assert paint[1]["title"].endswith("20.5 m²")
    t = s["totals"]
    assert Decimal(t["earned_total"]) == 92 * RATE
    assert [k["key"] for k in s["sections"]] == ["paint", "deduction"]
    assert set(s["fields"]) == {"late", "absent"}


def test_molyar_maths_fines_deductions_advances_and_rest(admin_api, jasur, jobs, members):
    a, b, _, _ = jobs
    S.create_operation(
        member=members[0],
        kind="expense",
        amount=1_000_000,
        category_code="oylik",
        worker="Jasur",
        pay_type="Avans",
        on_date=date(2026, 10, 12),
        actor_admin=True,
    )
    s = new(admin_api, jasur)
    r = admin_api.patch(
        f"{URL}{s['id']}/",
        {
            "late_days": 2,
            "late_rate": "70000",
            "lines": [
                {"section": "paint", "order_ref": str(a.order_number), "amount": "9.85"},
                {"section": "paint", "order_ref": str(b.order_number), "amount": "94.88", "currency": "UZS"},
                {"section": "deduction", "title": "Beydjik", "amount": "50000"},
            ],
        },
        format="json",
    )
    assert r.status_code == 200, r.data
    t = r.data["totals"]
    paint = [x for x in r.data["lines"] if x["section"] == "paint"]
    assert {x["currency"] for x in paint} == {"USD"}  # always in $
    earned = Decimal("104.73") * RATE
    assert Decimal(t["earned_total"]) == earned
    assert Decimal(t["minus_total"]) == 140_000 + 50_000
    assert Decimal(t["advances_total"]) == 1_000_000
    assert Decimal(t["rest"]) == earned - 190_000 - 1_000_000


def test_painter_jobs_pick_marks_ids_paid_on_an_earlier_sheet(admin_api, jasur, jobs):
    a, b, _, _ = jobs
    old = new(admin_api, jasur, month="2026-09")  # period Sep: none of the parts
    assert not [x for x in old["lines"] if x["section"] == "paint"]
    r = admin_api.patch(
        f"{URL}{old['id']}/",
        {"lines": [{"section": "paint", "order_ref": str(a.order_number), "amount": "30"}]},
        format="json",
    )
    assert r.status_code == 200, r.data
    s = new(admin_api, jasur)
    # the ID already paid on September's sheet is not added again
    assert [x["order_ref"] for x in s["lines"] if x["section"] == "paint"] == [str(b.order_number)]
    pick = admin_api.get(f"{URL}{s['id']}/painter-jobs/").data
    assert pick["matched"] is True
    on = {x["order_ref"]: x["on_sheet"] for x in pick["rows"]}
    assert on == {str(a.order_number): old["number"], str(b.order_number): None}


def test_no_team_named_after_the_worker_offers_every_in_house_part_unmatched(
    admin_api, jasur, jobs
):
    a, _, _, _ = jobs
    js = new(admin_api, jasur)  # Jasur's sheet takes his parts
    ali = Worker.objects.create(group="Molyarka", name="Ali", position="molyar")
    s = new(admin_api, ali)
    assert not [x for x in s["lines"] if x["section"] == "paint"]  # nothing added by itself
    pick = admin_api.get(f"{URL}{s['id']}/painter-jobs/").data
    assert pick["matched"] is False
    # the outsourced team is paid from a wallet, never offered for a sheet
    assert {x["team"] for x in pick["rows"]} == {"Jasur"}
    row = next(x for x in pick["rows"] if x["order_ref"] == str(a.order_number))
    assert row["on_sheet"] is None and row["elsewhere"] == [f"№{js['number']} (Jasur)"]
    # put on Ali's sheet anyway: the boss is warned
    r = admin_api.patch(
        f"{URL}{s['id']}/",
        {"lines": [{"section": "paint", "order_ref": str(a.order_number), "amount": "30"}]},
        format="json",
    )
    assert r.status_code == 200, r.data
    assert any("boshqa varaqda ham bor" in w for w in r.data["warnings"])


def test_team_matched_by_phone_and_a_som_price_turns_into_dollars(admin_api, order_factory):
    from oauth.models import User

    w = Worker.objects.create(group="Molyarka", name="Doniyor", phone="+998 90 111-22-33")
    user = User.objects.create_user(phone="+998901112233", password="x12345678", name="D")
    team = PainterType.objects.create(name="1-jamoa", price=Money(36000, "UZS"), user=user)
    _part(order_factory(), team, 2, done_on=date(2026, 10, 9))  # 72 000 so'm = 6 $
    s = new(admin_api, w)
    paint = [x for x in s["lines"] if x["section"] == "paint"]
    assert [Decimal(x["amount"]) for x in paint] == [Decimal("6")]


def test_molyar_sheet_needs_painted_rows_and_costs_the_clients_on_approval(admin_api, jasur, jobs):
    a, b, _, _ = jobs
    empty = new(admin_api, Worker.objects.create(group="Molyarka", name="Bo'sh"))
    r = admin_api.post(f"{URL}{empty['id']}/submit/")
    assert r.status_code == 400 and "Bo'yalgan ishlar" in str(r.data)

    s = new(admin_api, jasur)
    assert admin_api.post(f"{URL}{s['id']}/submit/").status_code == 200
    r = admin_api.post(f"{URL}{s['id']}/approve/")
    assert r.status_code == 200, r.data
    costs = dict(SheetCost.objects.filter(sheet_id=s["id"]).values_list("order_ref", "amount"))
    assert costs == {
        str(a.order_number): Decimal(30 * RATE),
        str(b.order_number): Decimal(62 * RATE),
    }
    pdf = admin_api.get(f"{URL}{s['id']}/pdf/")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
