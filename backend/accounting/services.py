"""Finance (Moliya) business rules — the single source of truth.

Both the Telegram bot (through the internal API api/views/bot/finance.py) and the site
REST API (api/views/finance.py) call these functions, so an operation booked in
Telegram and one booked on the site follow the same rules. Ported from code.txt
(Google Apps Script); the functions name their original in the docstring where it
helps to compare.

Telegram side effects (channel posts, "money was given to you") are not sent from
here: callers pass the returned objects to accounting/events.py, which queues events
for the bot service (core/bot_notify.py).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import requests
from constance import config
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, Max, Min, OuterRef, Q, Sum

from core.exceptions import ServiceConflict, ServiceError, ServiceForbidden, ServiceNotFound
from core.geo import obj_map_url
from oauth.models import TelegramMember, TelegramRole, User
from order.constants import OrderStatus
from order.models import Order

from .constants import (
    ARCHIVE_DAYS,
    BONUS_TIERS,
    CAT_ADVANCE,
    CAT_CLIENT_REFUND,
    CAT_FROM_BOSS,
    CAT_FUEL,
    CAT_PROFIT,
    CAT_REFUND,
    CAT_REST,
    CAT_SALARY,
    CAT_TRANSFER,
    WAREHOUSE_CAT,
    CategoryKind,
    Currency,
    OpKind,
    PayType,
)
from .models import (
    ClientFeedback,
    Debt,
    DebtAllocation,
    FinanceCategory,
    FinanceJobRun,
    ManualOrder,
    MoneyRequest,
    MonthReport,
    Operation,
    OrderAdvance,
    OrderBonus,
    SiteEntryTask,
    WarrantyLetter,
    Worker,
)
from .text import (
    add_months,
    cur_name,
    days_between,
    ddmm,
    fmt_cur,
    money,
    month_bounds,
    month_full,
    month_name,
    now,
    num,
    parse_money,
    today,
)

log = logging.getLogger("accounting")

ZERO = Decimal("0")


def D(v) -> Decimal:
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v or 0))


def q2(v) -> Decimal:
    return D(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def once(key: str) -> bool:
    """True the first time `key` is seen (reminders, daily jobs) — never twice."""
    try:
        with transaction.atomic():
            FinanceJobRun.objects.create(key=key[:191])
        return True
    except IntegrityError:
        return False


# =================================================================== members
def member_by_tg(telegram_id) -> TelegramMember | None:
    try:
        return TelegramMember.objects.select_related("user").get(telegram_id=int(telegram_id))
    except (TelegramMember.DoesNotExist, TypeError, ValueError):
        return None


def admins():
    return list(TelegramMember.objects.filter(role=TelegramRole.ADMIN))


def wallets():
    """Members who have a wallet (wallets_): admins and staff, minus task-only."""
    return [
        m
        for m in TelegramMember.objects.filter(
            role__in=[TelegramRole.ADMIN, TelegramRole.STAFF]
        ).select_related("user")
        if m.has_wallet
    ]


def staff():
    return [m for m in wallets() if m.role == TelegramRole.STAFF]


def duty_members(duty: str):
    """duty: is_site_entry / is_feedback / is_bonus_receiver / is_deadline_receiver /
    is_accountant."""
    return list(
        TelegramMember.objects.filter(
            **{duty: True}, role__in=[TelegramRole.ADMIN, TelegramRole.STAFF]
        )
    )


def register_member(telegram_id: int, name: str, username: str = "") -> tuple[TelegramMember, bool]:
    """Unknown account asks to join → pending, waiting for an admin.

    Never linked to a site account automatically: an admin links them on the site
    (Moliya → Sozlamalar)."""
    m = member_by_tg(telegram_id)
    if m:
        return m, False
    m = TelegramMember.objects.create(
        telegram_id=telegram_id,
        name=(name or username or str(telegram_id))[:255],
        username=(username or "")[:255],
        role=TelegramRole.PENDING,
    )
    return m, True


def set_member_role(member: TelegramMember, role: str) -> TelegramMember:
    if role not in TelegramRole.values:
        raise ServiceError("Noto'g'ri rol.")
    member.role = role
    member.save(update_fields=["role", "updated_at"])
    return member


def set_duty_exclusive(member: TelegramMember, duty: str) -> None:
    """/saytchi and /fikrchi pick ONE person for the duty (setCfg_ overwrote the id)."""
    if duty not in ("is_site_entry", "is_feedback"):
        raise ServiceError("Noto'g'ri vazifa.")
    with transaction.atomic():
        TelegramMember.objects.filter(**{duty: True}).exclude(pk=member.pk).update(**{duty: False})
        setattr(member, duty, True)
        member.save(update_fields=[duty, "updated_at"])


# =================================================================== categories
def categories(kind: str | None = None, active=True):
    qs = FinanceCategory.objects.prefetch_related("members")
    if active:
        qs = qs.filter(is_active=True)
    if kind:
        qs = qs.filter(kind=kind)
    return list(qs)


def category(code: str) -> FinanceCategory | None:
    return FinanceCategory.objects.filter(code=code).first()


def check_wallet_allowed(cat: FinanceCategory, member) -> None:
    """A category limited to some wallets (FinanceCategory.members, e.g. «Omborga
    xarid») is booked only into those wallets."""
    allowed = list(cat.members.values_list("pk", flat=True))
    if allowed and getattr(member, "pk", None) not in allowed:
        raise ServiceError(f"«{cat.name}» faqat tanlangan xodimlar hamyonidan yoziladi.")


# =================================================================== USD rate
def usd_rate() -> Decimal:
    """FIN_USD_RATE if set, else the Central Bank rate (3h cache), else the site's
    USD_CURRENCY setting."""
    manual = D(config.FIN_USD_RATE)
    if manual > 0:
        return manual
    cached = cache.get("fin_cbu_usd")
    if cached:
        return D(cached)
    if not cache.get("fin_cbu_down"):
        try:
            r = requests.get("https://cbu.uz/uz/arkhiv-kursov-valyut/json/USD/", timeout=4)
            rate = D(r.json()[0]["Rate"])
            if rate > 0:
                cache.set("fin_cbu_usd", str(rate), 3 * 3600)
                return rate
        except Exception:  # noqa: BLE001 — network/JSON: fall back to the site rate
            pass
        # remember the failure: one slow lookup, not one per order in a list
        cache.set("fin_cbu_down", "1", 10 * 60)
    return D(config.USD_CURRENCY)


def money_in(text: str) -> dict:
    """«500000», «1.5 mln», «300$» → {amount (so'm), cur, orig, rate} (reqMoneyIn_)."""
    val, cur = parse_money(text)
    if not val:
        raise ServiceError("Summani tushunmadim. Masalan: 500000, 1.5 mln yoki 300$")
    if cur != "USD":
        return {"amount": q2(round(val)), "cur": "UZS", "orig": None, "rate": None}
    rate = usd_rate()
    if not rate:
        raise ServiceError(
            "Dollar kursi topilmadi — so'mda yozing yoki rahbar /kurs 12050 qilib kursni kiritsin."
        )
    return {"amount": q2(round(val * rate)), "cur": "USD", "orig": val, "rate": rate}


def money_text(m: dict) -> str:
    """«300 USD (≈ 3 540 000 so'm)» or «500 000 so'm» (reqMoney_)."""
    if m.get("cur") == "USD":
        return f"{num(m.get('orig'))} USD (≈ {money(m['amount'])})"
    return money(m["amount"])


# =================================================================== orders
@dataclass
class OrderInfo:
    ref: str
    client: str = ""
    phone: str = ""
    order: Order | None = None
    manual: ManualOrder | None = None
    bucket: str = "jarayonda"  # yangi | jarayonda | kutish | yakun | tugadi
    status_label: str = ""
    total: Decimal = ZERO  # in `currency`
    currency: str = "UZS"
    paid: Decimal | None = None
    rest: Decimal | None = None
    price_uzs: Decimal = ZERO  # contract in so'm (for profit/debt maths)
    end_date: date | None = None
    ready_date: date | None = None
    address: str = ""
    lat: Decimal | None = None
    lon: Decimal | None = None
    map_url: str | None = None
    furniture: str = ""
    extra: dict = field(default_factory=dict)


def _done_dates(order_ids) -> dict[int, date]:
    """When each order last became «Готов», from the order history."""
    if not order_ids:
        return {}
    History = Order.history.model
    rows = (
        History.objects.filter(id__in=list(order_ids))
        .order_by("id", "history_date")
        .values_list("id", "status", "history_date")
    )
    out: dict[int, date] = {}
    prev: dict[int, str] = {}
    for oid, status, hdate in rows:
        if status == OrderStatus.DONE and prev.get(oid) != OrderStatus.DONE:
            out[oid] = hdate.date() if isinstance(hdate, datetime) else hdate
        prev[oid] = status
    return out


def _bucket(order: Order, ready: date | None) -> str:
    if order.status == OrderStatus.CANCELLED:
        return "tugadi"
    if order.status == OrderStatus.DONE:
        if ready and days_between(ready, today()) <= int(config.FIN_READY_DAYS or 30):
            return "yakun"
        return "tugadi"
    if order.status == OrderStatus.DETAILING:
        return "yangi"
    if order.status == OrderStatus.WAITING:
        return "kutish"
    return "jarayonda"


def _order_money(order: Order) -> tuple[Decimal, str, Decimal | None]:
    if not order.price:
        return ZERO, "UZS", None
    cur = str(order.price.currency)
    total = q2(D(order.price.amount) * (1 - D(order.discount or 0) / 100))
    paid = None
    if order.lost_money is not None:
        paid = D(order.lost_money.amount)
        if str(order.lost_money.currency) != cur:
            rate = usd_rate()
            paid = paid * rate if cur == "UZS" else (paid / rate if rate else ZERO)
        paid = q2(paid)
    return total, cur, paid


def _info_from_order(order: Order, ready: date | None) -> OrderInfo:
    total, cur, paid = _order_money(order)
    rest = None if paid is None or not total else max(ZERO, total - paid)
    client = order.client
    furniture = ""
    if getattr(order, "design_type", None):
        furniture = str(order.design_type)
    elif order.desc:
        furniture = order.desc.strip().splitlines()[0][:60]
    return OrderInfo(
        ref=str(order.order_number),
        client=(client.fio if client else "") or f"Mijoz #{order.order_number}",
        phone=str(client.phone) if client and client.phone else "",
        order=order,
        bucket=_bucket(order, ready),
        status_label=order.get_status_display(),
        total=total,
        currency=cur,
        paid=paid,
        rest=rest,
        price_uzs=q2(total * usd_rate()) if cur == "USD" else total,
        end_date=order.end_date,
        ready_date=ready,
        address=order.address or "",
        lat=order.lat,
        lon=order.lon,
        map_url=obj_map_url(order),
        furniture=furniture,
    )


def _site_orders_qs():
    return Order.objects.select_related("client", "design_type").exclude(order_number__isnull=True)


def order_info(ref: str | None) -> OrderInfo | None:
    ref = str(ref or "").strip().lstrip("#")
    if not ref:
        return None
    if ref.isdigit():
        order = _site_orders_qs().filter(order_number=int(ref)).first()
        if order:
            ready = None
            if order.status == OrderStatus.DONE:
                ready = _done_dates([order.id]).get(order.id)
                bonus = OrderBonus.objects.filter(order_ref=ref).first()
                if bonus:
                    ready = bonus.ready_date
            return _info_from_order(order, ready)
    mo = ManualOrder.objects.filter(ref__iexact=ref).first()
    if mo:
        return OrderInfo(
            ref=mo.ref,
            client=mo.client,
            phone=mo.phone,
            manual=mo,
            bucket="tugadi" if mo.is_closed else "jarayonda",
            status_label="Yopilgan" if mo.is_closed else "Jarayonda",
            total=mo.price,
            price_uzs=mo.price,
            ready_date=mo.closed,
        )
    return None


def open_orders(buckets: list[str]) -> list[OrderInfo]:
    """Site orders (+ open manual orders) in the given buckets, order of `buckets`."""
    qs = _site_orders_qs()
    want_done = "yakun" in buckets or "tugadi" in buckets
    statuses = []
    if "jarayonda" in buckets:
        statuses += [
            OrderStatus.CREATED,
            OrderStatus.WORKING,
            OrderStatus.ASSEMBLY,
            OrderStatus.INSTALLING,
        ]
    if "yangi" in buckets:
        statuses.append(OrderStatus.DETAILING)
    if "kutish" in buckets:
        statuses.append(OrderStatus.WAITING)
    if want_done:
        statuses.append(OrderStatus.DONE)
    if "tugadi" in buckets:
        # a cancelled order is «tugadi» too (a «yakun»-only list never holds it)
        statuses.append(OrderStatus.CANCELLED)
    orders = list(qs.filter(status__in=statuses).order_by("-order_number"))
    done_ids = [o.id for o in orders if o.status == OrderStatus.DONE]
    ready = _done_dates(done_ids)
    bonus_ready = dict(
        OrderBonus.objects.filter(order_ref__in=[str(o.order_number) for o in orders]).values_list(
            "order_ref", "ready_date"
        )
    )
    out = []
    for o in orders:
        r = bonus_ready.get(str(o.order_number)) or ready.get(o.id)
        info = _info_from_order(o, r)
        if info.bucket in buckets:
            out.append(info)
    if "jarayonda" in buckets:
        for mo in ManualOrder.objects.filter(is_closed=False):
            out.append(
                OrderInfo(
                    ref=mo.ref,
                    client=mo.client,
                    phone=mo.phone,
                    manual=mo,
                    total=mo.price,
                    price_uzs=mo.price,
                )
            )
    order_pos = {b: i for i, b in enumerate(buckets)}
    out.sort(key=lambda x: order_pos.get(x.bucket, 99))
    return out


def archive_orders() -> list[OrderInfo]:
    """«🗄 Arxiv ID»: Готов within the last ARCHIVE_DAYS days, newest first."""
    orders = list(_site_orders_qs().filter(status=OrderStatus.DONE))
    ready = _done_dates([o.id for o in orders])
    since = today() - timedelta(days=ARCHIVE_DAYS)
    out = []
    for o in orders:
        r = ready.get(o.id) or o.end_date
        if r and r >= since:
            out.append(_info_from_order(o, r))
    out.sort(key=lambda x: (x.ready_date or date.min, int(x.ref)), reverse=True)
    return out


def all_order_ids() -> list[str]:
    ids = [
        str(n)
        for n in Order.objects.exclude(order_number__isnull=True).values_list(
            "order_number", flat=True
        )
    ]
    return ids + list(ManualOrder.objects.values_list("ref", flat=True))


def unpaid_debts(refs) -> dict[str, dict[str, Decimal]]:
    """{order ref: {category code: so'm}} — the part of open «Qarzlar» on these orders
    that is not paid yet. It is the order's cost from the day the thing was taken on
    credit; every payment is an expense on the same ID that lowers this by as much, so
    «spent» stays the debt's full sum and nothing is counted twice. Debts are paid only
    through «Qarzlar» (owner's rule). A USD share is in so'm at the debt's own rate;
    a payment at another rate moves «spent» by the real difference."""
    refs = [str(r) for r in refs if r]
    if not refs:
        return {}
    allocs = list(
        DebtAllocation.objects.filter(
            order_ref__in=refs, debt__is_deleted=False, debt__status="open"
        ).select_related("debt__category")
    )
    if not allocs:
        return {}
    debt_ids = {a.debt_id for a in allocs}
    live = Operation.objects.filter(is_deleted=False)
    by_alloc = {
        r["debt_allocation_id"]: r
        for r in live.filter(debt_allocation_id__in=[a.id for a in allocs])
        .values("debt_allocation_id")
        .annotate(uzs=Sum("amount"), usd=Sum("orig_amount"))
    }
    # payments made before debts could be split carry no allocation: they belong to the
    # debt's only share
    no_alloc = {
        r["debt_id"]: r
        for r in live.filter(debt_id__in=debt_ids, debt_allocation__isnull=True)
        .values("debt_id")
        .annotate(uzs=Sum("amount"), usd=Sum("orig_amount"))
    }
    shares = dict(
        DebtAllocation.objects.filter(debt_id__in=debt_ids)
        .values("debt_id")
        .annotate(n=Count("id"))
        .values_list("debt_id", "n")
    )
    out: dict[str, dict[str, Decimal]] = {}
    for a in allocs:
        d = a.debt
        usd = d.currency == Currency.USD
        key = "usd" if usd else "uzs"
        paid = D((by_alloc.get(a.id) or {}).get(key))
        if shares.get(d.id) == 1:
            paid += D((no_alloc.get(d.id) or {}).get(key))
        left = max(D(a.amount) - paid, ZERO)
        if usd:
            # whole so'm, like a USD payment leg (round(orig * rate))
            left = q2(round(left * D(d.rate))) if d.rate else ZERO
        if left > 0:
            cats = out.setdefault(a.order_ref, {})
            cats[d.category.code] = cats.get(d.category.code, ZERO) + left
    return out


def order_stats(ref: str) -> dict:
    """Spent / collected per order (orderStats_)."""
    rows = list(
        Operation.objects.filter(order_ref=str(ref), is_deleted=False)
        .select_related("category", "member", "debt")
        .order_by("date", "number")
    )
    from payroll.services import car_money_op_ids, order_cost_lines, order_costs

    st = {"spent": ZERO, "collected": ZERO, "cats": {}, "rows": rows}
    # car money of an approved salary sheet: the sheet splits it over its IDs (below),
    # so the wallet expense typed with this ID is not counted again
    from .overhead import car_op_ids

    # + company cars (FinanceCar.is_overhead): overhead, shared by every order (stage 3)
    car_ids = car_money_op_ids([ref]) | car_op_ids([ref])
    st["refunded"] = ZERO
    for t in rows:
        if t.id in car_ids:
            continue
        if t.category.code == CAT_CLIENT_REFUND:
            # the client's money given back on a cancelled order: it lowers what was
            # collected, it is not a cost of the order
            st["refunded"] += t.amount
            st["collected"] -= t.amount
            continue
        # a transfer carries the order ref (handing a client's money to the boss) but
        # moves cash between wallets — it is not money spent on the order
        if t.kind == OpKind.EXPENSE and t.category.kind != CategoryKind.INTERNAL:
            st["spent"] += t.amount
            st["cats"][t.category.code] = st["cats"].get(t.category.code, ZERO) + t.amount
        elif t.kind == OpKind.INCOME and t.category.code == CAT_REFUND:
            # «↩️ Qaytim»: money back for something already bought for this order — it
            # lowers what the order cost (as in the summary), it is not client money
            st["spent"] -= t.amount
            st["cats"][CAT_REFUND] = st["cats"].get(CAT_REFUND, ZERO) - t.amount
        elif t.category.code in (CAT_ADVANCE, CAT_REST):
            st["collected"] += t.amount
    from warehouse.services import order_spending, order_spending_lines

    wh = order_spending([ref]).get(str(ref), ZERO)
    st["warehouse"] = wh
    st["warehouse_rows"] = order_spending_lines(ref) if wh else []
    if wh:
        st["spent"] += wh
        st["cats"][WAREHOUSE_CAT] = wh
    # approved salary sheets (payroll stage 2): the wage booked on the client without a
    # wallet move; salary payments never carry an order ID, so it is not counted twice
    pay = order_costs([ref]).get(str(ref), ZERO)
    st["payroll"] = pay
    st["payroll_rows"] = order_cost_lines(ref) if pay else []
    if pay:
        st["spent"] += pay
        st["cats"][CAT_SALARY] = st["cats"].get(CAT_SALARY, ZERO) + pay
    # what was taken on credit for this order and is not paid yet (see unpaid_debts)
    st["debt"] = ZERO
    for code, v in unpaid_debts([ref]).get(str(ref), {}).items():
        st["debt"] += v
        st["spent"] += v
        st["cats"][code] = st["cats"].get(code, ZERO) + v
    return st


def order_stats_bulk(refs) -> dict[str, dict]:
    """spent / collected / per-category for many orders in one query."""
    from payroll.services import car_money_op_ids, order_costs

    from .overhead import car_op_ids

    refs = list(refs)
    out: dict[str, dict] = {}
    rows = (
        Operation.objects.filter(order_ref__in=refs, is_deleted=False)
        # an approved salary sheet's car money is split by the sheet (order_costs)
        .exclude(id__in=car_money_op_ids(refs) | car_op_ids(refs))
        .values("order_ref", "kind", "category__code", "category__kind")
        .annotate(total=Sum("amount"))
    )
    for r in rows:
        st = out.setdefault(r["order_ref"], {"spent": ZERO, "collected": ZERO, "cats": {}})
        if r["category__code"] == CAT_CLIENT_REFUND:
            st["refunded"] = st.get("refunded", ZERO) + r["total"]
            st["collected"] -= r["total"]
        elif r["kind"] == OpKind.EXPENSE and r["category__kind"] != CategoryKind.INTERNAL:
            st["spent"] += r["total"]
            st["cats"][r["category__code"]] = st["cats"].get(r["category__code"], ZERO) + r["total"]
        elif r["kind"] == OpKind.INCOME and r["category__code"] == CAT_REFUND:
            st["spent"] -= r["total"]  # a refund lowers the order's cost (see order_stats)
            st["cats"][CAT_REFUND] = st["cats"].get(CAT_REFUND, ZERO) - r["total"]
        elif r["category__code"] in (CAT_ADVANCE, CAT_REST):
            st["collected"] += r["total"]
    from warehouse.services import order_spending

    for ref, wh in order_spending(list(refs)).items():
        st = out.setdefault(ref, {"spent": ZERO, "collected": ZERO, "cats": {}})
        st["spent"] += wh
        st["cats"][WAREHOUSE_CAT] = wh
    for ref, pay in order_costs(refs).items():
        st = out.setdefault(ref, {"spent": ZERO, "collected": ZERO, "cats": {}})
        st["spent"] += pay
        st["cats"][CAT_SALARY] = st["cats"].get(CAT_SALARY, ZERO) + pay
    for ref, cats in unpaid_debts(refs).items():
        st = out.setdefault(ref, {"spent": ZERO, "collected": ZERO, "cats": {}})
        for code, v in cats.items():
            st["spent"] += v
            st["debt"] = st.get("debt", ZERO) + v
            st["cats"][code] = st["cats"].get(code, ZERO) + v
    for st in out.values():
        st.setdefault("warehouse", st["cats"].get(WAREHOUSE_CAT, ZERO))
        st.setdefault("refunded", ZERO)
    return out


def order_infos(refs) -> dict[str, OrderInfo]:
    """order_info() for many refs with a fixed number of queries."""
    refs = [str(r) for r in refs if r]
    nums = [int(r) for r in refs if r.isdigit()]
    orders = list(_site_orders_qs().filter(order_number__in=nums))
    done = _done_dates([o.id for o in orders if o.status == OrderStatus.DONE])
    bonus_ready = dict(
        OrderBonus.objects.filter(order_ref__in=refs).values_list("order_ref", "ready_date")
    )
    out = {}
    for o in orders:
        ref = str(o.order_number)
        out[ref] = _info_from_order(o, bonus_ready.get(ref) or done.get(o.id))
    rest = [r for r in refs if r not in out]
    for mo in ManualOrder.objects.filter(ref__in=rest):
        out[mo.ref] = OrderInfo(
            ref=mo.ref,
            client=mo.client,
            phone=mo.phone,
            manual=mo,
            bucket="tugadi" if mo.is_closed else "jarayonda",
            status_label="Yopilgan" if mo.is_closed else "Jarayonda",
            total=mo.price,
            price_uzs=mo.price,
            ready_date=mo.closed,
        )
    return out


def create_manual_order(ref: str, client: str, phone: str = "", price=0) -> ManualOrder:
    ref = str(ref).strip()
    if not ref:
        raise ServiceError("ID kiritilmagan.")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,20}", ref):
        raise ServiceError(
            "ID faqat lotin harflari, raqamlar va «-» dan iborat bo'lishi kerak (20 tagacha)."
        )
    if order_info(ref):
        raise ServiceError("Bu ID band. Boshqasini yozing.")
    return ManualOrder.objects.create(
        ref=ref, client=client[:255], phone=phone[:64], price=q2(price), opened=today()
    )


def next_manual_ref() -> str:
    nums = []
    for ref in ManualOrder.objects.values_list("ref", flat=True):
        if ref.upper().startswith("SM-") and ref[3:].isdigit():
            nums.append(int(ref[3:]))
    return f"SM-{(max(nums) if nums else 0) + 1:03d}"


def _resolve_order(ref: str | None) -> tuple[str, Order | None]:
    ref = str(ref or "").strip().lstrip("#")[:32]
    if not ref:
        return "", None
    order = Order.objects.filter(order_number=int(ref)).first() if ref.isdigit() else None
    return ref, order


# =================================================================== operations
def _next_number(model) -> int:
    return (model.objects.aggregate(m=Max("number"))["m"] or 0) + 1


CLIENT_REFUND_LOCKED_MSG = (
    "Mijozga qaytarilgan pul buyurtmani bekor qilishda yoziladi — o'chirib bo'lmaydi"
)
CLIENT_REFUND_CREATE_MSG = "Mijozga qaytarish faqat buyurtmani bekor qilishda yoziladi"


def create_operation(
    *,
    member: TelegramMember,
    kind: str,
    amount,
    category_code: str,
    author: TelegramMember | None = None,
    currency: str = "UZS",
    orig_amount=None,
    rate=None,
    order_ref: str | None = None,
    comment: str = "",
    receipt_file_id: str = "",
    worker: str = "",
    pay_type: str = "",
    source: str = "bot",
    site_user: User | None = None,
    on_date: date | None = None,
    at_time: time | None = None,
    number: int | None = None,
    actor_admin: bool = False,
    internal: bool = False,
    debt: Debt | None = None,
    debt_allocation: DebtAllocation | None = None,
) -> Operation:
    """addTx_: one row in a member's wallet.

    actor_admin: the person booking is a finance admin (rahbar / site user with
    view_all_operations). internal=True is for rows this module books itself
    (transfers, «Rahbardan», «Pul oldim») — the caller already checked who may."""
    if kind not in OpKind.values:
        raise ServiceError("Noto'g'ri tur.")
    amount = q2(amount)
    if amount <= 0:
        raise ServiceError("Summa 0 dan katta bo'lishi kerak.")
    cat = category(category_code)
    if not cat:
        raise ServiceError("Kategoriya topilmadi.")
    if not cat.is_active:
        raise ServiceError(f"«{cat.name}» kategoriyasi endi ishlatilmaydi.")
    if cat.kind == CategoryKind.EXPENSE and kind != OpKind.EXPENSE:
        raise ServiceError("Bu kategoriya faqat chiqim uchun.")
    if cat.kind == CategoryKind.INCOME and kind != OpKind.INCOME:
        raise ServiceError("Bu kategoriya faqat kirim uchun.")
    is_salary = kind == OpKind.EXPENSE and cat.code == CAT_SALARY
    pay_type = clean_pay_type(pay_type or "Avans", worker) if is_salary else ""
    if currency == "USD" and (not orig_amount or not rate):
        raise ServiceError("Dollar summasi va kursi kerak.")
    if cat.code == CAT_PROFIT and not internal:
        # capped by the profit pool and locked there — never a plain booking
        raise ServiceError("Foyda faqat saytdagi «Foyda» sahifasidan yechiladi.")
    if cat.code == CAT_CLIENT_REFUND and not internal:
        # booked only by book_client_refund when the owner cancels an order
        raise ServiceError(CLIENT_REFUND_CREATE_MSG)
    if not internal:
        _check_category_allowed(cat, actor_admin)
        _check_date_allowed(on_date, actor_admin)
        check_wallet_allowed(cat, member)
    ref, order = _resolve_order(order_ref)
    if kind == OpKind.EXPENSE and (cat.no_order or cat.code == CAT_SALARY):
        ref, order = "", None
    stamp = now()
    for _ in range(5):
        try:
            with transaction.atomic():
                return Operation.objects.create(
                    number=number or _next_number(Operation),
                    date=on_date or stamp.date(),
                    time=(
                        at_time
                        if (at_time or on_date)
                        else stamp.time().replace(second=0, microsecond=0)
                    ),
                    member=member,
                    author=author,
                    site_user=site_user,
                    kind=kind,
                    amount=amount,
                    currency=currency,
                    orig_amount=q2(orig_amount) if currency == "USD" else None,
                    rate=D(rate) if currency == "USD" else None,
                    category=cat,
                    order=order,
                    order_ref=ref,
                    comment=(comment or "")[:2000],
                    receipt_file_id=receipt_file_id or "",
                    worker=(worker or "")[:255],
                    pay_type=pay_type,
                    source=source,
                    debt=debt,
                    debt_allocation=debt_allocation,
                )
        except IntegrityError:
            if number:
                raise ServiceError(f"#{number} raqamli amal allaqachon bor.")
            continue
    raise ServiceError("Amalni saqlab bo'lmadi, qayta urinib ko'ring.")


def is_boss_worker(name: str) -> bool:
    """The salary goes to a worker marked «Rahbar» (the boss's own salary row)."""
    name = " ".join(str(name or "").split())
    return bool(name) and Worker.objects.filter(is_boss=True, name__iexact=name).exists()


def clean_pay_type(pay_type: str, worker: str) -> str:
    """«Avans» / «Oylik» for everyone; «Uy uchun» only on the boss's own salary."""
    if pay_type not in PayType.values:
        raise ServiceError("Oylik turi noto'g'ri.", "pay_type")
    if pay_type == PayType.HOME and not is_boss_worker(worker):
        raise ServiceError("«Uy uchun» faqat rahbar oyligida tanlanadi.", "pay_type")
    return pay_type


STAFF_DAYS = 2  # staff may change/delete their own entries this many days back (canDelete_)


def _check_category_allowed(cat: FinanceCategory, actor_admin: bool):
    if cat.kind == CategoryKind.INTERNAL:
        raise ServiceError("O'tkazma faqat «Xodimga pul berish» orqali yoziladi.")
    if not actor_admin and (cat.code == CAT_FROM_BOSS or cat.admin_only):
        raise ServiceError("Bu kategoriyani faqat rahbar yoza oladi.")


def _check_date_allowed(on_date: date | None, actor_admin: bool):
    if actor_admin or on_date is None:
        return
    if not (today() - timedelta(days=STAFF_DAYS) <= on_date <= today()):
        raise ServiceError(f"Sanani faqat oxirgi {STAFF_DAYS} kun ichida tanlash mumkin.")


def can_modify(
    member: TelegramMember | None, op: Operation | None, admin: bool, edit: bool = False
) -> bool:
    """Admins: any row. Others: only what they booked themselves, at most 2 days old,
    and never the boss's «Rahbardan» money (canDelete_ in code.txt).

    edit=True (the site only — the bot has no edit): staff also can't change money a
    client paid («Pul oldim», others were already told the amount) or a transfer (the
    colleague's wallet would change behind their back). Deleting those stays allowed,
    as in the bot."""
    if not op or op.is_deleted:
        return False
    if admin:
        return True
    ok = bool(
        member
        and op.author_id == member.id
        and op.member_id == member.id
        and days_between(op.date, today()) <= STAFF_DAYS
        and op.category.code != CAT_FROM_BOSS
    )
    if ok and edit:
        is_collection = op.comment.startswith("Pul oldim") or bool(op.handover)
        ok = not is_collection and op.category.kind != CategoryKind.INTERNAL and not _pair_of(op)
    return ok


EDITABLE_FIELDS = {
    "amount",
    "currency",
    "orig_amount",
    "rate",
    "category_code",
    "order_ref",
    "comment",
    "worker",
    "pay_type",
    "date",
    "member",
    "kind",
}


AUDIT_FIELDS = (
    "kind",
    "amount",
    "currency",
    "orig_amount",
    "rate",
    "category",
    "member",
    "order_ref",
    "comment",
    "worker",
    "pay_type",
    "date",
)


def _audit_snapshot(op: Operation) -> dict:
    def text(name):
        v = getattr(op, name)
        if name == "category":
            return v.name if v else ""
        if name == "member":
            return v.name if v else ""
        if name == "kind":
            return op.get_kind_display()
        return "" if v is None else str(v)

    return {name: text(name) for name in AUDIT_FIELDS}


def log_change(op: Operation, action: str, *, by_user=None, by_member=None, changes=None):
    """One audit line for «Amallar» (OperationChange). via = site when a site user acted."""
    from .models import OperationChange

    name = ""
    if by_user is not None:
        name = by_user.name or str(by_user.phone or "")
    elif by_member is not None:
        name = by_member.name
    return OperationChange.objects.create(
        operation=op,
        action=action,
        by_user=by_user,
        by_member=by_member,
        by_name=name[:255],
        via="site" if by_user is not None else ("bot" if by_member is not None else ""),
        changes=changes or {},
    )


def update_operation(
    op: Operation, data: dict, site_user: User | None = None, actor_admin: bool = False
) -> Operation:
    """Site edit of an operation. A transfer's other half follows amount/date; its
    kind, category and wallet can't change (the pair would stop matching)."""
    if op.is_deleted:
        raise ServiceError("O'chirilgan amalni tahrirlab bo'lmaydi.")
    unknown = set(data) - EDITABLE_FIELDS
    if unknown:
        raise ServiceError("Tahrirlab bo'lmaydigan maydon: " + ", ".join(sorted(unknown)))
    with transaction.atomic():
        op = Operation.objects.select_for_update().select_related("category").get(pk=op.pk)
        before = _audit_snapshot(op)
        if op.debt_id:
            current = {
                "kind": op.kind,
                "category_code": op.category.code,
                "currency": op.currency,
                "order_ref": op.order_ref,
            }
            if data.get("date") and data["date"] < op.debt.date:
                raise ServiceError("To'lov sanasi qarz olingan sanadan oldin bo'lishi mumkin emas.")
            if "order_ref" in data:
                data = {**data, "order_ref": _resolve_order(data["order_ref"])[0]}
            # owner's rule: a debt is paid from the payer's own wallet, an edit can't move it
            moved = "member" in data and getattr(data["member"], "pk", data["member"]) != (
                op.member_id
            )
            if moved or any(k in data and data[k] != v for k, v in current.items()):
                raise ServiceError(
                    "Bu qarz to'lovi — hamyoni, turi, kategoriyasi, valyutasi va buyurtmasi "
                    "o'zgarmaydi; o'chirib qaytadan to'lang."
                )
        pair = _pair_of(op)
        if pair or op.category.kind == CategoryKind.INTERNAL:
            current = {"kind": op.kind, "category_code": op.category.code, "member": op.member_id}
            changed = [
                k
                for k, v in current.items()
                if k in data and (getattr(data[k], "pk", data[k])) != v
            ]
            if changed:
                raise ServiceError(
                    "O'tkazmaning turi, kategoriyasi va hamyoni o'zgarmaydi — o'chirib qaytadan yozing."
                )
        if "date" in data:
            _check_date_allowed(data["date"], actor_admin)
        if "kind" in data:
            op.kind = data["kind"]
        cat_changed = False
        money_keys = {"amount", "orig_amount", "rate", "currency", "kind", "member"}
        if op.category.code == CAT_PROFIT and (
            money_keys & set(data) or data.get("category_code", CAT_PROFIT) != CAT_PROFIT
        ):
            raise ServiceError(
                "«Foyda yechish»ni o'zgartirib bo'lmaydi — o'chirib, «Foyda» sahifasidan qaytadan yeching."
            )
        if op.category.code == CAT_CLIENT_REFUND:
            moved = "member" in data and getattr(data["member"], "pk", data["member"]) != (
                op.member_id
            )
            money_changed = (
                ("amount" in data and q2(data["amount"]) != op.amount)
                or ("currency" in data and data["currency"] != op.currency)
                or ("kind" in data and data["kind"] != op.kind)
                or (
                    "orig_amount" in data
                    and data["orig_amount"] not in (None, "")
                    and (op.orig_amount is None or q2(data["orig_amount"]) != q2(op.orig_amount))
                )
                or (
                    "rate" in data
                    and data["rate"] not in (None, "")
                    and (op.rate is None or D(data["rate"]) != D(op.rate))
                )
            )
            if (
                moved
                or money_changed
                or data.get("category_code", CAT_CLIENT_REFUND) != CAT_CLIENT_REFUND
                or ("order_ref" in data and _resolve_order(data["order_ref"])[0] != op.order_ref)
            ):
                raise ServiceError(
                    "Mijozga qaytarilgan pulning summasi, hamyoni, kategoriyasi va buyurtmasi "
                    "o'zgarmaydi — faqat izoh va chek."
                )
        if "category_code" in data and data["category_code"] != op.category.code:
            if data["category_code"] == CAT_CLIENT_REFUND:
                raise ServiceError(CLIENT_REFUND_CREATE_MSG)
            if data["category_code"] == CAT_PROFIT:
                raise ServiceError("Foyda faqat saytdagi «Foyda» sahifasidan yechiladi.")
            if CAT_FROM_BOSS in (data["category_code"], op.category.code):
                # a «Rahbardan» row carries the boss's paired chiqim (boss_hand_out)
                raise ServiceError(
                    "«Rahbardan» kategoriyasini o'zgartirib bo'lmaydi — o'chirib qaytadan yozing."
                )
            cat = category(data["category_code"])
            if not cat:
                raise ServiceError("Kategoriya topilmadi.")
            if not cat.is_active:
                raise ServiceError(f"«{cat.name}» kategoriyasi endi ishlatilmaydi.")
            _check_category_allowed(cat, actor_admin)
            op.category = cat
            cat_changed = True
        if op.category.kind == CategoryKind.EXPENSE and op.kind != OpKind.EXPENSE:
            raise ServiceError("Bu kategoriya faqat chiqim uchun.")
        if op.category.kind == CategoryKind.INCOME and op.kind != OpKind.INCOME:
            raise ServiceError("Bu kategoriya faqat kirim uchun.")
        if "member" in data:
            member_changed = getattr(data["member"], "pk", data["member"]) != op.member_id
            op.member = data["member"]
        else:
            member_changed = False
        if cat_changed or member_changed:
            check_wallet_allowed(op.category, op.member)
        if "currency" in data:
            op.currency = data["currency"]
        if "orig_amount" in data:
            op.orig_amount = (
                q2(data["orig_amount"]) if data["orig_amount"] not in (None, "") else None
            )
        if "rate" in data:
            op.rate = D(data["rate"]) if data["rate"] not in (None, "") else None
        if op.currency == "USD":
            if not op.orig_amount or not op.rate:
                raise ServiceError("Dollar summasi va kursi kerak.")
            op.amount = q2(round(op.orig_amount * op.rate))
        else:
            op.orig_amount = op.rate = None
            if "amount" in data:
                op.amount = q2(data["amount"])
        if op.amount <= 0:
            raise ServiceError("Summa 0 dan katta bo'lishi kerak.")
        if "order_ref" in data:
            op.order_ref, op.order = _resolve_order(data["order_ref"])
        if "comment" in data:
            op.comment = (data["comment"] or "")[:2000]
        if "worker" in data:
            op.worker = (data["worker"] or "")[:255]
        if "pay_type" in data:
            op.pay_type = data["pay_type"] or ""
        # same rule as create_operation: a salary is never booked on an order — the
        # approved salary sheet books the wage there (payroll), so it would count twice
        if op.kind == OpKind.EXPENSE and op.category.code == CAT_SALARY:
            op.order_ref, op.order = "", None
        if op.category.code != CAT_SALARY or op.kind != OpKind.EXPENSE:
            op.pay_type = ""
        elif op.pay_type and ("pay_type" in data or "worker" in data):
            op.pay_type = clean_pay_type(op.pay_type, op.worker)
        if "date" in data and data["date"]:
            op.date = data["date"]
        op.site_user = site_user or op.site_user
        op.save()
        if op.debt_id:
            refresh_debt(op.debt_id)
        after = _audit_snapshot(op)
        diff = {k: [before[k], after[k]] for k in AUDIT_FIELDS if before[k] != after[k]}
        if diff:
            log_change(op, "edit", by_user=site_user, changes=diff)
        if pair:
            pair.amount, pair.currency, pair.orig_amount, pair.rate, pair.date = (
                op.amount,
                op.currency,
                op.orig_amount,
                op.rate,
                op.date,
            )
            pair.save(
                update_fields=["amount", "currency", "orig_amount", "rate", "date", "updated_at"]
            )
    return op


def _pair_of(op: Operation) -> Operation | None:
    if op.pair_id:
        return op.pair
    return Operation.objects.filter(pair=op).first()


def can_delete(member: TelegramMember | None, op: Operation | None) -> bool:
    """Bot rule: admins always, others their own recent entries."""
    return can_modify(member, op, bool(member and member.is_admin))


def delete_operation(op: Operation, *, by_user=None, by_member=None) -> list[Operation]:
    """Soft delete; a transfer is deleted on both sides. Returns what was deleted."""
    if op.category.code == CAT_CLIENT_REFUND:
        raise ServiceError(CLIENT_REFUND_LOCKED_MSG)
    with transaction.atomic():
        deleted = []
        for t in [op, _pair_of(op)]:
            if t and not t.is_deleted:
                t.is_deleted = True
                t.deleted_at = now()
                t.save(update_fields=["is_deleted", "deleted_at", "updated_at"])
                log_change(t, "delete", by_user=by_user, by_member=by_member)
                deleted.append(t)
        for t in deleted:
            if t.debt_id:
                refresh_debt(t.debt_id)
    return deleted


def restore_operation(op: Operation, *, by_user=None, by_member=None) -> Operation:
    if op.category.code == CAT_CLIENT_REFUND:
        raise ServiceError(CLIENT_REFUND_LOCKED_MSG)
    if op.handover == "deleted":
        raise ServiceError(
            "Bu yozuvni rahbar «alohida kiritganman» deb o'chirgan — tiklansa pul ikki marta hisoblanadi."
        )
    with transaction.atomic():
        for t in [op, _pair_of(op)]:
            if t and t.is_deleted:
                t.is_deleted = False
                t.deleted_at = None
                t.save(update_fields=["is_deleted", "deleted_at", "updated_at"])
                log_change(t, "restore", by_user=by_user, by_member=by_member)
                if t.debt_id:
                    refresh_debt(t.debt_id)
    return op


def create_transfer(
    *,
    sender: TelegramMember,
    receiver: TelegramMember,
    amount,
    comment: str = "",
    author: TelegramMember | None = None,
    order_ref: str = "",
    currency="UZS",
    orig_amount=None,
    rate=None,
    source="bot",
    site_user=None,
) -> tuple[Operation, Operation]:
    """trSave_ / handoverDo_: chiqim from one wallet + kirim into another, linked."""
    if not sender.has_wallet or not receiver.has_wallet:
        raise ServiceError("O'tkazma faqat hamyoni bor (tasdiqlangan) xodimlar o'rtasida bo'ladi.")
    if sender.pk == receiver.pk:
        raise ServiceError("O'zingizga o'tkazib bo'lmaydi.")
    with transaction.atomic():
        out = create_operation(
            internal=True,
            member=sender,
            author=author or sender,
            kind=OpKind.EXPENSE,
            amount=amount,
            category_code=CAT_TRANSFER,
            comment=comment,
            worker=receiver.name,
            order_ref=order_ref,
            currency=currency,
            orig_amount=orig_amount,
            rate=rate,
            source=source,
            site_user=site_user,
        )
        inc = create_operation(
            internal=True,
            member=receiver,
            author=author or sender,
            kind=OpKind.INCOME,
            amount=amount,
            category_code=CAT_TRANSFER,
            comment=f"#{out.number}" + (f": {comment}" if comment else ""),
            worker=sender.name,
            order_ref=order_ref,
            currency=currency,
            orig_amount=orig_amount,
            rate=rate,
            source=source,
            site_user=site_user,
        )
        inc.pair = out
        inc.save(update_fields=["pair"])
    return out, inc


def balance(member: TelegramMember, until: date | None = None) -> Decimal:
    qs = Operation.objects.filter(member=member, is_deleted=False)
    if until:
        qs = qs.filter(date__lte=until)
    agg = qs.aggregate(
        inc=Sum("amount", filter=Q(kind=OpKind.INCOME)),
        exp=Sum("amount", filter=Q(kind=OpKind.EXPENSE)),
    )
    return (agg["inc"] or ZERO) - (agg["exp"] or ZERO)


def balances() -> dict[int, Decimal]:
    rows = (
        Operation.objects.filter(is_deleted=False)
        .values("member_id")
        .annotate(
            inc=Sum("amount", filter=Q(kind=OpKind.INCOME)),
            exp=Sum("amount", filter=Q(kind=OpKind.EXPENSE)),
        )
    )
    return {r["member_id"]: (r["inc"] or ZERO) - (r["exp"] or ZERO) for r in rows}


def last_day(member: TelegramMember) -> date | None:
    return Operation.objects.filter(member=member, is_deleted=False).aggregate(m=Max("date"))["m"]


# =================================================================== company totals
def is_company_expense(op: Operation, scope_all=True) -> bool:
    """expOf_: for the whole company internal moves and personal spending are not
    expenses; inside one wallet only transfers are excluded."""
    if op.kind != OpKind.EXPENSE:
        return False
    return not op.category.excluded if scope_all else op.category.code != CAT_TRANSFER


def is_company_income(op: Operation, scope_all=True) -> bool:
    if op.kind != OpKind.INCOME:
        return False
    return not op.category.excluded if scope_all else op.category.code != CAT_TRANSFER


def period_ops(start: date | None, end: date | None, member: TelegramMember | None = None):
    qs = Operation.objects.filter(is_deleted=False).select_related("category", "member")
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    if member:
        qs = qs.filter(member=member)
    return qs


def summary(start: date | None, end: date | None, member: TelegramMember | None = None) -> dict:
    """Totals for «📊 Ma'lumot» and the site dashboard (info_ / buildDashboard_)."""
    scope_all = member is None
    rows = list(period_ops(start, end, member))

    def is_refund(t):
        return t.kind == OpKind.INCOME and t.category.code == CAT_REFUND

    def is_income(t):
        return is_company_income(t, scope_all) and not is_refund(t)

    def is_client_refund(t):
        # the client's prepayment given back on a cancelled order: the company took the
        # money as income, so company-wide it lowers the income; inside one wallet it is a
        # plain expense (is_company_expense)
        return scope_all and t.kind == OpKind.EXPENSE and t.category.code == CAT_CLIENT_REFUND

    client_refund = sum((t.amount for t in rows if is_client_refund(t)), ZERO)
    refund = sum((t.amount for t in rows if is_refund(t)), ZERO)
    # a refund lowers what was spent instead of counting as income
    exp = sum((t.amount for t in rows if is_company_expense(t, scope_all)), ZERO) - refund
    inc = sum((t.amount for t in rows if is_income(t)), ZERO) - client_refund

    def group(pred, sign=1):
        g: dict[str, dict] = {}
        for t in rows:
            if not pred(t):
                continue
            c = t.category
            x = g.setdefault(
                c.code,
                {
                    "code": c.code,
                    "name": c.name,
                    "emoji": c.emoji,
                    "color": c.color,
                    "sum": ZERO,
                    "n": 0,
                },
            )
            x["sum"] += sign * t.amount
            x["n"] += 1
        return sorted(g.values(), key=lambda x: -x["sum"])

    def total(pred):
        return sum((t.amount for t in rows if pred(t)), ZERO)

    boss_outs = set(
        Operation.objects.filter(
            category__code=CAT_FROM_BOSS, pair_id__in=[t.id for t in rows]
        ).values_list("pair_id", flat=True)
    )

    salary: dict[str, Decimal] = {}
    for t in rows:
        if t.kind == OpKind.EXPENSE and t.category.code == CAT_SALARY:
            k = t.worker or "— (ism yozilmagan)"
            salary[k] = salary.get(k, ZERO) + t.amount
    return {
        "expense": exp,
        "income": inc,
        "balance": inc - exp,
        "given_to_staff": total(
            lambda t: t.kind == OpKind.INCOME and t.category.code == CAT_FROM_BOSS
        ),
        "boss_personal": total(
            lambda t: t.kind == OpKind.EXPENSE and t.category.code == "rahbarga"
        ),
        "home": total(lambda t: t.kind == OpKind.EXPENSE and t.category.code == "uy"),
        # a boss hand-out's chiqim is already in given_to_staff: not a staff transfer
        "transfers": total(
            lambda t: t.kind == OpKind.EXPENSE
            and t.category.code == CAT_TRANSFER
            and t.id not in boss_outs
        ),
        "refund": refund,
        "expense_by_category": group(lambda t: is_company_expense(t, scope_all))
        + group(is_refund, sign=-1),
        "income_by_category": group(is_income) + group(is_client_refund, sign=-1),
        "client_refund": client_refund,
        "salary_by_worker": sorted(salary.items(), key=lambda kv: -kv[1]),
        "count": len(rows),
    }


NO_WORKER = "— (ism yozilmagan)"


def _worker_key(name: str) -> str:
    return "" if name == NO_WORKER else " ".join(str(name or "").split()).lower()


def salary_ops(start: date | None = None, end: date | None = None):
    """Every salary/advance paid out (the «Ishchi kartasi» sheet's SUMIFS base)."""
    qs = Operation.objects.filter(
        is_deleted=False, kind=OpKind.EXPENSE, category__code=CAT_SALARY
    ).select_related("member")
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    return qs


def worker_list(start: date | None, end: date | None) -> list[dict]:
    """The worker picker of «Ishchi kartasi»: the «Ishchilar» catalog plus anyone a
    salary was written to by hand, with what each got in the period."""
    out: dict[str, dict] = {}
    for w in Worker.objects.defer("salary_template"):
        out.setdefault(
            _worker_key(w.name),
            {
                "name": w.name,
                "group": w.group,
                "position": w.position,
                "is_active": w.is_active,
                "in_catalog": True,
                "total": ZERO,
                "count": 0,
            },
        )
    for name, amount in salary_ops(start, end).values_list("worker", "amount"):
        k = _worker_key(name)
        if not k:
            name = NO_WORKER
        x = out.setdefault(
            k,
            {
                "name": name,
                "group": "",
                "position": "",
                "is_active": True,
                "in_catalog": False,
                "total": ZERO,
                "count": 0,
            },
        )
        x["total"] += amount
        x["count"] += 1
    # people paid by hand but missing from the catalog still show up for the period
    return [x for x in out.values() if x["in_catalog"] or x["count"]]


def worker_card(name: str, start: date | None, end: date | None) -> dict:
    """«👷 Ishchi kartasi»: what one worker got in a period — advance, salary, who paid
    and every payment, newest first."""
    key = _worker_key(name)
    every = [t for t in salary_ops() if _worker_key(t.worker) == key]
    rows = [t for t in every if (not start or t.date >= start) and (not end or t.date <= end)]
    rows.sort(key=lambda t: (t.date, t.time or time.min, t.id), reverse=True)

    def total(pred=lambda t: True):
        return sum((t.amount for t in rows if pred(t)), ZERO)

    givers: dict[str, dict] = {}
    for t in rows:
        g = givers.setdefault(t.member.name, {"name": t.member.name, "sum": ZERO, "count": 0})
        g["sum"] += t.amount
        g["count"] += 1
    w = Worker.objects.defer("salary_template").filter(name__iexact=" ".join(name.split())).first()
    return {
        "worker_id": w.pk if w else None,
        "pay_day": w.pay_day if w else None,
        "template_name": w.salary_template_name if w else "",
        "name": w.name if w else name,
        "group": w.group if w else "",
        "position": w.position if w else "",
        "in_catalog": bool(w),
        "is_boss": bool(w and w.is_boss),
        "advance": total(lambda t: t.pay_type == PayType.ADVANCE),
        "salary": total(lambda t: t.pay_type == PayType.SALARY),
        "home": total(lambda t: t.pay_type == PayType.HOME),
        "other": total(lambda t: t.pay_type not in PayType.values),
        "total": total(),
        "count": len(rows),
        "last_date": max((t.date for t in every), default=None),
        "all_time": sum((t.amount for t in every), ZERO),
        "by_giver": sorted(givers.values(), key=lambda g: -g["sum"]),
        "rows": rows,
    }


def months_series(member: TelegramMember | None = None, months: int = 7) -> list[dict]:
    out = []
    for k in range(-(months - 1), 1):
        ym = add_months(today().strftime("%Y-%m"), k)
        s, e = month_bounds(ym)
        sm = summary(s, e, member)
        out.append(
            {"month": ym, "label": month_name(ym), "income": sm["income"], "expense": sm["expense"]}
        )
    return out


# =================================================================== money requests
def create_request(member: TelegramMember, m: dict, reason: str = "") -> MoneyRequest:
    for _ in range(5):
        try:
            with transaction.atomic():
                return MoneyRequest.objects.create(
                    number=_next_number(MoneyRequest),
                    member=member,
                    amount=m["amount"],
                    currency=m["cur"],
                    orig_amount=m.get("orig"),
                    rate=m.get("rate"),
                    reason=(reason or "")[:300],
                )
        except IntegrityError:
            continue
    raise ServiceError("So'rovni saqlab bo'lmadi.")


def give_request(
    req: MoneyRequest, by: TelegramMember | None, m: dict, site_user=None
) -> Operation:
    """reqGive_: the boss gave the money → kirim «Rahbardan» into the wallet."""
    with transaction.atomic():
        req = MoneyRequest.objects.select_for_update().get(pk=req.pk)
        if req.status != "pending":
            raise ServiceConflict("Bu so'rovga allaqachon javob berilgan.")
        op = create_operation(
            internal=True,
            member=req.member,
            author=by,
            kind=OpKind.INCOME,
            amount=m["amount"],
            category_code=CAT_FROM_BOSS,
            currency=m["cur"],
            orig_amount=m.get("orig"),
            rate=m.get("rate"),
            comment=f"So'rov #{req.number}" + (f": {req.reason}" if req.reason else ""),
            source="site" if site_user else "bot",
            site_user=site_user,
        )
        boss_hand_out(op, by)
        req.status = "given"
        req.answer = "berildi " + (
            f"{num(m.get('orig'))}$" if m["cur"] == "USD" else num(m["amount"])
        )
        req.answered_by = by
        req.operation = op
        req.answered_at = now()
        req.save()
    return op


def reject_request(req: MoneyRequest, by: TelegramMember | None) -> MoneyRequest:
    with transaction.atomic():
        req = MoneyRequest.objects.select_for_update().get(pk=req.pk)
        if req.status != "pending":
            raise ServiceConflict("Bu so'rovga allaqachon javob berilgan.")
        req.status = "rejected"
        req.answer = "rad etildi"
        req.answered_by = by
        req.answered_at = now()
        req.save()
    return req


# =================================================================== month report
def month_for_report() -> str:
    t = today()
    return add_months(t.strftime("%Y-%m"), -1) if t.day <= 5 else t.strftime("%Y-%m")


def month_summary(member: TelegramMember, ym: str) -> dict:
    s, e = month_bounds(ym)
    rows = list(period_ops(s, e, member))
    inc = sum((t.amount for t in rows if t.kind == OpKind.INCOME), ZERO)
    out = sum((t.amount for t in rows if t.kind == OpKind.EXPENSE), ZERO)
    opening = balance(member, s - timedelta(days=1))
    return {
        "month": ym,
        "opening": opening,
        "income": inc,
        "expense": out,
        "closing": opening + inc - out,
        "count": len(rows),
    }


def submit_month(member: TelegramMember, ym: str, note: str = "") -> MonthReport:
    sm = month_summary(member, ym)
    rep, _ = MonthReport.objects.update_or_create(
        member=member,
        month=ym,
        defaults={"submitted_at": now(), "balance": sm["closing"], "note": (note or "")[:300]},
    )
    return rep


# =================================================================== bonus («Готов»)
def bonus_percent(days: int) -> Decimal:
    for limit, pct in BONUS_TIERS:
        if days <= limit:
            return D(pct)
    return ZERO


def bonus_tolerance(cur: str) -> Decimal:
    return D("0.5") if cur == "USD" else D(1000)


def money_state(b: OrderBonus) -> dict:
    """Paid / rest of a Готов order (moneyState_): the site's «Полученная сумма»;
    «💰 Pul oldim» entries the site doesn't show yet lower the rest further."""
    info = order_info(b.order_ref)
    if info and info.order and info.paid is not None:
        rest = info.rest if info.rest is not None else max(ZERO, b.total - info.paid)
        if b.rest_base is not None:
            rest = min(rest, max(ZERO, b.rest_base - (b.got or ZERO)))
        return {"paid": max(ZERO, b.total - rest), "rest": rest, "src": "sayt"}
    paid = ZERO
    rate = usd_rate()
    for t in Operation.objects.filter(
        order_ref=b.order_ref,
        kind=OpKind.INCOME,
        is_deleted=False,
        category__code__in=[CAT_ADVANCE, CAT_REST],
    ):
        if b.currency != "USD":
            paid += t.amount
        else:
            paid += t.orig_amount if t.currency == "USD" else (t.amount / rate if rate else ZERO)
    paid = q2(paid)
    return {"paid": paid, "rest": max(ZERO, b.total - paid), "src": "bot"}


def bonus_start(info: OrderInfo, ready: date) -> tuple[OrderBonus, bool]:
    b, created = OrderBonus.objects.get_or_create(
        order_ref=info.ref,
        defaults=dict(
            order=info.order,
            client=info.client[:255],
            description=info.furniture[:255],
            phone=info.phone[:64],
            total=info.total,
            currency=info.currency,
            ready_date=ready,
            receiver=", ".join(m.name for m in duty_members("is_bonus_receiver"))[:255],
        ),
    )
    return b, created


def _lock_waiting_bonus(b: OrderBonus) -> OrderBonus:
    """Re-read under a lock: the scheduler (expiry) and a «Pul oldim» press can race."""
    locked = OrderBonus.objects.select_for_update().get(pk=b.pk)
    if locked.status != "waiting":
        raise ServiceConflict("Bu zakaz bo'yicha bonus allaqachon yopilgan.")
    return locked


@transaction.atomic
def bonus_finish(b: OrderBonus, how: str) -> OrderBonus:
    """bonusDone_: the client paid everything — fix the days, percent and bonus."""
    b = _lock_waiting_bonus(b)
    d = max(0, days_between(b.ready_date, today()))
    pct = bonus_percent(d)
    som = b.total * usd_rate() if b.currency == "USD" else b.total
    b.status, b.paid_date, b.days, b.percent = "done", today(), d, pct
    b.bonus = q2(round(som * pct / 100))
    b.rest = ZERO
    b.note = how[:255]
    b.save()
    return b


@transaction.atomic
def bonus_expire(b: OrderBonus, rest) -> OrderBonus:
    b = _lock_waiting_bonus(b)
    b.status = "expired"
    b.days = days_between(b.ready_date, today())
    b.percent, b.bonus, b.rest = ZERO, ZERO, rest
    b.note = "30 kundan o'tdi"
    b.save()
    return b


def bonus_collect(b: OrderBonus, collector: TelegramMember, m: dict, full: bool) -> dict:
    """«💰 Pul oldim»: the collector took (part of) the rest from the client. Books a
    kirim «Qoldiq» into the collector's wallet and recomputes the rest."""
    with transaction.atomic():
        b = OrderBonus.objects.select_for_update().get(pk=b.pk)
        if b.status != "waiting":
            raise ServiceConflict("Bu zakaz bo'yicha bonus allaqachon yopilgan.")
        before = money_state(b)
        if b.rest_base is None:
            b.rest_base, b.got = before["rest"], ZERO
        rate = usd_rate() or D(1)
        in_cur = (
            (m["orig"] if m["cur"] == "USD" else m["amount"] / rate)
            if b.currency == "USD"
            else m["amount"]
        )
        b.got = q2((b.got or ZERO) + in_cur)
        piece = f"{num(m['orig'])}$" if m["cur"] == "USD" else num(m["amount"])
        b.got_text = ((b.got_text + " + ") if b.got_text else "") + piece
        b.save()
        op = create_operation(
            internal=True,
            member=collector,
            author=collector,
            kind=OpKind.INCOME,
            amount=m["amount"],
            category_code=CAT_REST,
            currency=m["cur"],
            orig_amount=m.get("orig"),
            rate=m.get("rate"),
            order_ref=b.order_ref,
            comment="Pul oldim (mijozdan qoldiq)",
        )
        on_site = _add_to_order_paid(b.order_ref, m, full)
        after = money_state(b)
        b.rest = after["rest"]
        b.note = f"Olindi: {b.got_text}"
        b.save()
        done = full or after["rest"] <= bonus_tolerance(b.currency)
        if done:
            b = bonus_finish(
                b,
                ("To'liq oldi: " if full else "Qismlab oldi: ")
                + f"{collector.name} · {b.got_text}",
            )
    return {"bonus": b, "operation": op, "rest": after["rest"], "full": done, "on_site": on_site}


def _add_to_order_paid(ref: str, m: dict, full: bool = False) -> bool:
    """«Pul oldim» on a site order raises its «Полученная сумма» (Order.lost_money) by
    the collected money, in the order's currency — the rest on the site follows at once.
    False for manual orders (nothing on the site to update)."""
    from djmoney.money import Money

    if not str(ref).isdigit():
        return False
    order = Order.objects.select_for_update().filter(order_number=int(ref)).first()
    if not order:
        return False
    cur = str(order.price.currency) if order.price else ("USD" if m["cur"] == "USD" else "UZS")
    rate = usd_rate() or D(1)

    def in_cur(amount_uzs, orig, from_cur) -> Decimal:
        if cur == "USD":
            return D(orig) if from_cur == "USD" and orig is not None else D(amount_uzs) / rate
        return D(amount_uzs)

    if order.lost_money is not None:
        old_cur = str(order.lost_money.currency)
        old = D(order.lost_money.amount)
        paid = old if old_cur == cur else (old * rate if cur == "UZS" else old / rate)
        paid += in_cur(m["amount"], m.get("orig"), m["cur"])
    else:
        # no site figure yet: start from what money_state counted — every advance/rest
        # booked for this order in the bot, this collection included
        paid = sum(
            (
                in_cur(t.amount, t.orig_amount, t.currency)
                for t in Operation.objects.filter(
                    order_ref=str(ref),
                    kind=OpKind.INCOME,
                    is_deleted=False,
                    category__code__in=[CAT_ADVANCE, CAT_REST],
                )
            ),
            ZERO,
        )
    total = _order_money(order)[0] if order.price else ZERO
    if total:
        # «to'liq oldi» means nothing is owed; never show more paid than the price
        paid = total if full else min(paid, total)
    Order.objects.filter(pk=order.pk).update(lost_money=Money(q2(paid), cur))
    return True


def _order_cur(order: Order) -> str:
    """The currency the order's money is kept in (price, else the paid sum, else so'm)."""
    if order.price:
        return str(order.price.currency)
    if order.lost_money is not None:
        return str(order.lost_money.currency)
    return "UZS"


def _paid_in_order_cur(order: Order, rate: Decimal | None = None) -> Decimal:
    """What the client has paid, in the order's currency (Order.lost_money converted;
    with no site figure, the advances/rests booked for the ID)."""
    cur = _order_cur(order)
    rate = rate or usd_rate() or D(1)
    if order.lost_money is not None:
        old = D(order.lost_money.amount)
        if str(order.lost_money.currency) == cur:
            return q2(old)
        return q2(old * rate if cur == "UZS" else old / rate)
    ref = str(order.order_number or "")
    got = ZERO
    if ref:
        got = sum(
            (
                t.amount
                for t in Operation.objects.filter(
                    order_ref=ref,
                    kind=OpKind.INCOME,
                    is_deleted=False,
                    category__code__in=[CAT_ADVANCE, CAT_REST],
                )
            ),
            ZERO,
        )
    return q2(got / rate if cur == "USD" else got)


def _sub_from_order_paid(order: Order, m: dict, rate: Decimal | None = None) -> None:
    """Inverse of _add_to_order_paid: the refunded money lowers Order.lost_money, in the
    order's currency, never below 0. The caller holds the row lock."""
    from djmoney.money import Money

    cur = _order_cur(order)
    rate = rate or usd_rate() or D(1)
    if cur == "USD":
        if m["cur"] == "USD" and m.get("orig") is not None:
            sub = D(m["orig"])
        else:
            sub = D(m["amount"]) / rate
    else:
        sub = D(m["amount"])
    new = q2(max(ZERO, _paid_in_order_cur(order, rate) - sub))
    Order.objects.filter(pk=order.pk).update(lost_money=Money(new, cur))
    order.lost_money = Money(new, cur)


def client_refund_suggestion(order: Order, rate: Decimal | None = None) -> dict:
    """What the owner can give back to the client of an order he cancels: the prepayment
    minus what the order already cost (wallet expenses, warehouse issues, approved salary
    sheets, unpaid debt shares). Never below 0. All money in so'm except `paid`."""
    ref = str(order.order_number or "")
    cur = _order_cur(order)
    rate = rate or usd_rate() or D(1)
    paid = _paid_in_order_cur(order, rate)
    paid_uzs = q2(paid * rate if cur == "USD" else paid)
    st = order_stats(ref) if ref else {"spent": ZERO, "collected": ZERO, "cats": {}}
    spent = max(ZERO, st["spent"])
    return {
        "paid": paid,
        "currency": cur,
        "paid_uzs": paid_uzs,
        "collected": st["collected"],
        "spent": spent,
        "by_category": dict(st["cats"]),
        "debt_unpaid": st.get("debt", ZERO),
        "payroll": st.get("payroll", ZERO),
        "warehouse": st.get("warehouse", ZERO),
        "suggested": q2(max(ZERO, paid_uzs - spent)),
    }


def book_client_refund(
    order: Order,
    *,
    member: TelegramMember,
    m: dict,
    site_user: User | None = None,
    comment: str = "",
    rate: Decimal | None = None,
) -> Operation:
    """The client's money goes back: an expense of `member`'s wallet on the order's ID
    (category «Mijozga qaytarildi») and the order's paid sum goes down. Refused when the
    wallet holds less. Runs in the caller's transaction."""
    # the same lock withdraw_profit takes: a refund and a profit withdrawal out of one
    # wallet never both read the balance before either is booked
    FinanceCategory.objects.select_for_update().filter(code=CAT_PROFIT).first()
    have = balance(member)
    if m["amount"] > have:
        raise ServiceError(f"Hamyonda faqat {money(have)} bor.")
    ref = str(order.order_number or "")
    op = create_operation(
        internal=True,
        member=member,
        author=member,
        kind=OpKind.EXPENSE,
        amount=m["amount"],
        category_code=CAT_CLIENT_REFUND,
        currency=m["cur"],
        orig_amount=m.get("orig"),
        rate=m.get("rate"),
        order_ref=ref,
        comment=(comment or f"Buyurtma №{ref} bekor qilindi — mijozga qaytarildi")[:2000],
        source="site",
        site_user=site_user,
    )
    _sub_from_order_paid(order, m, rate)
    return op


# =================================================================== warranty / site entry / feedback
def warranty_ensure(ref: str, client: str, ready: date | None) -> WarrantyLetter:
    w, _ = WarrantyLetter.objects.get_or_create(
        order_ref=ref, defaults={"client": client[:255], "ready_date": ready}
    )
    return w


def warranty_give(ref: str, by_name: str) -> WarrantyLetter:
    ref = str(ref).lstrip("#").strip()
    info = order_info(ref)
    with transaction.atomic():
        w = WarrantyLetter.objects.select_for_update().filter(order_ref=ref).first()
        if not w and not info:
            raise ServiceError(f"{ref} zakazi topilmadi.")
        if w and w.given:
            raise ServiceConflict(
                f"{ref} · {w.client} — kafolat xati allaqachon berilgan ({ddmm(w.given_at)})."
            )
        if not w:
            w = WarrantyLetter(
                order_ref=ref, client=info.client[:255], ready_date=info.ready_date or today()
            )
        w.given, w.given_at, w.given_by = True, today(), by_name[:255]
        if info and not w.client:
            w.client = info.client[:255]
        try:
            w.save()
        except IntegrityError:  # two first-time presses at once
            raise ServiceConflict(f"{ref} — kafolat xati allaqachon berilgan.")
    return w


def site_entry_create(
    ref: str, client: str, sum_text: str, taken_by: str, rest_text: str
) -> SiteEntryTask:
    code = "sk" + format(int(now().timestamp() * 1000), "x")
    while SiteEntryTask.objects.filter(code=code).exists():
        code += "x"
    return SiteEntryTask.objects.create(
        code=code,
        date=today(),
        order_ref=ref,
        client=client[:255],
        sum_text=sum_text[:255],
        taken_by=taken_by[:255],
        rest_text=rest_text[:255],
    )


def site_entry_done(task: SiteEntryTask, by_name: str) -> SiteEntryTask:
    with transaction.atomic():
        task = SiteEntryTask.objects.select_for_update().get(pk=task.pk)
        if task.is_done:
            raise ServiceConflict("Bu allaqachon belgilangan.")
        task.is_done, task.done_at, task.done_by = True, today(), by_name[:255]
        task.save()
    return task


def feedback_schedule(info: OrderInfo, ready: date) -> ClientFeedback:
    fb, _ = ClientFeedback.objects.get_or_create(
        order_ref=info.ref,
        defaults={"client": info.client[:255], "phone": info.phone[:64], "ready_date": ready},
    )
    return fb


def feedback_receive(
    fb: ClientFeedback, by_name: str, text: str, file_id: str = "", url: str = ""
) -> ClientFeedback:
    fb.status, fb.received_date, fb.received_by = "received", today(), by_name[:255]
    fb.text = (text or "")[:2000]
    fb.screenshot_file_id = file_id or fb.screenshot_file_id
    fb.screenshot_url = url or fb.screenshot_url
    fb.save()
    return fb


# =================================================================== handover
def handover_pending():
    return list(
        Operation.objects.filter(
            kind=OpKind.INCOME,
            category__code=CAT_REST,
            comment__startswith="Pul oldim",
            is_deleted=False,
            handover="",
        )
        .select_related("member", "category", "author")
        .order_by("date", "number")
    )


def _lock_handover(op: Operation) -> Operation:
    op = Operation.objects.select_for_update().select_related("category").get(pk=op.pk)
    if not (
        op.kind == OpKind.INCOME
        and op.category.code == CAT_REST
        and op.comment.startswith("Pul oldim")
    ):
        raise ServiceError("Bu yozuv mijozdan olingan «Pul oldim» puli emas.")
    if op.is_deleted or op.handover:
        raise ServiceConflict(f"#{op.number} allaqachon belgilangan.")
    return op


def handover_accept(op: Operation, boss: TelegramMember) -> tuple[Operation, Operation]:
    """The collector handed the cash to the boss: transfer collector → boss."""
    if not boss.is_admin:
        raise ServiceForbidden("Pulni faqat rahbar qabul qiladi.")
    with transaction.atomic():
        op = _lock_handover(op)
        info = order_info(op.order_ref)
        com = (
            f"Rahbarga topshirdi: {op.order_ref}"
            + (f" · {info.client}" if info else "")
            + f" (#{op.number})"
        )
        pair = create_transfer(
            sender=op.member,
            receiver=boss,
            amount=op.amount,
            comment=com,
            author=boss,
            order_ref=op.order_ref,
            currency=op.currency,
            orig_amount=op.orig_amount,
            rate=op.rate,
        )
        op.handover = "accepted"
        op.save(update_fields=["handover", "updated_at"])
    return pair


def handover_drop(op: Operation, *, by_user=None, by_member=None) -> Operation:
    """The boss booked this money separately — delete the collector's row."""
    with transaction.atomic():
        op = _lock_handover(op)
        op.is_deleted, op.deleted_at, op.handover = True, now(), "deleted"
        op.save(update_fields=["is_deleted", "deleted_at", "handover", "updated_at"])
        log_change(
            op,
            "delete",
            by_user=by_user,
            by_member=by_member,
            changes={"handover": ["", "rahbar alohida kiritgan"]},
        )
    return op


# =================================================================== checks (🔍 Tekshiruv)
def checks() -> list[dict]:
    """checks_: problems an accountant should look at, worst first."""
    out: list[dict] = []

    def add(lv, title, detail, fix):
        out.append({"level": lv, "title": title, "detail": detail, "fix": fix})

    t0 = today()
    since = month_bounds(add_months(t0.strftime("%Y-%m"), -2))[0]
    recent = list(period_ops(since, None))
    bal = balances()
    st = staff()
    for u in st:
        b = bal.get(u.id, ZERO)
        if b < 0:
            add(
                "h",
                f"{u.name}: hamyon manfiy ({money(b)})",
                "Xodim berilgan puldan ko'proq xarajat yozgan.",
                "Kirim yozilmay qolgan bo'lishi mumkin — so'rang va «💸 Pul berish» orqali kiriting yoki xato chiqimni o'chiring.",
            )
    for ym in [t0.strftime("%Y-%m"), add_months(t0.strftime("%Y-%m"), -1)]:
        s, e = month_bounds(ym)
        sm = summary(s, e)
        if sm["expense"] > sm["income"] and sm["expense"] > 0:
            add(
                "h",
                f"{month_name(ym)}: xarajat daromaddan {money(sm['expense'] - sm['income'])} ko'p",
                f"Daromad {money(sm['income'])}, xarajat {money(sm['expense'])}.",
                "«🧾 Buyurtmalar»da mijoz qarzlarini ko'ring va undiring; eng katta xarajat turini «📊 Ma'lumot»da tekshiring.",
            )
    for t in recent:
        if t.kind == OpKind.EXPENSE and t.category.needs_order and not t.order_ref:
            add(
                "m",
                f"#{t.number} {t.member.name}: {t.category.name} buyurtmasiz",
                f"{ddmm(t.date)} · {money(t.amount)} · {t.comment}",
                "Qaysi mijoz uchun olinganini aniqlang — aks holda buyurtma foydasi noto'g'ri chiqadi.",
            )
    seen: dict[tuple, list] = {}
    for t in recent:
        if t.kind == OpKind.EXPENSE:
            seen.setdefault((t.member_id, t.date, t.amount, t.category_id), []).append(t)
    for g in seen.values():
        # equal legs of ONE debt on distinct order shares (a split debt paid with
        # «Hammasi») are not a double entry; anything else still is
        legs_of_one_debt = (
            len({t.debt_id for t in g}) == 1
            and g[0].debt_id is not None
            and all(t.debt_allocation_id for t in g)
            and len({t.debt_allocation_id for t in g}) == len(g)
        )
        if len(g) > 1 and not legs_of_one_debt:
            add(
                "m",
                f"{g[0].member.name}: bir xil yozuv {len(g)} marta",
                f"{ddmm(g[0].date)} · {money(g[0].amount)} · {g[0].category.name} · "
                + ", ".join(f"#{t.number}" for t in g),
                "Ikki marta kiritilgan bo'lsa, ortiqchasini o'chiring (/ochir raqam).",
            )
    warn = int(config.FIN_WARN_PERCENT or 80)
    refs = set(
        Operation.objects.filter(is_deleted=False)
        .exclude(order_ref="")
        .values_list("order_ref", flat=True)
    )
    from warehouse.services import allocation_refs

    refs |= allocation_refs()
    infos = order_infos(refs)
    stats = order_stats_bulk(refs)
    for ref in sorted(refs, key=lambda r: (not r.isdigit(), int(r) if r.isdigit() else 0, r)):
        info = infos.get(ref)
        if not info or not info.price_uzs:
            continue
        stt = stats.get(ref, {"spent": ZERO})
        pct = round(stt["spent"] * 100 / info.price_uzs)
        if stt["spent"] > info.price_uzs:
            add(
                "h",
                f"{ref} ({info.client}): xarajat shartnomadan oshdi",
                f"Shartnoma {money(info.price_uzs)}, sarflandi {money(stt['spent'])} ({pct}%)",
                "Xarajatlarni ko'rib chiqing; qo'shimcha ish bo'lsa mijoz bilan narxni qayta kelishing.",
            )
        elif pct >= warn and info.bucket == "jarayonda":
            add(
                "m",
                f"{ref} ({info.client}): byudjetning {pct}% sarflandi",
                f"Qoldi: {money(info.price_uzs - stt['spent'])}",
                "Qolgan ishlar shu summaga sig'ishini tekshiring.",
            )
    pm = add_months(t0.strftime("%Y-%m"), -1)
    pms, pme = month_bounds(pm)
    submitted = set(MonthReport.objects.filter(month=pm).values_list("member_id", flat=True))
    for u in st:
        b, last = bal.get(u.id, ZERO), last_day(u)
        if b > 0 and last and days_between(last, t0) >= 3:
            add(
                "l",
                f"{u.name}: {days_between(last, t0)} kundan beri yozuv yo'q",
                f"Qo'lida {money(b)} turibdi.",
                "Xarajatlarni kiritishni so'rang (👛 Hamyonlar → 🔔).",
            )
        if t0.day > 3 and u.id not in submitted and period_ops(pms, pme, u).exists():
            add(
                "m",
                f"{u.name}: {month_full(pm)} hisobi topshirilmagan",
                "Oylik hisob tasdiqlanmagan.",
                "Xodimga eslatma yuboring (👛 Hamyonlar → 🔔).",
            )
    no_com = [
        t
        for t in recent
        if t.kind == OpKind.EXPENSE
        and not t.comment.strip()
        and t.category.code in ("boshqa", "usluga")
    ]
    if no_com:
        add(
            "l",
            f"{len(no_com)} ta «Boshqa/Usluga» chiqim izohsiz",
            ", ".join(f"#{t.number}" for t in no_com[:8]),
            "Nimaga sarflanganini izohda yozish talab qilinsin.",
        )
    order = {"h": 0, "m": 1, "l": 2}
    return sorted(out, key=lambda x: order[x["level"]])


def fmt_order_money(info: OrderInfo, v) -> str:
    return f"{fmt_cur(v, info.currency)} {cur_name(info.currency)}"


# =================================================================== bot-facing rules
# Rules the Telegram bot used to hold inline (accounting/telegram/router.py); the bot
# now calls them through api/views/bot/finance.py. The site uses them too.
def touch_member_username(telegram_id, username: str) -> TelegramMember | None:
    """_sync_profile: keep the Telegram username fresh."""
    m = member_by_tg(telegram_id)
    username = username or ""
    if m and username != m.username:
        m.username = username[:255]
        m.save(update_fields=["username", "updated_at"])
    return m


def rename_member(member: TelegramMember, name: str) -> TelegramMember:
    name = (name or "").strip()[:255]
    if not name:
        raise ServiceError("Ism bo'sh bo'lishi mumkin emas.")
    member.name = name
    member.save(update_fields=["name", "updated_at"])
    return member


def set_usd_rate(rate) -> Decimal:
    """/kurs: 0 = use the Central Bank rate."""
    try:
        value = D(str(rate).replace(",", ".").replace(" ", ""))
    except Exception:  # noqa: BLE001 — Decimal parse errors
        raise ServiceError("Kursni raqam bilan yozing, masalan: 12050")
    if value < 0 or value > 1_000_000:
        raise ServiceError("Kurs 0 dan 1 000 000 gacha bo'lishi kerak.")
    config.FIN_USD_RATE = float(value)
    return value


def set_report_template(content: bytes) -> str:
    """/shablon: background picture of the payment sheet (report_card_png)."""
    if not content:
        raise ServiceError("Rasm bo'sh.")
    path = default_storage.save("finance/report_background.png", ContentFile(content))
    config.FIN_REPORT_TEMPLATE = path
    return path


def reset_report_template() -> None:
    config.FIN_REPORT_TEMPLATE = ""


def duty_recipients(duty: str) -> tuple[list[TelegramMember], bool]:
    """Who holds `duty`; if nobody does, the admins and fallback=True (notifyTo_)."""
    members = duty_members(duty)
    if members:
        return members, False
    return admins(), True


def boss_hand_out(inc: Operation, giver: TelegramMember | None) -> Operation | None:
    """«Rahbardan» money leaves the giver's own wallet: a paired chiqim («O'tkazma», so it
    is never a company expense) — the boss's balance goes down by what he handed out.
    Deleting/editing either side follows the pair (delete_operation, update_operation)."""
    if (
        not giver
        or not giver.is_admin
        or not giver.has_wallet
        or giver.pk == inc.member_id
        or inc.kind != OpKind.INCOME
        or inc.category.code != CAT_FROM_BOSS
    ):
        return None
    out = create_operation(
        internal=True,
        member=giver,
        author=giver,
        kind=OpKind.EXPENSE,
        amount=inc.amount,
        category_code=CAT_TRANSFER,
        comment=f"👔 {inc.member.name}ga berildi (#{inc.number})",
        worker=inc.member.name,
        currency=inc.currency,
        orig_amount=inc.orig_amount,
        rate=inc.rate,
        source=inc.source,
        site_user=inc.site_user,
        on_date=inc.date,
        at_time=inc.time,
    )
    inc.pair = out
    inc.save(update_fields=["pair"])
    return out


def create_operation_as(actor: TelegramMember, target: TelegramMember, **fields) -> Operation:
    """The bot's booking rule: only active, non-task-only members book money, and only
    admins book into somebody else's wallet. `actor_admin` always comes from the actor."""
    if not actor.is_active_member or actor.is_task_only:
        raise ServiceForbidden("Siz kirim-chiqim kirita olmaysiz.")
    if target.pk != actor.pk and not actor.is_admin:
        raise ServiceForbidden("Faqat o'z hamyoningizga yozishingiz mumkin.")
    if not target.is_active_member:
        raise ServiceError("Xodim topilmadi.")
    if not target.has_wallet:  # a walletless boss / task-only member: nowhere to book
        raise ServiceError(
            "Sizning hamyoningiz yo'q."
            if target.pk == actor.pk
            else f"{target.name}ning hamyoni yo'q."
        )
    for spoofable in ("actor_admin", "author", "member", "internal"):
        fields.pop(spoofable, None)
    if fields.get("category_code") == CAT_SALARY and not actor.is_admin:
        fields["pay_type"] = "Avans"  # only the boss chooses avans / oylik
    if fields.get("currency") == "USD":  # the amount is orig * rate, never what the client says
        rate = usd_rate()  # the server's rate, never the client's
        if not fields.get("orig_amount") or not rate:
            raise ServiceError("Dollar summasi va kursi kerak.")
        fields["rate"] = rate
        fields["amount"] = q2(round(D(fields["orig_amount"]) * rate))
    with transaction.atomic():
        op = create_operation(member=target, author=actor, actor_admin=actor.is_admin, **fields)
        boss_hand_out(op, actor)
    return op


def attach_receipt(op: Operation, file_id: str, actor: TelegramMember) -> Operation:
    """Receipt photo on an existing entry: the author or an admin."""
    if op.is_deleted:
        raise ServiceError("O'chirilgan amalga chek qo'shib bo'lmaydi.")
    if not (actor.is_admin or (actor.is_active_member and op.author_id == actor.pk)):
        raise ServiceForbidden("Bu amalga chek qo'sha olmaysiz.")
    if not file_id:
        raise ServiceError("Chek rasmi yuborilmadi.")
    op.receipt_file_id = file_id
    op.save(update_fields=["receipt_file_id", "updated_at"])
    return op


def delete_operation_as(actor: TelegramMember, number: int) -> list[Operation]:
    op = (
        Operation.objects.select_related("member", "category", "author")
        .filter(number=number)
        .first()
    )
    if not op:
        raise ServiceError(f"#{number} amal topilmadi.")
    if not can_delete(actor, op):
        raise ServiceForbidden(
            "Bu amalni o'chira olmaysiz (sizniki emas yoki 2 kundan eski — rahbarga murojaat qiling)."
        )
    return delete_operation(op, by_member=actor)


def request_money(member: TelegramMember, amount_text: str, reason: str = "") -> MoneyRequest:
    """«Rahbardan pul so'rash»: parse the amount and open a request."""
    if not member.has_wallet:
        raise ServiceForbidden("Pul so'rash faqat hamyoni bor xodimlar uchun.")
    return create_request(member, money_in(amount_text), reason)


def request_amount(req: MoneyRequest, amount_text: str | None = None) -> dict:
    """The money a «give» books: what the boss typed, else the requested amount."""
    text = str(amount_text or "").strip()
    if text:
        return money_in(text)
    if req.currency == "USD":
        return money_in(f"{req.orig_amount}$")
    return {"amount": req.amount, "cur": "UZS", "orig": None, "rate": None}


def set_request_messages(req: MoneyRequest, messages) -> MoneyRequest:
    """Remember the admins' message ids so the answer can edit them."""
    try:
        clean = [[int(c), int(m)] for c, m in (messages or [])]
    except (TypeError, ValueError):
        raise ServiceError("Xabar identifikatorlari noto'g'ri.")
    req.admin_messages = clean
    req.save(update_fields=["admin_messages"])
    return req


def month_report_target(member: TelegramMember) -> str:
    """Which month «Oylik hisob» offers: the one to report, or the current month when
    last month is already submitted."""
    ym = month_for_report()
    cur = today().strftime("%Y-%m")
    if ym != cur and MonthReport.objects.filter(member=member, month=ym).exists():
        ym = cur
    return ym


def wallets_overview() -> dict:
    """«Hamyonlar»: every wallet with balance, last entry day, report flag and the
    month's spending, plus pending join requests. (Per-member queries on purpose:
    a dozen wallets.)"""
    ym = today().strftime("%Y-%m")
    s, e = month_bounds(ym)
    rep_month = month_for_report()
    bal = balances()
    reported = set(MonthReport.objects.filter(month=rep_month).values_list("member_id", flat=True))
    rows, total = [], ZERO
    for u in wallets():
        bv = bal.get(u.id, ZERO)
        if u.role == TelegramRole.STAFF:
            total += bv
        spent = sum((t.amount for t in period_ops(s, e, u) if t.kind == OpKind.EXPENSE), ZERO)
        rows.append(
            {
                "member": u,
                "balance": bv,
                "last_day": last_day(u),
                "reported": u.id in reported,
                "month_spent": spent,
            }
        )
    pending = list(TelegramMember.objects.filter(role=TelegramRole.PENDING).select_related("user"))
    return {"report_month": rep_month, "rows": rows, "pending": pending, "staff_total": total}


def set_manual_price(ref: str, price_text: str) -> ManualOrder:
    """Change the contract price of a hand-made order."""
    mo = ManualOrder.objects.filter(ref__iexact=str(ref).strip()).first()
    if not mo:
        raise ServiceError("Bu qo'lda kiritilgan buyurtma emas.")
    mo.price = money_in(price_text)["amount"]
    mo.save(update_fields=["price"])
    return mo


def toggle_manual_order(ref: str) -> ManualOrder:
    """Close / reopen a hand-made order."""
    mo = ManualOrder.objects.filter(ref__iexact=str(ref).strip()).first()
    if not mo:
        raise ServiceError("Bu qo'lda kiritilgan buyurtma emas.")
    mo.is_closed = not mo.is_closed
    mo.closed = today() if mo.is_closed else None
    mo.save(update_fields=["is_closed", "closed"])
    return mo


def bonus_collect_flow(
    ref: str, collector: TelegramMember, amount_text: str, full: bool = False
) -> dict:
    """«Pul oldim» end to end: parse the amount, book the money, update the bonus and
    open the «Saytga kiritish» task - one transaction."""
    with transaction.atomic():
        bn = OrderBonus.objects.filter(order_ref=str(ref), status="waiting").first()
        if not bn:
            raise ServiceConflict("Bu zakaz bo'yicha bonus allaqachon yopilgan.")
        m = money_in(amount_text)
        res = bonus_collect(bn, collector, m, full)
        bn = res["bonus"]
        cur = bn.currency
        rest_text = "0" if res["full"] else f"{fmt_cur(res['rest'], cur)} {cur_name(cur)}"
        sum_text = money_text(m)
        task = site_entry_create(bn.order_ref, bn.client, sum_text, collector.name, rest_text)
        if res["on_site"]:
            # the site's «Полученная сумма» is already updated: nothing to enter by hand
            task.is_done, task.done_at, task.done_by = True, today(), "Avtomatik"
            task.save(update_fields=["is_done", "done_at", "done_by"])
    return {**res, "task": task, "sum_text": sum_text, "rest_text": rest_text}


def bonus_close(ref: str, who: str) -> OrderBonus:
    """«Zakazni yopish»: only when the client owes nothing."""
    bn = OrderBonus.objects.filter(order_ref=str(ref), status="waiting").first()
    if not bn:
        raise ServiceConflict(
            f"{ref} zakazi bo'yicha bonus allaqachon yopilgan (yoki 30 kundan o'tgan)."
        )
    ms = money_state(bn)
    if ms["rest"] > bonus_tolerance(bn.currency):
        raise ServiceError(
            f"Qoldiq hali {fmt_cur(ms['rest'], bn.currency)} {cur_name(bn.currency)} — zakazni "
            "faqat qoldiq 0 bo'lganda yopish mumkin. Olgan pulingizni «Pul oldim» orqali kiriting."
        )
    return bonus_finish(bn, f"Yopdi: {who}" + (f" · olingan: {bn.got_text}" if bn.got_text else ""))


FEEDBACK_EXT = {"jpg", "jpeg", "png", "webp", "gif"}


def receive_feedback_photo(
    ref: str,
    by_name: str,
    caption: str,
    file_id: str,
    content: bytes | None,
    ext: str = "jpg",
) -> ClientFeedback:
    """«Fikr oldim»: the screenshot of the client's feedback (bot), or «✅ Fikr olindi»
    on the site where the picture is optional (feedback taken by phone). Creates the
    feedback row when the order never got one, stores the picture and marks it
    received."""
    import re

    ext = (ext or "").lower().lstrip(".")
    if ext not in FEEDBACK_EXT:
        ext = "jpg"

    ref = str(ref).strip().lstrip("#")
    with transaction.atomic():
        fb = ClientFeedback.objects.select_for_update().filter(order_ref=ref).first()
        if fb is None:
            info = order_info(ref)
            fb = ClientFeedback.objects.create(
                order_ref=ref, client=(info.client if info else "")[:255], status="asked"
            )
        if fb.status == "received":
            raise ServiceConflict(f"{ref} — fikr allaqachon olingan.")
        url = ""
        if content:
            path = default_storage.save(
                f"finance/feedback/{re.sub(r'[^0-9A-Za-z_-]', '_', fb.order_ref)}.{ext}",
                ContentFile(content),
            )
            url = default_storage.url(path)
        return feedback_receive(fb, by_name, (caption or "").strip(), file_id, url)


def unpaid_ready_orders(search: str = "") -> list[dict]:
    """«Kutilmoqda»: every «Готов» site order whose rest is not collected yet — with or
    without bonus tracking (orders that became Готов before FIN_BONUS_SINCE have no
    OrderBonus row). A bonus marked «Olindi» counts as collected (the site may lag,
    that is the «Saytga kiritish» task); a waiting bonus also counts the «💰 Pul oldim»
    entries the site doesn't show yet (like money_state). Newest Готов first."""
    orders = list(
        _site_orders_qs().filter(status=OrderStatus.DONE, price__isnull=False, price__gt=0)
    )
    bonuses = {
        b.order_ref: b
        for b in OrderBonus.objects.filter(order_ref__in=[str(o.order_number) for o in orders])
    }
    rows = []
    for o in orders:
        ref = str(o.order_number)
        bn = bonuses.get(ref)
        if bn is not None and bn.status == "done":
            continue
        total, cur, paid = _order_money(o)
        if not total:
            continue
        rest = max(ZERO, total - (paid or ZERO))
        if bn is not None and bn.status == "waiting" and bn.rest_base is not None:
            rest = min(rest, max(ZERO, bn.rest_base - (bn.got or ZERO)))
        if rest <= bonus_tolerance(cur):
            continue
        rows.append((o, bn, total, cur, rest))
    q = (search or "").strip().lower()
    if q:
        rows = [
            r
            for r in rows
            if q in str(r[0].order_number)
            or (r[0].client and q in (r[0].client.fio or "").lower())
            or (r[0].client and q in str(r[0].client.phone or ""))
        ]
    done = _done_dates([o.id for o, bn, *_ in rows if bn is None])
    out = []
    for o, bn, total, cur, rest in rows:
        ready = bn.ready_date if bn is not None else (done.get(o.id) or o.end_date)
        client = o.client
        out.append(
            {
                "order_id": o.id,
                "order_ref": str(o.order_number),
                "client": (client.fio if client else "") or f"Mijoz #{o.order_number}",
                "phone": str(client.phone) if client and client.phone else "",
                "total": total,
                "currency": cur,
                "rest": rest,
                "ready_date": ready,
                "days": days_between(ready, today()) if ready else None,
                "bonus_id": bn.pk if bn is not None else None,
                "bonus_status": bn.status if bn is not None else None,
                "bonus_status_label": bn.get_status_display() if bn is not None else None,
            }
        )
    out.sort(key=lambda r: (r["ready_date"] or date.min, r["order_ref"]), reverse=True)
    return out


# =================================================================== order advance («Avans tasdiqlash»)
def advance_text(amount, cur: str) -> str:
    return f"{fmt_cur(D(amount), cur)} {cur_name(cur)}"


def advance_open(
    order: Order, amount, currency: str, by_user: User | None = None, extra: bool = False
):
    """An advance the manager entered — at order creation, or later (`extra`, «Avans
    qo'shish» on the order page: every new payment of the client goes the same way). It
    waits for the boss (Telegram card + «Avans tasdiqlash» on the site) and reaches the
    order's «Полученная сумма» only once he confirms; the order's total never changes.
    None when there is no advance."""
    amount = q2(D(amount or 0))
    if amount <= 0:
        return None
    adv = OrderAdvance.objects.create(
        order=order, amount=amount, currency=str(currency or "UZS"), created_by=by_user
    )
    from . import events as E

    E.advance_requested(adv, extra=extra)
    return adv


def advance_add(order: Order, amount, currency: str, by_user: User) -> OrderAdvance:
    """«Avans qo'shish»: one more payment of the client on an existing order."""
    from order.constants import OrderStatus

    if order.status == OrderStatus.CANCELLED:
        raise ServiceError("Buyurtma bekor qilingan")
    if str(currency or "UZS") not in ("UZS", "USD"):
        raise ServiceError("Valyuta noto'g'ri", "amount")
    if q2(D(amount or 0)) <= 0:
        raise ServiceError("Avans summasini kiriting", "amount")
    return advance_open(order, amount, currency, by_user=by_user, extra=True)


def advance_accept(
    adv: OrderAdvance, boss: TelegramMember, amount_text: str | None = None, by_user=None
) -> OrderAdvance:
    """The boss got the money: kirim «Avans» into his cash for this order and the
    order's «Полученная сумма» goes up. amount_text: he got another amount."""
    if not boss or not boss.is_admin:
        raise ServiceForbidden("Avansni faqat rahbar tasdiqlaydi.")
    if not boss.has_wallet:
        raise ServiceError("Rahbar kassasi (hamyoni) yo'q.")
    with transaction.atomic():
        adv = OrderAdvance.objects.select_for_update().select_related("order").get(pk=adv.pk)
        if adv.status != "pending":
            raise ServiceConflict("Bu avansga allaqachon javob berilgan.")
        if amount_text:
            m = money_in(amount_text)
        elif adv.currency == "USD":
            rate = usd_rate()
            if not rate:
                raise ServiceError("Dollar kursi topilmadi — «Boshqa summa» bilan so'mda yozing.")
            m = {
                "amount": q2(round(adv.amount * rate)),
                "cur": "USD",
                "orig": adv.amount,
                "rate": rate,
            }
        else:
            m = {"amount": adv.amount, "cur": "UZS", "orig": None, "rate": None}
        ref = str(adv.order.order_number or "")
        op = create_operation(
            internal=True,
            member=boss,
            author=boss,
            kind=OpKind.INCOME,
            amount=m["amount"],
            category_code=CAT_ADVANCE,
            currency=m["cur"],
            orig_amount=m.get("orig"),
            rate=m.get("rate"),
            order_ref=ref,
            comment=f"Buyurtma №{ref} avansi (rahbar tasdiqladi)",
            source="site" if by_user else "bot",
            site_user=by_user,
        )
        if ref:
            _add_to_order_paid(ref, m)
        adv.status = "accepted"
        adv.answered_by = boss
        adv.answered_at = now()
        adv.operation = op
        adv.got_text = money_text(m)[:64] if amount_text else ""
        adv.save()
    return adv


def advance_reject(adv: OrderAdvance, boss: TelegramMember) -> OrderAdvance:
    """The money did not come: nothing is booked, the order's paid sum stays."""
    if not boss or not boss.is_admin:
        raise ServiceForbidden("Avansni faqat rahbar tasdiqlaydi.")
    with transaction.atomic():
        adv = OrderAdvance.objects.select_for_update().get(pk=adv.pk)
        if adv.status != "pending":
            raise ServiceConflict("Bu avansga allaqachon javob berilgan.")
        adv.status, adv.answered_by, adv.answered_at = "rejected", boss, now()
        adv.save(update_fields=["status", "answered_by", "answered_at"])
    return adv


# =================================================================== debts («Qarzlar»)
DEBT_SKIP_CATS = {CAT_SALARY, CAT_FUEL}


def _check_debt_category(cat: FinanceCategory | None, actor_admin: bool):
    if (
        not cat
        or not cat.is_active
        or cat.kind != CategoryKind.EXPENSE
        or cat.no_order
        or cat.excluded
        or cat.code in DEBT_SKIP_CATS
    ):
        raise ServiceError("Bu kategoriya qarz uchun emas.")
    if cat.admin_only and not actor_admin:
        raise ServiceError("Bu kategoriyani faqat rahbar yoza oladi.")


def debt_paid(debt: Debt) -> Decimal:
    """Live payments, in the debt's currency."""
    field_name = "orig_amount" if debt.currency == "USD" else "amount"
    total = debt.payments.filter(is_deleted=False).aggregate(s=Sum(field_name))["s"]
    return D(total)


def debt_numbers(debt: Debt, paid=None) -> dict:
    """{total, paid, remaining, days}: money in the debt's currency; days = how long it
    was (is) open."""
    total = D(debt.total_cur)
    paid = debt_paid(debt) if paid is None else D(paid)
    end = debt.closed_at if debt.status == "closed" and debt.closed_at else today()
    return {
        "total": total,
        "paid": paid,
        "remaining": max(total - paid, ZERO),
        "days": max((end - debt.date).days, 0),
    }


def debts_qs(status: str = "open", owner: TelegramMember | None = None):
    """Live debts with paid_uzs / paid_usd annotated (no N+1 on the paid sum).

    owner: owner's rule — a staff member sees (and pays) only the debts he wrote
    himself; None = everything (the boss / finance admins).

    Never join `allocations` in a filter on this queryset: it would multiply the Sum()
    annotations. Filter on an order with `debts_with_order()` (an Exists)."""
    live = Q(payments__is_deleted=False)
    qs = (
        Debt.objects.filter(is_deleted=False)
        .select_related("category", "created_by", "site_user")
        .prefetch_related("allocations")
        .annotate(
            paid_uzs=Sum("payments__amount", filter=live),
            paid_usd=Sum("payments__orig_amount", filter=live),
        )
    )
    if status in ("open", "closed"):
        qs = qs.filter(status=status)
    if owner is not None:
        qs = qs.filter(created_by=owner)
    return qs


def debt_paid_annotated(debt: Debt) -> Decimal:
    """The paid sum from debts_qs()'s annotation (falls back to a query)."""
    if hasattr(debt, "paid_uzs"):
        v = debt.paid_usd if debt.currency == "USD" else debt.paid_uzs
        return D(v)
    return debt_paid(debt)


def debt_stats(owner: TelegramMember | None = None) -> dict:
    """{open_count, open_uzs, open_usd}: what is still owed across open debts."""
    out = {"open_count": 0, "open_uzs": ZERO, "open_usd": ZERO}
    for d in debts_qs("open", owner).prefetch_related(None):
        rem = debt_numbers(d, debt_paid_annotated(d))["remaining"]
        out["open_count"] += 1
        out["open_usd" if d.currency == "USD" else "open_uzs"] += rem
    return out


def _debt_text(value: str, limit: int, label: str) -> str:
    value = " ".join(str(value or "").split())
    if not value:
        raise ServiceError(f"{label} yozilmagan.")
    return value[:limit]


def _debt_date(on_date: date | None) -> date:
    on_date = on_date or today()
    if on_date > today():
        raise ServiceError("Sana kelajakda bo'lishi mumkin emas.")
    return on_date


def _debt_money(
    currency: str, amount, orig_amount
) -> tuple[Decimal, Decimal | None, Decimal | None]:
    """(so'm amount, orig, rate) from the entered sum; USD uses the server rate."""
    if currency == "USD":
        rate = usd_rate()
        if not rate:
            raise ServiceError("Dollar kursi topilmadi.")
        orig = q2(orig_amount or 0)
        if orig <= 0:
            raise ServiceError("Summa 0 dan katta bo'lishi kerak.")
        return q2(round(orig * rate)), orig, D(rate)
    amount = q2(amount or 0)
    if amount <= 0:
        raise ServiceError("Summa 0 dan katta bo'lishi kerak.")
    return amount, None, None


MAX_DEBT_ALLOCATIONS = 20


def debt_order_q(ref: str, *, contains: bool = False) -> Q:
    """The debt is on order `ref`: through its own (first-allocation) `order_ref`, which
    also finds old debts without allocation rows, or through ANY allocation row (an
    Exists, never a join: a join would multiply the paid Sum() annotations of
    debts_qs(); the OR keeps a debt listed once)."""
    lookup = {"order_ref__icontains": ref} if contains else {"order_ref": ref}
    return Q(**lookup) | Q(Exists(DebtAllocation.objects.filter(debt=OuterRef("pk"), **lookup)))


def debts_with_order(qs, ref: str, *, contains: bool = False):
    return qs.filter(debt_order_q(ref, contains=contains))


def _alloc_amount(value) -> Decimal:
    if value is None or isinstance(value, (bool, list, dict)) or str(value).strip() == "":
        raise ServiceError("Ulush summasi noto'g'ri.", "allocations")
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ServiceError("Ulush summasi noto'g'ri.", "allocations")
    if not d.is_finite() or d <= 0 or d >= Decimal(10) ** 13:
        raise ServiceError("Ulush summasi 0 dan katta bo'lishi kerak.", "allocations")
    return q2(d)


def _clean_debt_allocations(raw, total, currency: str) -> list[dict]:
    """[{ref, order, amount}] from the entered shares. Malformed input is always a
    ServiceError(field="allocations") (the bot view has no serializer in front)."""
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ServiceError("Kamida bitta buyurtma kerak.", "allocations")
    if len(raw) > MAX_DEBT_ALLOCATIONS:
        raise ServiceError(
            f"Bir qarz ko'pi bilan {MAX_DEBT_ALLOCATIONS} ta buyurtmaga bo'linadi.", "allocations"
        )
    seen: set[str] = set()
    out: list[dict] = []
    for row in raw:
        if not isinstance(row, dict):
            raise ServiceError("Ulush qatori noto'g'ri.", "allocations")
        ref = row.get("ref")
        if ref is None or isinstance(ref, (bool, list, dict)) or not str(ref).strip():
            raise ServiceError("Buyurtma ID yozilmagan.", "allocations")
        ref = str(ref).strip()
        if len(ref) > 32:
            raise ServiceError(f"Buyurtma topilmadi: {ref[:32]}", "allocations")
        info = order_info(ref)
        if info is None:
            raise ServiceError(f"Buyurtma topilmadi: {ref}", "allocations")
        canonical, order = _resolve_order(info.ref)
        if canonical in seen:
            raise ServiceError(f"{canonical} buyurtmasi ikki marta yozilgan.", "allocations")
        seen.add(canonical)
        out.append({"ref": canonical, "order": order, "amount": _alloc_amount(row.get("amount"))})
    total = q2(total)
    if sum((r["amount"] for r in out), ZERO) != total:
        raise ServiceError(
            f"Ulushlar yig'indisi qarz summasiga ({fmt_cur(total, currency)}) teng bo'lishi kerak.",
            "allocations",
        )
    return out


def _debt_total_in(currency: str, so_m, orig):
    return orig if currency == "USD" and orig is not None else so_m


def _sync_allocations(debt: Debt, rows: list[dict]) -> None:
    """Make the debt's allocation rows equal `rows` (keeps rows whose ref is unchanged so
    their payments stay linked) and mirror the first row onto Debt.order_ref / order."""
    existing = {a.order_ref: a for a in debt.allocations.all()}
    keep = set()
    for r in rows:
        a = existing.get(r["ref"])
        if a:
            if a.amount != r["amount"] or a.order_id != (r["order"].pk if r["order"] else None):
                a.amount, a.order = r["amount"], r["order"]
                a.save(update_fields=["amount", "order"])
            keep.add(a.pk)
        else:
            a = DebtAllocation.objects.create(
                debt=debt, order=r["order"], order_ref=r["ref"], amount=r["amount"]
            )
            keep.add(a.pk)
    debt.allocations.exclude(pk__in=keep).delete()
    first = debt.allocations.order_by("id").first()
    debt.order_ref, debt.order = (first.order_ref, first.order) if first else ("", None)
    debt.save(update_fields=["order_ref", "order", "updated_at"])


def _debt_allocations(debt: Debt) -> list[DebtAllocation]:
    """The debt's allocations in row order; a debt written before the split feature
    (no rows yet) gets its single row on first use. A debt with a non-positive sum can't
    have one (amount > 0): it has no rows and nothing is payable on it."""
    allocs = list(debt.allocations.all())
    if not allocs and D(debt.total_cur) > 0:
        allocs = [
            DebtAllocation.objects.create(
                debt=debt,
                order=debt.order,
                order_ref=debt.order_ref,
                amount=debt.total_cur,
            )
        ]
    return allocs


def debt_allocation_paid(debt: Debt) -> dict:
    """{allocation_id (or None): live paid sum in the debt's currency}."""
    field_name = "orig_amount" if debt.currency == "USD" else "amount"
    rows = (
        debt.payments.filter(is_deleted=False)
        .order_by()
        .values("debt_allocation_id")
        .annotate(s=Sum(field_name))
    )
    return {r["debt_allocation_id"]: D(r["s"]) for r in rows}


def create_debt(
    *,
    creditor: str,
    item: str,
    category_code: str,
    order_ref: str = "",
    allocations=None,
    currency: str = "UZS",
    amount=None,
    orig_amount=None,
    on_date: date | None = None,
    comment: str = "",
    created_by: TelegramMember | None = None,
    site_user: User | None = None,
    source: str = "bot",
    actor_admin: bool = False,
) -> Debt:
    """A new debt (something taken on credit for a client's order, or split over several
    orders: `allocations=[{ref, amount}]`, shares in the debt's currency summing to the
    total). Exactly one of `order_ref` / `allocations`. Books no money."""
    creditor = _debt_text(creditor, 255, "Kimdan olinganini yozing")
    item = _debt_text(item, 500, "Nima olinganini yozing")
    on_date = _debt_date(on_date)
    if currency not in ("UZS", "USD"):
        raise ServiceError("Noto'g'ri valyuta.")
    cat = category(category_code)
    _check_debt_category(cat, actor_admin)
    has_ref = bool(str(order_ref or "").strip())
    if allocations is not None and has_ref:
        raise ServiceError("order_ref yoki allocations — ikkalasi birga emas.", "allocations")
    so_m, orig, rate = _debt_money(currency, amount, orig_amount)
    total = _debt_total_in(currency, so_m, orig)
    if allocations is None:
        info = order_info(order_ref)
        if info is None:
            raise ServiceError("Buyurtma topilmadi.", "order_ref")
        ref, order = _resolve_order(info.ref)
        rows = [{"ref": ref, "order": order, "amount": q2(total)}]
    else:
        rows = _clean_debt_allocations(allocations, total, currency)
    for _ in range(5):
        try:
            with transaction.atomic():
                debt = Debt.objects.create(
                    number=_next_number(Debt),
                    date=on_date,
                    creditor=creditor,
                    item=item,
                    amount=so_m,
                    currency=currency,
                    orig_amount=orig,
                    rate=rate,
                    category=cat,
                    order=rows[0]["order"],
                    order_ref=rows[0]["ref"],
                    comment=(comment or "")[:2000],
                    created_by=created_by,
                    site_user=site_user,
                    source=source,
                )
                for r in rows:
                    DebtAllocation.objects.create(
                        debt=debt, order=r["order"], order_ref=r["ref"], amount=r["amount"]
                    )
                return debt
        except IntegrityError:
            continue
    raise ServiceError("Qarzni saqlab bo'lmadi, qayta urinib ko'ring.")


def refresh_debt(debt_id: int) -> Debt:
    """Recompute status / closed_at from the live payments. Raises (rolling the caller's
    transaction back) if the payments exceed the debt, a live payment is not tied to an
    order's share any more, or an order's share is overpaid."""
    with transaction.atomic():
        debt = Debt.objects.select_for_update().get(pk=debt_id)
        if debt.is_deleted:
            raise ServiceError("Qarz o'chirilgan — avval qarzni tiklang.")
        paid = debt_paid(debt)
        total = D(debt.total_cur)
        if paid > total:
            raise ServiceError("To'lovlar qarz summasidan oshib ketadi.")
        allocs = list(debt.allocations.all())
        if allocs:
            by_alloc = debt_allocation_paid(debt)
            if by_alloc.get(None):
                raise ServiceError(
                    "To'lov buyurtma ulushiga bog'lanmagan (ulush o'chirilgan) — "
                    "tiklab bo'lmaydi."
                )
            for a in allocs:
                if by_alloc.get(a.pk, ZERO) > a.amount:
                    raise ServiceError(
                        f"{a.order_ref} buyurtma ulushidan ({fmt_cur(a.amount, debt.currency)}) "
                        "ko'p to'lab bo'lmaydi."
                    )
        if paid >= total:
            last = debt.payments.filter(is_deleted=False).aggregate(m=Max("date"))["m"]
            debt.status, debt.closed_at = "closed", last or today()
        else:
            debt.status, debt.closed_at = "open", None
        debt.save(update_fields=["status", "closed_at", "updated_at"])
    return debt


def _allocation_id(value) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool) or not str(value).strip().isdigit():
        raise ServiceError("Buyurtma ulushi noto'g'ri.", "allocation")
    return int(str(value).strip())


def pay_debt_legs(
    debt: Debt,
    *,
    payer: TelegramMember,
    allocation=None,
    amount=None,
    on_date: date | None = None,
    author: TelegramMember | None = None,
    site_user: User | None = None,
    source: str = "bot",
    actor_admin: bool = False,
) -> tuple[Debt, list[Operation]]:
    """Payments of a debt: every payment is one expense in the payer's wallet, in the
    debt's category and on ONE order's share (DebtAllocation). `amount` is in the debt's
    currency, None = the whole remainder (of the chosen share, or of the debt).

    Split debt (more than one order): `allocation` + amount = that share partly;
    `allocation` alone = its whole remainder; neither = the whole debt remainder, one
    operation per unpaid share (atomic); amount without `allocation` = refused (the payer
    must choose the order). A single-order debt behaves as it always did."""
    alloc_id = _allocation_id(allocation)
    with transaction.atomic():
        debt = Debt.objects.select_for_update().select_related("category").get(pk=debt.pk)
        if debt.is_deleted:
            raise ServiceError("Qarz topilmadi.")
        if debt.status == "closed":
            raise ServiceConflict("Qarz allaqachon to'langan.")
        if not payer.has_wallet:
            raise ServiceError("Sizning hamyoningiz yo'q.")
        allocs = _debt_allocations(debt)
        if not allocs:
            raise ServiceError("Summa 0 dan katta bo'lishi kerak.")
        split = len(allocs) > 1
        paid_by = debt_allocation_paid(debt)
        rem_by = {a.pk: max(a.amount - paid_by.get(a.pk, ZERO), ZERO) for a in allocs}
        rem = debt_numbers(debt)["remaining"]
        if sum(rem_by.values(), ZERO) != rem:
            raise ServiceError("Qarz to'lovlari buyurtma ulushlariga mos kelmaydi.")
        # such a payment would leave the wallet without reaching the client's expenses
        if debt.category.no_order:
            raise ServiceError("Bu kategoriya endi buyurtmasiz — qarzni to'lab bo'lmaydi.")
        chosen = None
        if alloc_id is not None:
            chosen = next((a for a in allocs if a.pk == alloc_id), None)
            if chosen is None:
                raise ServiceError("Bu buyurtma bu qarzga tegishli emas.", "allocation")
            if rem_by[chosen.pk] <= 0:
                raise ServiceError(f"{chosen.order_ref} ulushi allaqachon to'langan.", "allocation")
        if amount is not None and q2(amount) <= 0:
            raise ServiceError("Summa 0 dan katta bo'lishi kerak.")
        if split and chosen is None:
            if amount is not None:
                raise ServiceError("Buyurtmani tanlang.", "allocation")
            plan = [(a, rem_by[a.pk]) for a in allocs if rem_by[a.pk] > 0]
        else:
            target = chosen or allocs[0]
            limit = rem_by[target.pk] if split else rem
            amt = limit if amount is None else q2(amount)
            if amt > limit:
                raise ServiceError(
                    f"Qoldiqdan ({fmt_cur(limit, debt.currency)}) ko'p to'lab bo'lmaydi."
                )
            plan = [(target, amt)]
        on_date = on_date or today()
        if on_date < debt.date:
            raise ServiceError("To'lov sanasi qarz olingan sanadan oldin bo'lishi mumkin emas.")
        rate = None
        if debt.currency == "USD":
            rate = usd_rate()
            if not rate:
                raise ServiceError("Dollar kursi topilmadi.")
        ops = []
        for a, amt in plan:
            if debt.currency == "USD":
                so_m, orig = q2(round(amt * rate)), amt
            else:
                so_m, orig = amt, None
            tag = f" ({a.order_ref})" if split else ""
            ops.append(
                create_operation(
                    member=payer,
                    author=author,
                    kind=OpKind.EXPENSE,
                    amount=so_m,
                    category_code=debt.category.code,
                    currency=debt.currency,
                    orig_amount=orig,
                    rate=rate,
                    order_ref=a.order_ref,
                    comment=f"📕 Qarz #{debt.number}{tag}: {debt.item} — {debt.creditor}"[:2000],
                    source=source,
                    site_user=site_user,
                    on_date=on_date,
                    actor_admin=actor_admin,
                    internal=False,
                    debt=debt,
                    debt_allocation=a,
                )
            )
        debt = refresh_debt(debt.pk)
    return debt, ops


def pay_debt(debt: Debt, **kwargs) -> tuple[Debt, Operation]:
    """pay_debt_legs() for callers that expect one operation (the first)."""
    debt, ops = pay_debt_legs(debt, **kwargs)
    return debt, ops[0]


def can_modify_debt(member: TelegramMember | None, debt: Debt | None, admin: bool) -> bool:
    if not debt or debt.is_deleted:
        return False
    if admin:
        return True
    return bool(
        member
        and debt.created_by_id == member.id
        and days_between(debt.created_at.date(), today()) <= STAFF_DAYS
    )


def update_debt(debt: Debt, data: dict, *, actor_admin: bool = False) -> Debt:
    """Site edit. Category and order are frozen once a payment exists (they would stop
    matching the booked expenses); the new total can't go under what is paid.

    `allocations` replaces the order shares while nothing is paid; once a payment exists
    a split debt's shares and total are frozen (an identical payload is a no-op). A
    split debt can't be edited through `order_ref` or a changed total alone."""
    allowed = {
        "creditor",
        "item",
        "comment",
        "date",
        "category_code",
        "order_ref",
        "allocations",
        "amount",
        "orig_amount",
    }
    unknown = set(data) - allowed
    if unknown:
        raise ServiceError("Tahrirlab bo'lmaydigan maydon: " + ", ".join(sorted(unknown)))
    with transaction.atomic():
        debt = Debt.objects.select_for_update().select_related("category").get(pk=debt.pk)
        if debt.is_deleted:
            raise ServiceError("Qarz topilmadi.")
        has_payments = debt.payments.filter(is_deleted=False).exists()
        allocs = _debt_allocations(debt)
        split = len(allocs) > 1
        new_allocs = data.get("allocations")
        if new_allocs is not None and str(data.get("order_ref") or "").strip():
            raise ServiceError("order_ref yoki allocations — ikkalasi birga emas.", "allocations")
        if split and new_allocs is None and "order_ref" in data:
            raise ServiceError(
                "Qarz bir necha buyurtmaga bo'lingan — ulushlarni (allocations) yuboring.",
                "order_ref",
            )
        if "creditor" in data:
            debt.creditor = _debt_text(data["creditor"], 255, "Kimdan olinganini yozing")
        if "item" in data:
            debt.item = _debt_text(data["item"], 500, "Nima olinganini yozing")
        if "comment" in data:
            debt.comment = (data["comment"] or "")[:2000]
        if "date" in data and data["date"]:
            new_date = _debt_date(data["date"])
            first = debt.payments.filter(is_deleted=False).aggregate(m=Min("date"))["m"]
            if first and new_date > first:
                raise ServiceError("Qarz sanasi birinchi to'lovdan keyin bo'lishi mumkin emas.")
            debt.date = new_date
        if "category_code" in data and data["category_code"] != debt.category.code:
            if has_payments:
                raise ServiceError("To'lov bor — kategoriyani o'zgartirib bo'lmaydi.")
            cat = category(data["category_code"])
            _check_debt_category(cat, actor_admin)
            debt.category = cat
        old_total = D(debt.total_cur)
        new_total = old_total
        if "amount" in data or "orig_amount" in data:
            so_m, orig, rate = _debt_money(
                debt.currency,
                data.get("amount", debt.amount),
                data.get("orig_amount", debt.orig_amount),
            )
            new_total = D(_debt_total_in(debt.currency, so_m, orig))
            if split and new_allocs is None and new_total != old_total:
                raise ServiceError(
                    "Qarz bir necha buyurtmaga bo'lingan — summani o'zgartirsangiz, "
                    "ulushlarni (allocations) ham yuboring.",
                    "allocations",
                )
            if not (split and new_allocs is None):
                debt.amount, debt.orig_amount, debt.rate = so_m, orig, rate
        rows = None
        if new_allocs is not None:
            rows = _clean_debt_allocations(new_allocs, new_total, debt.currency)
            if has_payments:
                same = new_total == old_total and {(r["ref"], r["amount"]) for r in rows} == {
                    (a.order_ref, a.amount) for a in allocs
                }
                if not same:
                    raise ServiceError(
                        "To'lov bor — buyurtma ulushlarini o'zgartirib bo'lmaydi. "
                        "Avval to'lovlarni o'chiring.",
                        "allocations",
                    )
                rows = None  # identical: nothing to change
        elif not split:
            # single-order debt: its one share follows the order and the total
            ref = allocs[0].order_ref if allocs else debt.order_ref
            order = allocs[0].order if allocs else debt.order
            if "order_ref" in data and _resolve_order(data["order_ref"])[0] != ref:
                if has_payments:
                    raise ServiceError("To'lov bor — buyurtmani o'zgartirib bo'lmaydi.")
                info = order_info(data["order_ref"])
                if info is None:
                    raise ServiceError("Buyurtma topilmadi.", "order_ref")
                ref, order = _resolve_order(info.ref)
            if allocs or new_total > 0:
                rows = [{"ref": ref, "order": order, "amount": q2(new_total)}]
            else:  # a zero-sum legacy debt has no rows: only its order_ref follows
                debt.order_ref, debt.order = ref, order
        debt.save()
        if rows is not None:
            _sync_allocations(debt, rows)
        debt = refresh_debt(debt.pk)
    return debt


def delete_debt(debt: Debt) -> Debt:
    with transaction.atomic():
        debt = Debt.objects.select_for_update().get(pk=debt.pk)
        if debt.is_deleted:
            return debt
        if debt.payments.filter(is_deleted=False).exists():
            raise ServiceConflict("Avval qarz to'lovlarini o'chiring.")
        debt.is_deleted, debt.deleted_at = True, now()
        debt.save(update_fields=["is_deleted", "deleted_at", "updated_at"])
    return debt


def debt_has_live_payments(debt) -> bool:
    # debts_qs() annotation: the SUM over zero live rows is NULL (Operation.amount is
    # NOT NULL, so any live payment gives a non-NULL sum). No query per row.
    if hasattr(debt, "paid_uzs"):
        return debt.paid_uzs is not None
    return debt.payments.filter(is_deleted=False).exists()


def can_delete_debt(member, debt, admin: bool) -> bool:
    """Owner's rule: the admin deletes any debt, staff only the ones they wrote (at any
    age — only EDITING has the 2-day limit); a debt with live payments is never deleted."""
    if not debt or debt.is_deleted or debt_has_live_payments(debt):
        return False
    return bool(admin or _own_debt_actor(member, debt))


def _own_debt_actor(member, debt) -> bool:
    """A non-admin may delete only his own debt, and only while he may run debts at all
    (not pending / blocked / task-only), same as the bot's `_debt_actor`."""
    return bool(
        member
        and debt.created_by_id == member.id
        and member.is_active_member
        and not member.is_task_only
    )


def delete_debt_by(debt, member, admin: bool, by_user=None) -> Debt:
    with transaction.atomic():
        locked = Debt.objects.select_for_update().get(pk=debt.pk)
        if locked.is_deleted:
            raise ServiceNotFound("Qarz topilmadi.")
        if not (admin or _own_debt_actor(member, locked)):
            raise ServiceForbidden("Faqat o'zingiz kiritgan qarzni o'chira olasiz.")
        done = delete_debt(locked)
    # WARNING on purpose: the backend has no LOGGING config, INFO would be dropped
    log.warning(
        "debt #%s deleted: member=%s site_user=%s admin=%s channel=%s",
        done.number,
        getattr(member, "id", None),
        getattr(by_user, "id", None),
        admin,
        "site" if by_user is not None else "bot",
    )
    return done


def delete_debt_as(actor: TelegramMember, number: int) -> Debt:
    _debt_actor(actor)
    debt = get_debt(number)
    if not actor.is_admin and debt.created_by_id != actor.pk:
        raise ServiceNotFound("Qarz topilmadi.")  # same hiding as pay_debt_as
    return delete_debt_by(debt, actor, actor.is_admin)


def _debt_actor(actor: TelegramMember):
    if not actor.is_active_member or actor.is_task_only:
        raise ServiceForbidden("Siz qarzlarni yurita olmaysiz.")


def create_debt_as(actor: TelegramMember, *, amount_text: str, **fields) -> Debt:
    """The bot's rule: any active member with a wallet (or a boss) adds a debt."""
    _debt_actor(actor)
    if not (actor.has_wallet or actor.is_admin):
        raise ServiceForbidden("Sizning hamyoningiz yo'q.")
    for spoofable in ("actor_admin", "created_by", "source", "site_user", "on_date"):
        fields.pop(spoofable, None)
    m = money_in(amount_text)
    return create_debt(
        currency=m["cur"],
        amount=m["amount"],
        orig_amount=m["orig"],
        created_by=actor,
        source="bot",
        actor_admin=actor.is_admin,
        **fields,
    )


def get_debt(number: int) -> Debt:
    debt = Debt.objects.filter(number=number, is_deleted=False).first()
    if not debt:
        raise ServiceNotFound("Qarz topilmadi.")
    return debt


def pay_debt_as_legs(
    actor: TelegramMember, number: int, amount_text: str | None = None, allocation=None
) -> tuple[Debt, list[Operation]]:
    """The bot's rule: the payer's own wallet pays; the sum must be in the debt's currency.
    `allocation` = the order's share to pay (see pay_debt_legs)."""
    _debt_actor(actor)
    if not actor.has_wallet:
        raise ServiceForbidden("Sizning hamyoningiz yo'q.")
    debt = get_debt(number)
    if not actor.is_admin and debt.created_by_id != actor.pk:
        raise ServiceNotFound("Qarz topilmadi.")  # staff pay only their own debts
    amount = None
    if amount_text and str(amount_text).strip():
        m = money_in(amount_text)
        if m["cur"] != debt.currency:
            raise ServiceError(
                "Qarz dollarda — summani $ bilan yozing (masalan 300$)."
                if debt.currency == "USD"
                else "Qarz so'mda — summani so'mda yozing (masalan 500000)."
            )
        amount = m["orig"] if debt.currency == "USD" else m["amount"]
    return pay_debt_legs(
        debt,
        payer=actor,
        author=actor,
        allocation=allocation,
        amount=amount,
        source="bot",
        actor_admin=actor.is_admin,
    )


def pay_debt_as(
    actor: TelegramMember, number: int, amount_text: str | None = None, allocation=None
) -> tuple[Debt, Operation]:
    debt, ops = pay_debt_as_legs(actor, number, amount_text, allocation)
    return debt, ops[0]
