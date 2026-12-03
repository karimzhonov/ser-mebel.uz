"""«Bekor qilish» (order cancellation, owner only): the client's prepayment goes back from a
wallet, the money maths (collected / spent / summary / profit pool), the production and
payroll guards, the API and the bot contract values.

Money scenario used by most tests (so'm): the client paid 10 000 000 of a 20 000 000 order,
2 000 000 was spent from the boss's wallet and 1 000 000 is an unpaid debt share
-> spent 3 000 000, suggested refund 7 000 000, the boss's wallet holds 8 000 000."""

from datetime import date, datetime, timedelta

import pytest
from constance import config
from django.utils import timezone
from djmoney.money import Money

from accounting import overhead as OH
from accounting import services as S
from accounting.constants import CAT_CLIENT_REFUND
from accounting.models import FinanceJobRun, Operation, OrderAdvance, OrderOverhead, Worker
from core.exceptions import ServiceConflict, ServiceError, ServiceForbidden
from core.geo import UNSET
from oauth.models import User
from order.assembly import services as AS
from order.assembly.models import Assembly
from order.constants import OrderStatus
from order.detailing.models import Detailing
from order.detailing.services import mark_detailing_done, set_detailing_due
from order.models import Order, OrderCancellation
from order.rover import services as RS
from order.rover.models import Rover
from order.services import (
    CANCELLED_MSG,
    advance_order_status,
    cancel_order,
    cancel_preview,
    restore_order,
    send_order_to_assembly,
    send_order_to_detailing,
    set_order_location,
    underpaid_orders,
)
from payroll.models import SalarySheet, SheetCost

pytestmark = pytest.mark.django_db

BASE = "/api/v1/orders/"
SHEETS = "/api/v1/finance/salary-sheets/"
FILL = ("payroll.view_salarysheet", "payroll.add_salarysheet", "payroll.change_salarysheet")
APPROVE = ("payroll.view_salarysheet", "payroll.approve_salarysheet")
M10, M8, M7, M3, M2, M1 = 10_000_000, 8_000_000, 7_000_000, 3_000_000, 2_000_000, 1_000_000
REASON = "Mijoz buyurtmadan voz kechdi"


@pytest.fixture(autouse=True)
def _rate(db):
    config.FIN_USD_RATE = 12000.0


@pytest.fixture
def owner(make_staff):
    return make_staff(superuser=True, name="Rahbar Aka")


@pytest.fixture
def boss(members):
    return members[0]


@pytest.fixture
def mk_order(db_client, default_factory):
    """An order with a so'm price and a paid sum (lost_money); end_date is set, so the
    status stays what is passed."""

    def _mk(status=OrderStatus.DETAILING, price=20_000_000, paid=M10, currency="UZS", **kw):
        kw.setdefault("end_date", date.today() + timedelta(days=20))
        return Order.objects.create(
            client=db_client,
            reception_date=date.today(),
            address="Chilonzor",
            factory=default_factory,
            price=Money(price, currency),
            lost_money=None if paid is None else Money(paid, currency),
            status=status,
            **kw,
        )

    return _mk


def op(member, kind, amount, cat, ref=""):
    return S.create_operation(
        member=member,
        kind=kind,
        amount=amount,
        category_code=cat,
        order_ref=ref,
        actor_admin=True,
    )


@pytest.fixture
def paid_order(mk_order, boss):
    order = mk_order()
    ref = str(order.order_number)
    op(boss, "income", M10, "avans", ref)
    op(boss, "expense", M2, "material", ref)
    S.create_debt(
        creditor="Bahor",
        item="LDSP",
        category_code="material",
        order_ref=ref,
        amount=M1,
        actor_admin=True,
    )
    return order


def fresh(order):
    return Order.objects.get(pk=order.pk)


def refund_ops():
    return Operation.objects.filter(category__code=CAT_CLIENT_REFUND)


def cancel(order, by, **kw):
    kw.setdefault("reason", REASON)
    return cancel_order(order, by=by, **kw)


# ---------------------------------------------------------------- 1. the money
def test_cancel_books_the_refund_and_lowers_what_the_client_paid(paid_order, boss, owner):
    ref = str(paid_order.order_number)
    sug = S.client_refund_suggestion(paid_order)
    assert sug["currency"] == "UZS"
    assert sug["paid_uzs"] == M10 and sug["collected"] == M10
    assert sug["spent"] == M3 and sug["debt_unpaid"] == M1
    assert sug["suggested"] == M7

    c = cancel(paid_order, owner, refund_amount=M7, member=boss)

    order = fresh(paid_order)
    assert order.status == OrderStatus.CANCELLED
    assert order.lost_money.amount == M3
    assert c.from_status == OrderStatus.DETAILING
    assert (c.paid_uzs, c.spent_uzs, c.suggested_refund) == (M10, M3, M7)
    assert c.refund_amount == M7 and c.refund_currency == "UZS" and c.refund_orig is None
    assert c.cancelled_by_id == owner.pk and c.restored_at is None

    refund = c.refund_operation
    assert refund_ops().get() == refund
    assert refund.kind == "expense" and refund.amount == M7
    assert refund.member_id == boss.pk and refund.order_ref == ref and refund.source == "site"
    assert refund.site_user_id == owner.pk
    assert S.balance(boss) == M1  # 8 000 000 - 7 000 000

    st = S.order_stats(ref)
    assert st["collected"] == M3 and st["refunded"] == M7
    assert st["spent"] == M3  # the refund is not a cost of the order
    assert CAT_CLIENT_REFUND not in st["cats"]
    bulk = S.order_stats_bulk([ref])[ref]
    assert bulk["collected"] == M3 and bulk["refunded"] == M7 and bulk["spent"] == M3
    assert CAT_CLIENT_REFUND not in bulk["cats"]


def test_refund_limits_and_nothing_is_written_on_a_refusal(paid_order, boss, owner):
    for amount, text in ((11_000_000, "oshmasin"), (-1, "noto'g'ri")):
        with pytest.raises(ServiceError) as e:
            cancel(paid_order, owner, refund_amount=amount, member=boss)
        assert text in str(e.value)
    with pytest.raises(ServiceError) as e:  # money back needs a wallet
        cancel(paid_order, owner, refund_amount=100_000, member=None)
    assert "hamyon" in str(e.value).lower()
    with pytest.raises(ServiceError):  # a short reason
        cancel(paid_order, owner, reason="ab")
    assert fresh(paid_order).status == OrderStatus.DETAILING
    assert not OrderCancellation.objects.exists() and not refund_ops().exists()

    # more than the suggested 7 000 000 is the owner's call (up to what was paid)
    c = cancel(paid_order, owner, refund_amount=M8, member=boss)
    assert c.suggested_refund == M7 and c.refund_amount == M8
    assert S.balance(boss) == 0


def test_cancel_with_nothing_to_return_needs_no_wallet(paid_order, owner):
    c = cancel(paid_order, owner, refund_amount=0)
    order = fresh(paid_order)
    assert order.status == OrderStatus.CANCELLED
    assert order.lost_money.amount == M10  # nothing went back
    assert c.refund_operation is None and c.refund_amount == 0
    assert not refund_ops().exists()


def test_suggestion_is_never_negative(mk_order, boss, owner):
    order = mk_order(paid=M1)
    ref = str(order.order_number)
    op(boss, "income", M1, "avans", ref)
    op(boss, "expense", M2, "material", ref)  # the order already cost more than was paid
    sug = S.client_refund_suggestion(order)
    assert sug["spent"] == M2 and sug["suggested"] == 0


def test_dollar_order_refund_keeps_the_dollar_amount_and_rate(site_order, boss, owner):
    op(boss, "income", 6_000_000, "boshqa_kirim")  # funds for the wallet
    op(boss, "expense", 300_000, "material", "406")
    sug = S.client_refund_suggestion(site_order)
    assert sug["currency"] == "USD" and sug["paid"] == 400
    assert sug["paid_uzs"] == 4_800_000 and sug["suggested"] == 4_500_000

    c = cancel(site_order, owner, refund_amount=100, currency="USD", member=boss)

    refund = c.refund_operation
    assert (refund.currency, refund.orig_amount, refund.rate) == ("USD", 100, 12000)
    assert refund.amount == 1_200_000
    assert c.refund_amount == 1_200_000 and c.refund_currency == "USD" and c.refund_orig == 100
    lost = fresh(site_order).lost_money
    assert lost.amount == 300 and str(lost.currency) == "USD"


def test_waiting_order_goes_there_and_back(mk_order, owner):
    order = mk_order(status=OrderStatus.WAITING, end_date=None, paid=None)
    assert fresh(order).status == OrderStatus.WAITING
    cancel(order, owner)
    assert fresh(order).status == OrderStatus.CANCELLED
    restore_order(order, by=owner)
    assert fresh(order).status == OrderStatus.WAITING


# ---------------------------------------------------------------- 2. who / when
def test_only_the_owner_cancels_and_restores(paid_order, api, admin_api):
    staff = api("order.view_order", "order.change_order", "order.change_status_order")
    with pytest.raises(ServiceForbidden):
        cancel(paid_order, staff.user)
    with pytest.raises(ServiceForbidden):
        restore_order(paid_order, by=staff.user)
    url = f"{BASE}{paid_order.pk}/"
    assert staff.post(f"{url}cancel/", {"reason": REASON}, format="json").status_code == 403
    assert staff.get(f"{url}cancel-preview/").status_code == 403
    assert staff.post(f"{url}restore/").status_code == 403
    assert staff.get(url).data["actions"]["cancel"] is False
    assert fresh(paid_order).status == OrderStatus.DETAILING
    acts = admin_api.get(url).data["actions"]
    assert acts["cancel"] is True and acts["restore"] is False


def test_double_cancel_is_a_conflict_and_books_one_refund(paid_order, boss, owner, admin_api):
    cancel(paid_order, owner, refund_amount=M1, member=boss)
    with pytest.raises(ServiceConflict) as e:
        cancel(paid_order, owner, refund_amount=M1, member=boss)
    assert "Allaqachon" in str(e.value)
    assert refund_ops().count() == 1
    r = admin_api.post(f"{BASE}{paid_order.pk}/cancel/", {"reason": REASON}, format="json")
    assert r.status_code == 400 and "Allaqachon" in str(r.data)


def test_a_finished_order_and_a_pending_advance_block_the_cancel(mk_order, owner):
    done = mk_order(status=OrderStatus.DONE)
    with pytest.raises(ServiceError) as e:
        cancel(done, owner)
    assert "Tayyor" in str(e.value)
    info = cancel_preview(done)
    assert info["cancellable"] is False and info["reason_blocked"]
    assert fresh(done).status == OrderStatus.DONE

    live = mk_order()
    adv = OrderAdvance.objects.create(order=live, amount=M1, status="pending")
    info = cancel_preview(live)
    assert info["cancellable"] is False and info["pending_advance"]["amount"] == M1
    with pytest.raises(ServiceError) as e:
        cancel(live, owner)
    assert "avans" in str(e.value)
    adv.status = "rejected"
    adv.save()
    assert cancel(live, owner).order_id == live.pk  # the boss answered: now it may go


def test_a_wallet_with_too_little_refuses_and_rolls_everything_back(mk_order, boss, owner):
    order = mk_order()  # paid 10 000 000 on the order, but the wallet holds only 1 000 000
    op(boss, "income", M1, "boshqa_kirim")
    with pytest.raises(ServiceError) as e:
        cancel(order, owner, refund_amount=M7, member=boss)
    assert "Hamyonda faqat" in str(e.value)
    assert fresh(order).status == OrderStatus.DETAILING
    assert fresh(order).lost_money.amount == M10
    assert not OrderCancellation.objects.exists() and not refund_ops().exists()
    assert S.balance(boss) == M1


def test_cancel_and_restore_send_no_sms_and_no_bot_event(
    paid_order, boss, owner, bot_events, monkeypatch
):
    sms = []
    monkeypatch.setattr("core.sms.send_bulk_sms", lambda batch: sms.extend(batch))
    monkeypatch.setattr("oauth.services.send_bulk_sms", lambda batch: sms.extend(batch))

    def boom(*a, **k):
        raise AssertionError("a message was sent")

    monkeypatch.setattr(User, "send_messages", classmethod(boom))
    monkeypatch.setattr(User, "send_message", boom)
    bot_events.clear()
    cancel(paid_order, owner, refund_amount=M7, member=boss)
    restore_order(paid_order, by=owner)
    assert list(bot_events) == [] and sms == []


# ---------------------------------------------------------------- 3. restore
def test_restore_brings_the_status_back_and_the_refund_stays(mk_order, boss, owner):
    order = mk_order(status=OrderStatus.WORKING, price=12_000_000)
    ref = str(order.order_number)
    op(boss, "income", M10, "avans", ref)
    assert order.pk not in set(underpaid_orders().values_list("pk", flat=True))  # 83 % paid

    c = cancel(order, owner, refund_amount=M7, member=boss)
    assert order.pk not in set(underpaid_orders().values_list("pk", flat=True))

    closed = restore_order(order, by=owner)
    back = fresh(order)
    assert back.status == OrderStatus.WORKING and order.status == OrderStatus.WORKING
    assert closed.restored_at is not None and closed.restored_by_id == owner.pk
    assert Operation.objects.filter(pk=c.refund_operation_id, is_deleted=False).exists()
    assert back.lost_money.amount == M3  # the returned money is not paid again
    assert order.pk in set(underpaid_orders().values_list("pk", flat=True))  # 25 % now
    with pytest.raises(ServiceError):
        restore_order(order, by=owner)  # no longer cancelled

    again = cancel(order, owner, reason="Yana bekor qilindi")
    assert again.paid_uzs == M3
    assert OrderCancellation.objects.filter(order=order).count() == 2
    assert OrderCancellation.objects.filter(order=order, restored_at__isnull=True).count() == 1


# ---------------------------------------------------------------- 4. production guards
@pytest.fixture
def cancelled_job(mk_order, owner, bot_events):
    """An order in detailing with its detailing, assembly and rover rows, then cancelled."""
    order = mk_order(status=OrderStatus.DETAILING)
    detailing = Detailing.objects.create(
        order=order, square=2, due_at=timezone.now() + timedelta(days=2)
    )
    assembly = Assembly.objects.get(order=order)  # created by the detailing
    rover = Rover.objects.create(order=order, square=4, price=Money("40000", "UZS"))
    cancel(order, owner)
    return order, detailing, assembly, rover


def test_production_services_refuse_a_cancelled_order(cancelled_job, make_staff):
    order, detailing, assembly, rover = cancelled_job
    asm = make_staff("oauth.user_assembly", "assembly.view_assembly", name="Yig'uvchi")
    head = make_staff("oauth.user_production_head", "rover.view_rover", name="Boshliq")
    worker = make_staff("oauth.user_rover", "rover.view_rover", "rover.change_rover", name="Usta")
    due = timezone.now() + timedelta(days=3)

    def o():
        return Order.objects.get(pk=order.pk)

    def d():
        return Detailing.objects.select_related("order").get(pk=detailing.pk)

    def a():
        return Assembly.objects.select_related("order").get(pk=assembly.pk)

    def r():
        return Rover.objects.select_related("order").get(pk=rover.pk)

    calls = {
        "mark_detailing_done": lambda: mark_detailing_done(d(), services=[]),
        "set_detailing_due": lambda: set_detailing_due(d(), due_at=due),
        "assign_assembler": lambda: AS.assign_assembler(a(), asm, by=head),
        "mark_assembly_done": lambda: AS.mark_assembly_done(a(), by=None),
        "set_assembly_due": lambda: AS.set_assembly_due(a(), by=head, days=2),
        "submit_rover": lambda: RS.submit_rover(
            r(), by=worker, price=Money(100000, "UZS"), note="Fasad frezerlandi"
        ),
        "set_rover_due": lambda: RS.set_rover_due(r(), by=head, days=3),
        "advance_order_status": lambda: advance_order_status(o()),
        "send_order_to_detailing": lambda: send_order_to_detailing(o(), due_at=due),
        "send_order_to_assembly": lambda: send_order_to_assembly(o()),
        "set_order_location": lambda: set_order_location(o(), point=UNSET, address="Yangi"),
    }
    for name, call in calls.items():
        with pytest.raises(ServiceError) as e:
            call()
        assert CANCELLED_MSG in str(e.value), name
    assert o().status == OrderStatus.CANCELLED
    assert not d().done and a().user_id is None and not r().submitted_at
    assert o().address == "Chilonzor"


def test_api_edit_and_status_buttons_are_off_for_a_cancelled_order(cancelled_job, admin_api):
    order = cancelled_job[0]
    url = f"{BASE}{order.pk}/"
    r = admin_api.patch(url, {"address": "Boshqa manzil"}, format="json")
    assert r.status_code == 400 and CANCELLED_MSG in str(r.data)
    for action in ("next-status/", "go-to-assembly/"):
        assert admin_api.post(f"{url}{action}").status_code == 400, action
    data = admin_api.get(url).data
    assert data["status"] == "cancelled"
    acts = data["actions"]
    for key in ("edit", "detailing", "detailing_due", "next_status", "go_to_assembly", "cancel"):
        assert acts[key] is False, key
    assert acts["restore"] is True and acts["next_status_label"] is None
    assert fresh(order).status == OrderStatus.CANCELLED


def test_the_beat_skips_a_cancelled_orders_rover(mk_order, owner, make_staff, bot_events):
    make_staff("oauth.user_rover", "rover.view_rover", "rover.change_rover", telegram_id=1001)
    make_staff("oauth.user_production_head", "rover.view_rover", telegram_id=2001)
    at = datetime(2026, 11, 11, 23, 0)
    live, dead = mk_order(), mk_order()
    rovers = {}
    for key, order in (("live", live), ("dead", dead)):
        rv = Rover.objects.create(order=order, square=4, price=Money("40000", "UZS"))
        rovers[key] = rv.pk
    cancel(dead, owner)

    # waiting in the service queue: only the live one is released
    assert RS.release_due_rovers(at) == 1
    assert Rover.objects.get(pk=rovers["live"]).released_at is not None
    assert Rover.objects.get(pk=rovers["dead"]).released_at is None

    # nobody set a deadline for a day: only the live one gets the automatic one
    Rover.objects.filter(pk__in=rovers.values()).update(released_at=datetime(2026, 11, 10, 9, 0))
    assert RS.auto_set_rover_dues(at) == 1
    assert Rover.objects.get(pk=rovers["live"]).due_date is not None
    assert Rover.objects.get(pk=rovers["dead"]).due_date is None

    # overdue reminders: only the live one is reminded
    Rover.objects.filter(pk__in=rovers.values()).update(due_date=date(2026, 11, 5))
    bot_events.clear()
    out = RS.due_rover_reminders(at)
    assert out["overdue"] == 1
    keys = list(FinanceJobRun.objects.values_list("key", flat=True))
    assert any(k.startswith(f"rover:{rovers['live']}:") for k in keys)
    assert not any(k.startswith(f"rover:{rovers['dead']}:") for k in keys)


def test_production_lists_hide_a_cancelled_order_unless_asked(cancelled_job, mk_order, admin_api):
    order, detailing, assembly, rover = cancelled_job
    Rover.objects.filter(pk=rover.pk).update(released_at=timezone.now())
    Assembly.objects.filter(pk=assembly.pk).update(user=None)
    Order.objects.filter(pk=order.pk).update(status=OrderStatus.CANCELLED)
    live = mk_order(status=OrderStatus.DETAILING)
    live_detailing = Detailing.objects.create(order=live, square=1)

    def ids(url):
        return {x["id"] for x in admin_api.get(url).data["results"]}

    assert ids("/api/v1/detailings/") == {live_detailing.pk}
    assert ids("/api/v1/detailings/?cancelled=1") == {detailing.pk, live_detailing.pk}
    assert ids("/api/v1/rovers/") == set()
    assert ids("/api/v1/rovers/?cancelled=1") == {rover.pk}
    assert assembly.pk not in ids("/api/v1/assemblies/")
    # the readiness helpers stay pure: only the list's ?cancelled=1 decides
    assert assembly.pk in ids("/api/v1/assemblies/?cancelled=1")


# ---------------------------------------------------------------- 5. operations of the category
def test_the_refund_row_is_locked(paid_order, members, boss, owner):
    ref = str(paid_order.order_number)
    c = cancel(paid_order, owner, refund_amount=M1, member=boss)
    refund = c.refund_operation

    with pytest.raises(ServiceError):  # nobody books it by hand
        S.create_operation(
            member=boss,
            kind="expense",
            amount=1000,
            category_code=CAT_CLIENT_REFUND,
            order_ref=ref,
            actor_admin=True,
        )
    for change in (
        {"amount": 5},
        {"kind": "income"},
        {"category_code": "material"},
        {"member": members[1]},
        {"order_ref": ""},
    ):
        with pytest.raises(ServiceError):
            S.update_operation(refund, change, actor_admin=True)
    other = op(boss, "expense", 1000, "material", ref)
    with pytest.raises(ServiceError):  # nothing moves into the category
        S.update_operation(other, {"category_code": CAT_CLIENT_REFUND}, actor_admin=True)
    with pytest.raises(ServiceError):
        S.delete_operation(refund, by_user=owner)
    with pytest.raises(ServiceError):
        S.restore_operation(refund, by_user=owner)

    # the form resends the unchanged amount with a new comment: allowed
    S.update_operation(
        refund, {"amount": refund.amount, "comment": "Mijoz bilan kelishildi"}, actor_admin=True
    )
    refund.refresh_from_db()
    assert refund.comment == "Mijoz bilan kelishildi" and refund.amount == M1
    assert not refund.is_deleted and refund.category.code == CAT_CLIENT_REFUND


def test_summary_company_wide_lowers_income_wallet_scoped_is_an_expense(paid_order, boss, owner):
    cancel(paid_order, owner, refund_amount=M7, member=boss)

    company = S.summary(None, None)
    assert company["income"] == M3 and company["expense"] == M2
    assert company["client_refund"] == M7
    income = {g["code"]: g for g in company["income_by_category"]}
    assert income["avans"]["sum"] == M10 and income[CAT_CLIENT_REFUND]["sum"] == -M7
    assert CAT_CLIENT_REFUND not in {g["code"] for g in company["expense_by_category"]}

    wallet = S.summary(None, None, boss)
    assert wallet["income"] == M10 and wallet["expense"] == M2 + M7
    assert wallet["client_refund"] == 0
    assert CAT_CLIENT_REFUND not in {g["code"] for g in wallet["income_by_category"]}
    spent = {g["code"]: g for g in wallet["expense_by_category"]}
    assert spent[CAT_CLIENT_REFUND]["sum"] == M7


# ---------------------------------------------------------------- 6. overhead / profit
@pytest.fixture
def overhead_clock(monkeypatch):
    config.FIN_OVERHEAD_SINCE = "2026-09-01"
    config.FIN_BOSS_SALARY = 0
    monkeypatch.setattr(OH, "today", lambda: date(2026, 12, 10))


def test_overhead_ignores_the_refund_and_a_cancelled_order(
    paid_order, boss, owner, overhead_clock
):
    ref = str(paid_order.order_number)
    ym = date.today().strftime("%Y-%m")
    before = OH.month_overhead(ym)["total"]
    cancel(paid_order, owner, refund_amount=M7, member=boss)
    assert OH.month_overhead(ym)["total"] == before

    info = S.order_info(ref)
    info.ready_date = date(2026, 10, 1)  # even a «ready» date gives a cancelled order no share
    assert OH.assign(ref, info) is None
    assert OH.assign_pending() == 0
    assert not OrderOverhead.objects.exists()


def test_profit_pool_lists_the_cancelled_order(paid_order, boss, owner, overhead_clock):
    ref = str(paid_order.order_number)
    cancel(paid_order, owner, refund_amount=M7, member=boss)
    pool = OH.profit_pool()
    assert [r["ref"] for r in pool["cancelled"]] == [ref]
    row = pool["cancelled"][0]
    # kept: 10 000 000 paid - 7 000 000 given back; the order cost 2 000 000 + 1 000 000 debt
    assert row["retained"] == M3 and row["spent"] == M3 and row["gross"] == 0
    assert pool["gross"] == 0

    # a cheaper order: the company keeps more than it spent -> positive
    cheap = Order.objects.get(pk=paid_order.pk)
    OrderCancellation.objects.filter(order=cheap).update(refund_amount=M7 - M2)
    row = OH.profit_pool()["cancelled"][0]
    assert row["retained"] == M3 + M2 and row["gross"] == M2
    assert OH.profit_pool()["gross"] == M2


# ---------------------------------------------------------------- 7. buckets, finance API
def test_bucket_is_tugadi_and_open_lists_skip_it(paid_order, boss, owner):
    ref = str(paid_order.order_number)
    assert S.order_info(ref).bucket == "jarayonda" or S.order_info(ref).bucket == "yangi"
    cancel(paid_order, owner)
    info = S.order_info(ref)
    assert info.bucket == "tugadi"
    assert info.status_label == OrderStatus.CANCELLED.label
    live = {i.ref for i in S.open_orders(["jarayonda", "yangi", "kutish", "yakun"])}
    assert ref not in live
    # «tugadi» holds it even without a money row (a cancelled order is finished work)
    assert ref in {i.ref for i in S.open_orders(["tugadi"])}
    assert ref not in {i.ref for i in S.archive_orders()}


def test_finance_row_of_a_cancelled_order(paid_order, mk_order, boss, owner, admin_api):
    ref = str(paid_order.order_number)
    live = mk_order()
    cancel(paid_order, owner, refund_amount=M7, member=boss)

    row = admin_api.get(f"/api/v1/finance/orders/{ref}/").data
    assert row["cancelled"] is True and row["profit"] is None
    assert row["refunded"] == M7 and row["collected"] == M3 and row["spent"] == M3
    control = admin_api.get(f"/api/v1/finance/orders/{live.order_number}/").data
    assert control["cancelled"] is False and control["refunded"] == 0
    assert control["profit"] is not None

    listed = admin_api.get("/api/v1/finance/orders/", {"bucket": "tugadi"}).data["results"]
    assert [r["ref"] for r in listed if r["ref"] == ref] == [ref]
    default = admin_api.get("/api/v1/finance/orders/").data["results"]
    assert ref not in {r["ref"] for r in default}


# ---------------------------------------------------------------- 8. the site API
def test_cancel_preview_api(paid_order, boss, admin_api):
    url = f"{BASE}{paid_order.pk}/cancel-preview/"
    d = admin_api.get(url).data
    assert d["cancellable"] is True and d["reason_blocked"] == ""
    assert d["currency"] == "UZS" and d["paid"] == M10 and d["paid_uzs"] == M10
    assert d["spent"] == M3 and d["debt_unpaid"] == M1 and d["suggested"] == M7
    assert d["pending_advance"] is None and d["sheets"] == []
    wallet = next(w for w in d["wallets"] if w["id"] == boss.pk)
    assert wallet["name"] == "Rahbar" and wallet["balance"] == M8
    cats = {c["code"]: c["amount"] for c in d["by_category"]}
    assert cats["material"] == M3


def test_cancel_and_restore_api_and_what_each_viewer_sees(paid_order, boss, admin_api, api):
    url = f"{BASE}{paid_order.pk}/"
    body = {"reason": REASON, "refund_amount": str(M7), "currency": "UZS", "member": boss.pk}
    r = admin_api.post(f"{url}cancel/", body, format="json")
    assert r.status_code == 200, r.data
    assert r.data["status"] == "cancelled" and r.data["status_label"] == "Bekor qilingan"
    c = r.data["cancellation"]
    assert c["from_status"] == "detailing" and c["from_status_label"] == "Detalirovka"
    assert c["reason"] == REASON and c["cancelled_by"]["id"] == admin_api.user.pk
    assert c["refund_amount"] == M7 and c["refund_currency"] == "UZS"
    assert c["refund_operation_number"] == refund_ops().get().number
    assert r.data["deadline"]["text"] == "Bekor qilingan"

    viewer = api("order.view_order").get(url).data["cancellation"]
    assert viewer["reason"] == REASON
    assert not any(k.startswith("refund") for k in viewer)  # money only with the price permission
    pricey = api("order.view_order", "order.view_order_price").get(url).data["cancellation"]
    assert pricey["refund_amount"] == M7

    r = admin_api.post(f"{url}restore/")
    assert r.status_code == 200, r.data
    assert r.data["status"] == "detailing" and r.data["cancellation"] is None
    assert r.data["actions"]["cancel"] is True and r.data["actions"]["restore"] is False


def test_cancel_api_refusals(paid_order, boss, admin_api, make_staff):
    url = f"{BASE}{paid_order.pk}/cancel/"
    assert admin_api.post(url, {}, format="json").status_code == 400  # no reason
    r = admin_api.post(url, {"reason": REASON, "refund_amount": "100", "member": 999999}, format="json")
    assert r.status_code == 400
    r = admin_api.post(url, {"reason": REASON, "refund_amount": "-5"}, format="json")
    assert r.status_code == 400
    poor = {"reason": REASON, "refund_amount": str(M10), "member": boss.pk}
    r = admin_api.post(url, poor, format="json")  # the wallet holds 8 000 000
    assert r.status_code == 400 and "Hamyonda faqat" in str(r.data)
    assert fresh(paid_order).status == OrderStatus.DETAILING and not refund_ops().exists()


def test_lists_stats_boards_and_meta_know_the_cancelled_status(mk_order, owner, admin_api):
    late = date.today() - timedelta(days=5)
    dead = mk_order(status=OrderStatus.CREATED, end_date=late)
    live = mk_order(status=OrderStatus.CREATED, end_date=late)
    cancel(dead, owner)

    stats = admin_api.get(f"{BASE}stats/").data
    assert {"key": "cancelled", "count": 1} in stats["by_status"]
    ids = {o["id"] for o in admin_api.get(f"{BASE}?warning=danger").data["results"]}
    assert live.pk in ids and dead.pk not in ids  # overdue, but cancelled is not «late»
    only = admin_api.get(f"{BASE}?status=cancelled").data["results"]
    assert [o["id"] for o in only] == [dead.pk]
    assert only[0]["deadline"] == {"days": None, "level": "idle", "text": "Bekor qilingan"}

    boards = admin_api.get("/api/v1/dashboard/boards/").data["boards"]
    orders_board = next(b for b in boards if b["id"] == "orders")
    numbers = {c["number"] for col in orders_board["columns"] for c in col["cards"]}
    assert live.order_number in numbers and dead.order_number not in numbers

    meta = admin_api.get("/api/v1/meta/").data["order_statuses"]
    label = {s["value"]: s["label"] for s in meta}["cancelled"]
    assert label == "Bekor qilingan"


# ---------------------------------------------------------------- 9. payroll
@pytest.fixture
def team(db):
    return (
        Worker.objects.create(group="Sborka", name="Dilmurod", position="Usta"),
        Worker.objects.create(group="Sborka", name="Jamshid", position="Usta"),
        Worker.objects.create(group="Ofis", name="Umid", position="Menejer"),
        Worker.objects.create(group="Ofis", name="Maftuna", position="Sotuv"),
    )


def new_sheet(client, worker, kind, month="2026-10"):
    r = client.post(
        SHEETS, {"worker": worker.pk, "kind": kind, "month": month}, format="json"
    )
    assert r.status_code == 201, r.data
    return r.data


def put(client, sheet, **body):
    return client.patch(f"{SHEETS}{sheet['id']}/", body, format="json")


def job(ref, amount="100000"):
    return {"section": "job", "order_ref": ref, "amount": amount}


def test_payroll_lines_on_a_cancelled_order_are_refused_except_a_deduction(
    admin_api, team, mk_order, owner
):
    sborka_w, _, menejer_w, ofis_w = team
    order = mk_order(status=OrderStatus.WORKING)
    ref = str(order.order_number)
    cancel(order, owner)

    r = put(admin_api, new_sheet(admin_api, sborka_w, "sborka"), lines=[job(ref)])
    assert r.status_code == 400 and "Bekor qilingan" in str(r.data) and ref in str(r.data)

    taken = {"section": "taken", "order_ref": ref, "amount": "1000"}
    sheet = new_sheet(admin_api, menejer_w, "menejer")
    r = put(admin_api, sheet, fixed="5000000", lines=[taken])
    assert r.status_code == 400 and "Bekor qilingan" in str(r.data)

    deduction = {"section": "deduction", "title": "Beydjik", "order_ref": ref, "amount": "50000"}
    sheet = new_sheet(admin_api, ofis_w, "ofis")
    r = put(admin_api, sheet, fixed="3000000", lines=[deduction])
    assert r.status_code == 200, r.data


def test_sheets_already_holding_the_order_warn_and_cannot_be_sent_or_approved(
    api, team, mk_order, owner
):
    first, second = team[0], team[1]
    acc = api(*FILL)
    boss_api = api(*APPROVE, name="Rahbar")
    order = mk_order(status=OrderStatus.WORKING)
    ref = str(order.order_number)
    draft = new_sheet(acc, first, "sborka")
    assert put(acc, draft, lines=[job(ref)]).status_code == 200
    sent = new_sheet(acc, second, "sborka")
    assert put(acc, sent, lines=[job(ref)]).status_code == 200
    assert acc.post(f"{SHEETS}{sent['id']}/submit/").status_code == 200

    listed = {s["number"]: s for s in cancel_preview(order)["sheets"]}
    assert set(listed) == {draft["number"], sent["number"]}
    assert listed[draft["number"]]["status"] == "draft"
    assert listed[sent["number"]]["status"] == "submitted"

    cancel(order, owner)

    warns = acc.get(f"{SHEETS}{draft['id']}/").data["warnings"]
    assert any(f"Bekor qilingan buyurtma: ID {ref}" in w for w in warns)
    r = acc.post(f"{SHEETS}{draft['id']}/submit/")
    assert r.status_code == 400 and "Bekor qilingan" in str(r.data)
    assert SalarySheet.objects.get(pk=draft["id"]).status == "draft"
    r = boss_api.post(f"{SHEETS}{sent['id']}/approve/")
    assert r.status_code == 400 and "Bekor qilingan" in str(r.data)
    assert SalarySheet.objects.get(pk=sent["id"]).status == "submitted"

    # restored: the warning is gone and the sheets move on again
    restore_order(order, by=owner)
    warns = acc.get(f"{SHEETS}{draft['id']}/").data["warnings"]
    assert not any("Bekor qilingan" in w for w in warns)
    assert acc.post(f"{SHEETS}{draft['id']}/submit/").status_code == 200
    assert boss_api.post(f"{SHEETS}{sent['id']}/approve/").status_code == 200


def test_an_approved_sheet_stays_a_cost_of_the_cancelled_order(
    api, team, mk_order, boss, owner
):
    first, second = team[0], team[1]
    acc = api(*FILL)
    boss_api = api(*APPROVE, name="Rahbar")
    order = mk_order(status=OrderStatus.WORKING)
    ref = str(order.order_number)
    op(boss, "income", M10, "avans", ref)
    sheet = new_sheet(acc, first, "sborka")
    r = put(
        acc,
        sheet,
        members=[{"worker": first.pk, "share": "50"}, {"worker": second.pk, "share": "50"}],
        lines=[job(ref, "4000000")],
    )
    assert r.status_code == 200, r.data
    assert acc.post(f"{SHEETS}{sheet['id']}/submit/").status_code == 200
    assert boss_api.post(f"{SHEETS}{sheet['id']}/approve/").status_code == 200

    cost = S.order_stats(ref)["payroll"]
    assert cost > 0
    sug = S.client_refund_suggestion(order)
    assert sug["payroll"] == cost and sug["suggested"] == M10 - cost
    assert [s["status"] for s in cancel_preview(order)["sheets"]] == ["approved"]

    cancel(order, owner, refund_amount=sug["suggested"], member=boss)

    assert SalarySheet.objects.get(pk=sheet["id"]).status == "approved"  # left alone
    assert SheetCost.objects.filter(order_ref=ref).exists()
    st = S.order_stats(ref)
    assert st["payroll"] == cost and st["spent"] == cost


# ---------------------------------------------------------------- 10. bot contract values
def test_bot_order_card_of_a_cancelled_order(paid_order, boss, owner, bot_client):
    ref = str(paid_order.order_number)
    cancel(paid_order, owner, refund_amount=M7, member=boss)
    card = bot_client.get(f"finance/orders/{ref}/", actor=boss.telegram_id).data
    assert card["bucket"] == "tugadi"
    assert card["status_label"] == OrderStatus.CANCELLED.label
    assert card["stats"]["collected"] == "3000000.00" and card["stats"]["spent"] == "3000000.00"
    assert "refunded" not in card["stats"]  # the site-only figure never reaches the bot
    assert CAT_CLIENT_REFUND not in {c["code"] for c in card["stats"]["cats"]}


def test_bot_production_action_on_a_cancelled_order_is_400(
    mk_order, owner, make_staff, bot_client, bot_events
):
    asm = make_staff(
        "oauth.user_assembly", "assembly.view_assembly", name="Yig'uvchi", telegram_id=1001
    )
    order = mk_order(status=OrderStatus.INSTALLING)
    assembly = Assembly.objects.create(order=order, square=5, user=asm)
    cancel(order, owner)
    r = bot_client.post(
        f"assemblies/{assembly.pk}/finish/", actor=1001, data={"note": "Oshxona yig'ildi"}
    )
    assert r.status_code == 400 and CANCELLED_MSG in str(r.json())
    assert Assembly.objects.get(pk=assembly.pk).finished_at is None


# ---------------------------------------------------------------- review fixes
def test_stale_order_instances_cannot_move_a_cancelled_order_on(mk_order, owner):
    order = mk_order(status=OrderStatus.WORKING)
    Detailing.objects.create(order=order, square=2, done=True)
    stale = Order.objects.get(pk=order.pk)  # loaded before the cancel
    cancel(order, owner)
    for call in (lambda: advance_order_status(stale), lambda: send_order_to_assembly(stale)):
        with pytest.raises(ServiceError):
            call()
    assert fresh(order).status == OrderStatus.CANCELLED
    created = mk_order(status=OrderStatus.CREATED)
    stale_created = Order.objects.get(pk=created.pk)
    cancel(created, owner)
    with pytest.raises(ServiceError) as e:
        send_order_to_detailing(stale_created, due_at=timezone.now() + timedelta(days=2))
    assert CANCELLED_MSG in str(e.value)
    assert fresh(created).status == OrderStatus.CANCELLED


def test_assembly_writers_lock_and_recheck_the_order(mk_order, owner):
    order = mk_order(status=OrderStatus.ASSEMBLY)
    Detailing.objects.create(order=order, square=2, done=True)
    assembly = Assembly.objects.get(order=order)
    stale = Assembly.objects.select_related("order").get(pk=assembly.pk)
    cancel(order, owner)
    with pytest.raises(ServiceError):
        AS.mark_assembly_done(stale, by=None)
    assert fresh(order).status == OrderStatus.CANCELLED


def test_order_save_cannot_enter_or_leave_cancelled_by_itself(mk_order, owner):
    live = mk_order(status=OrderStatus.CREATED)
    live.status = OrderStatus.CANCELLED
    with pytest.raises(ServiceError):
        live.save()
    assert fresh(live).status == OrderStatus.CREATED
    other = mk_order(status=OrderStatus.CREATED)
    cancel(other, owner)
    again = fresh(other)
    again.status = OrderStatus.CREATED
    with pytest.raises(ServiceError):
        again.save()
    with pytest.raises(ServiceError):
        again.save(update_fields=["status"])
    # a save that does not touch the status still works
    stale = Order.objects.get(pk=other.pk)
    stale.address = "Yunusobod"
    stale.save(update_fields=["address"])
    restore_order(other, by=owner)
    assert fresh(other).status == OrderStatus.CREATED


def test_a_stale_open_cancellation_is_a_clear_error_not_a_500(paid_order, boss, owner):
    OrderCancellation.objects.create(
        order=paid_order, from_status="detailing", reason="eski yozuv", cancelled_by=owner
    )
    with pytest.raises(ServiceError):
        cancel(paid_order, owner, refund_amount=M3, member=boss)
    assert fresh(paid_order).status == OrderStatus.DETAILING
    assert not refund_ops().exists()


def test_refund_cap_has_no_slack_in_the_orders_own_currency(paid_order, boss, owner):
    # paid 10 000 000 so'm: one so'm more is refused (the +1 slack is for cross-currency)
    with pytest.raises(ServiceError):
        cancel(paid_order, owner, refund_amount=M10 + 1, member=boss)
    assert not refund_ops().exists()


def test_the_refund_category_has_its_own_create_message(boss):
    with pytest.raises(ServiceError) as e:
        op(boss, "expense", M1, CAT_CLIENT_REFUND)
    assert "faqat buyurtmani bekor qilishda yoziladi" in str(e.value)
    assert "o'chirib" not in str(e.value)
