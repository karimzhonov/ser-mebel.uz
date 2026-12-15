"""«Avans qo'shish»: every new payment of the client on an existing order waits for the
boss (Telegram + «Avans tasdiqlash»); the order's total never changes, the paid sum only
after he confirms. Raising «Olingan summa» in the edit form opens such an advance too."""

from decimal import Decimal

import pytest

from accounting import services as S
from accounting.models import OrderAdvance

pytestmark = pytest.mark.django_db

MANAGER = ("order.view_order", "order.change_order", "order.view_order_price")


def _url(order, tail=""):
    return f"/api/v1/orders/{order.pk}/{tail}"


def test_manager_adds_advance_boss_gets_it_total_stays(api, bot_events, members, site_order):
    mgr = api(*MANAGER)
    r = mgr.post(
        _url(site_order, "advance/"), {"amount": {"amount": 200, "currency": "USD"}}, format="json"
    )
    assert r.status_code == 200, r.data
    # nothing booked yet: total and paid as before, the advance waits
    assert r.data["total_price"]["amount"] == 1000.0
    assert r.data["lost_money"]["amount"] == 400.0
    assert [a["amount"] for a in r.data["advances_pending"]] == ["200.00"]
    ev = bot_events.one("finance.advance_requested")
    assert ev["extra"] is True and ev["admins"]
    adv = OrderAdvance.objects.get()
    assert adv.created_by_id == mgr.user.pk

    # a second payment the same week: both wait side by side
    mgr.post(
        _url(site_order, "advance/"), {"amount": {"amount": 100, "currency": "USD"}}, format="json"
    )
    detail = mgr.get(_url(site_order)).data
    assert len(detail["advances_pending"]) == 2

    S.set_usd_rate(12000)
    S.advance_accept(adv, members[0])
    site_order.refresh_from_db()
    assert site_order.lost_money.amount == 600  # 400 + 200
    assert site_order.price.amount == 1000  # the client's total is untouched
    adv.refresh_from_db()
    assert adv.operation.category.code == "avans"


def test_advance_add_refuses_bad_input_and_no_rights(api, site_order):
    mgr = api(*MANAGER)
    r = mgr.post(
        _url(site_order, "advance/"), {"amount": {"amount": 0, "currency": "USD"}}, format="json"
    )
    assert r.status_code == 400
    no_price = api("order.view_order", "order.change_order")
    r = no_price.post(
        _url(site_order, "advance/"), {"amount": {"amount": 10, "currency": "USD"}}, format="json"
    )
    assert r.status_code == 403
    assert not OrderAdvance.objects.exists()


def test_detail_actions(api, admin_api, site_order):
    mgr = api(*MANAGER)
    acts = mgr.get(_url(site_order)).data["actions"]
    assert acts["add_advance"] is True
    assert admin_api.get(_url(site_order)).data["actions"]["add_advance"] is True
    viewer = api("order.view_order").get(_url(site_order)).data
    assert viewer["actions"]["add_advance"] is False
    assert viewer["advances_pending"] == [] and viewer["advance_pending"] is None


def test_raising_the_paid_sum_in_the_form_goes_to_the_boss(
    api, admin_api, bot_events, members, site_order
):
    """The bosh menejer (or anyone, the owner too) raises «Olingan summa» 400 → 900 in
    the edit form: nothing is written, the 500 difference waits for the boss."""
    mgr = api(*MANAGER)
    r = mgr.patch(
        _url(site_order),
        {"desc": "x", "lost_money": {"amount": 900, "currency": "USD"}},
        format="json",
    )
    assert r.status_code == 200, r.data
    assert r.data["advance_sent"] is True
    assert r.data["lost_money"]["amount"] == 400.0
    assert [a["amount"] for a in r.data["advances_pending"]] == ["500.00"]
    site_order.refresh_from_db()
    assert site_order.lost_money.amount == 400 and site_order.desc == "x"
    assert bot_events.one("finance.advance_requested")["extra"] is True

    adv = OrderAdvance.objects.get()
    assert adv.amount == 500 and adv.currency == "USD" and adv.created_by_id == mgr.user.pk
    with pytest.raises(Exception):  # staff can't confirm, only the boss
        S.advance_accept(adv, members[1])
    S.set_usd_rate(12000)
    S.advance_accept(adv, members[0])
    site_order.refresh_from_db()
    assert site_order.lost_money.amount == 900

    # the owner's raise goes the same way
    r = admin_api.patch(
        _url(site_order), {"lost_money": {"amount": 950, "currency": "USD"}}, format="json"
    )
    assert r.status_code == 200 and r.data["advance_sent"] is True
    site_order.refresh_from_db()
    assert site_order.lost_money.amount == 900


def test_paid_sum_unchanged_lowered_or_other_currency(api, site_order):
    mgr = api(*MANAGER)
    # the same value (the form re-sends it on every save) passes untouched
    r = mgr.patch(
        _url(site_order),
        {"desc": "y", "lost_money": {"amount": 400, "currency": "USD"}},
        format="json",
    )
    assert r.status_code == 200, r.data
    assert r.data["advance_sent"] is False
    for body in ({"amount": 300, "currency": "USD"}, {"amount": 5_000_000, "currency": "UZS"}):
        r = mgr.patch(_url(site_order), {"lost_money": body}, format="json")
        assert r.status_code == 400 and r.data["field"] == "lost_money"
    site_order.refresh_from_db()
    assert site_order.lost_money.amount == Decimal("400")
    assert not OrderAdvance.objects.exists()


def test_only_the_owner_fixes_the_paid_sum_currency(api, admin_api, site_order):
    # the money came in so'm but the order kept it in dollars: the owner corrects it,
    # written as he typed it — no advance, nothing booked again
    r = api(*MANAGER).patch(
        _url(site_order), {"lost_money": {"amount": 400, "currency": "UZS"}}, format="json"
    )
    assert r.status_code == 400 and r.data["field"] == "lost_money"
    assert "rahbar" in str(r.data)
    r = admin_api.patch(
        _url(site_order),
        {"lost_money": {"amount": 5_000_000, "currency": "UZS"}},
        format="json",
    )
    assert r.status_code == 200, r.data
    assert r.data["advance_sent"] is False
    site_order.refresh_from_db()
    assert site_order.lost_money.amount == Decimal("5000000")
    assert str(site_order.lost_money.currency) == "UZS"
    assert not OrderAdvance.objects.exists()


# ------------------------------------------------ the client's total: up only, down by the owner
def test_manager_raises_the_total_but_cannot_lower_it(api, admin_api, site_order):
    mgr = api(*MANAGER)
    assert mgr.get(_url(site_order)).data["actions"]["lower_price"] is False
    assert admin_api.get(_url(site_order)).data["actions"]["lower_price"] is True

    r = mgr.patch(_url(site_order), {"price": {"amount": 1200, "currency": "USD"}}, format="json")
    assert r.status_code == 200, r.data
    site_order.refresh_from_db()
    assert site_order.price.amount == 1200

    # lower price, a bigger discount, another currency: all refused for the manager
    for body, field in (
        ({"price": {"amount": 1100, "currency": "USD"}}, "price"),
        ({"discount": 10}, "discount"),
        ({"price": {"amount": 15_000_000, "currency": "UZS"}}, "price"),
    ):
        r = mgr.patch(_url(site_order), body, format="json")
        assert r.status_code == 400 and r.data["field"] == field, (body, r.data)
    # a bigger price with a discount that still leaves the total higher is fine
    r = mgr.patch(
        _url(site_order),
        {"price": {"amount": 2000, "currency": "USD"}, "discount": 10},
        format="json",
    )
    assert r.status_code == 200, r.data
    site_order.refresh_from_db()
    assert site_order.price.amount == 2000 and site_order.discount == 10

    # the owner lowers it
    r = admin_api.patch(
        _url(site_order), {"price": {"amount": 900, "currency": "USD"}}, format="json"
    )
    assert r.status_code == 200, r.data
    site_order.refresh_from_db()
    assert site_order.price.amount == 900


def test_manager_fills_an_empty_total(api, site_order):
    from djmoney.money import Money

    site_order.price = Money(0, "USD")
    site_order.save()
    r = api(*MANAGER).patch(
        _url(site_order), {"price": {"amount": 500, "currency": "UZS"}}, format="json"
    )
    assert r.status_code == 200, r.data
