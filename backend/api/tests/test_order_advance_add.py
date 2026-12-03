"""«Avans qo'shish»: every new payment of the client on an existing order waits for the
boss (Telegram + «Avans tasdiqlash»); the order's total never changes, the paid sum only
after he confirms. «Olingan summa» typed by hand is the owner's correction only."""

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
    assert acts["add_advance"] is True and acts["edit_paid"] is False
    assert admin_api.get(_url(site_order)).data["actions"]["edit_paid"] is True
    viewer = api("order.view_order").get(_url(site_order)).data
    assert viewer["actions"]["add_advance"] is False
    assert viewer["advances_pending"] == [] and viewer["advance_pending"] is None


def test_only_owner_types_the_paid_sum(api, admin_api, site_order):
    mgr = api(*MANAGER)
    r = mgr.patch(
        _url(site_order), {"lost_money": {"amount": 900, "currency": "USD"}}, format="json"
    )
    assert r.status_code == 400 and r.data["field"] == "lost_money"
    site_order.refresh_from_db()
    assert site_order.lost_money.amount == 400
    # the same value (an old client re-sending the form) passes untouched
    r = mgr.patch(
        _url(site_order),
        {"desc": "x", "lost_money": {"amount": 400, "currency": "USD"}},
        format="json",
    )
    assert r.status_code == 200, r.data
    r = admin_api.patch(
        _url(site_order), {"lost_money": {"amount": 450, "currency": "USD"}}, format="json"
    )
    assert r.status_code == 200, r.data
    site_order.refresh_from_db()
    assert site_order.lost_money.amount == Decimal("450")
