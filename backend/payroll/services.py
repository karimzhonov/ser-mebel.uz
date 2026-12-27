"""Oylik varaqlari — the rules (source of truth; the API only calls these).

The maths follow the office's Excel templates one to one:
  ODDIY    fiksa − kelmagan kunlar − kech qolgan (shtraf)
  SBORKA   Σ bajarilgan ishlar (so'm, by order ID), split between up to 3 people by
           share; «mashina puli» is listed apart and is NOT in the rest (as in Excel)
  OFIS     oklad + Σ olingan zakaz ($) × % × kurs − shtraf − kelmagan − ushlanmalar
  MENEJER  fiksa + olingan zakaz bonusi + topshirilgan zakaz bonusi − kelmagan (− shtraf)
  SOTUV /  fiksa + zakaz bonusi + pul yechish bonusi (by days, COLLECT_TIERS)
  ZAMER    + Instagram bonusi (INSTAGRAM_TIERS, $) − shtraf − kelmagan
  MOLYAR   Σ bo'yalgan ishlar ($, by order ID) × kurs − shtraf − kelmagan − ushlanmalar
           (rows filled from the team's finished «Molyar» parts: painter_jobs_for)
and every sheet: − the advances (Avans) paid in the period → OSTATOK.

Advances are read live from «Amallar» (oylik, pay type «Avans») until the sheet is
approved; approval freezes everything into `snapshot`, renders the PDF and files it
into each worker's folder.

Stage 2 (money, still no wallet move on approval):
  * approval writes `SheetCost` rows — every ID row's so'm onto that client, and
    «mashina puli» split over the sheet's IDs by contract sum; returning the sheet
    removes them. Fiksa / oklad / Instagram / fines stay off the orders (overhead,
    stage 3). The order's «spent» counts them (accounting.services.order_stats).
  * what the company owes = each approved sheet's OSTATOK (SBORKA: the team's whole
    rest — a payment to any partner pays it). The accountant keeps paying in the bot
    (wallet expense «Oylik», pay type «Oylik», the worker); `ledger()` matches those payments to the worker's
    oldest unpaid approved sheets, first in first out — nothing is stored, so an
    edited or deleted payment is followed at once. Salary payments never carry an
    order ID (accounting.services.create_operation), so nothing is counted twice."""

from __future__ import annotations

import copy
import re
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import IntegrityError, transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone

from accounting import salary as SAL
from accounting import services as S
from accounting import workers as WK
from accounting.constants import BONUS_TIERS, PayType
from accounting.models import OrderBonus, Worker, WorkerFile
from accounting.text import add_months, month_full, today
from core.exceptions import ServiceError

from .models import (
    CostSource,
    LineSection,
    SalarySheet,
    SheetCost,
    SheetKind,
    SheetLine,
    SheetMember,
    SheetStatus,
)

ZERO = Decimal(0)
HUNDRED = Decimal(100)
MAX_PERIOD_DAYS = 400
MAX_LINES = 200
MAX_MEMBERS = 3

# «Pul yechish bonusi»: days from hand-over to the money collected → percent (the
# templates' Sozlamalar: 0–3 kun 0,5 %, 4–7 kun 0,4 %, 8–30 kun 0,3 %, later 0).
COLLECT_TIERS = [(int(d), Decimal(str(p))) for d, p in BONUS_TIERS]
# «Instagram istoriya bonusi» ($): from N stories on → bonus
INSTAGRAM_TIERS = [(0, ZERO), (20, Decimal(50)), (30, Decimal(75)), (40, Decimal(100))]

# which parts each kind uses (anything else on the sheet is ignored and hidden)
KIND_SECTIONS: dict[str, tuple[str, ...]] = {
    SheetKind.ODDIY: (),
    SheetKind.SBORKA: (LineSection.JOB, LineSection.CAR),
    SheetKind.OFIS: (LineSection.TAKEN, LineSection.DEDUCTION),
    SheetKind.MENEJER: (LineSection.TAKEN, LineSection.DELIVERED),
    SheetKind.SOTUV: (LineSection.TAKEN, LineSection.COLLECT),
    SheetKind.ZAMER: (LineSection.TAKEN, LineSection.COLLECT),
    SheetKind.MOLYAR: (LineSection.PAINT, LineSection.DEDUCTION),
}
KIND_FIELDS: dict[str, tuple[str, ...]] = {
    SheetKind.ODDIY: ("fixed", "late", "absent"),
    SheetKind.SBORKA: (),
    SheetKind.OFIS: ("fixed", "bonus", "late", "absent"),
    SheetKind.MENEJER: ("fixed", "bonus", "bonus2", "late", "absent"),
    SheetKind.SOTUV: ("fixed", "bonus", "instagram", "late", "absent"),
    SheetKind.ZAMER: ("fixed", "bonus", "instagram", "late", "absent"),
    SheetKind.MOLYAR: ("late", "absent"),
}
REF_SECTIONS = {
    LineSection.JOB,
    LineSection.TAKEN,
    LineSection.DELIVERED,
    LineSection.COLLECT,
    LineSection.PAINT,
}
USD_SECTIONS = {LineSection.TAKEN, LineSection.DELIVERED}  # order sums in $ × bonus %
SECTION_TITLES = {
    LineSection.JOB: "Bajarilgan ishlar / buyurtmalar",
    LineSection.TAKEN: "Olingan zakazlar bonusi",
    LineSection.DELIVERED: "Topshirilgan zakazlar bonusi",
    LineSection.COLLECT: "Pul yechish bonusi",
    LineSection.DEDUCTION: "Ushlanmalar (beydjik va b.)",
    LineSection.CAR: "Mashina puli (alohida, qoldiqqa kirmaydi)",
    LineSection.PAINT: "Bo'yalgan ishlar (ID bo'yicha, $)",
}

# plain strings everywhere: rows come from the DB / JSON as "job", never as the enum
def _v(x) -> str:
    return getattr(x, "value", x)


KIND_SECTIONS = {_v(k): tuple(_v(x) for x in v) for k, v in KIND_SECTIONS.items()}
KIND_FIELDS = {_v(k): v for k, v in KIND_FIELDS.items()}
REF_SECTIONS = {_v(x) for x in REF_SECTIONS}
USD_SECTIONS = {_v(x) for x in USD_SECTIONS}
# the row's amount is always in $ (so'm = amount × the sheet's rate)
DOLLAR_SECTIONS = USD_SECTIONS | {_v(LineSection.PAINT)}
SECTION_TITLES = {_v(k): v for k, v in SECTION_TITLES.items()}

HEADER_FIELDS = (
    "kind",
    "section",
    "position",
    "period_start",
    "period_end",
    "usd_rate",
    "fixed",
    "bonus_percent",
    "bonus2_percent",
    "late_days",
    "late_rate",
    "late_dates",
    "absent_days",
    "absent_rate",
    "absent_dates",
    "instagram_count",
    "note",
)


# ------------------------------------------------------------------ small helpers
def D(v) -> Decimal:
    if v is None or v == "":
        return ZERO
    try:
        return Decimal(str(v))
    except Exception as e:  # noqa: BLE001 — anything not a number
        raise ServiceError("Raqam noto'g'ri.") from e


def q2(v) -> Decimal:
    return D(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def plain(v) -> str:
    """A percent / share as typed: 100 → «100», 1.2000 → «1.2» (never «1E+2»)."""
    out = f"{D(v).normalize():f}"
    return out


def ym_of(d: date) -> str:
    return d.strftime("%Y-%m")


def _norm_ref(ref) -> str:
    return str(ref or "").strip().lstrip("#")[:32]


def collect_percent(days: int | None) -> Decimal | None:
    if days is None:
        return None
    if days < 0:
        return ZERO
    for limit, pct in COLLECT_TIERS:
        if days <= limit:
            return pct
    return ZERO


def instagram_usd(count: int) -> Decimal:
    out = ZERO
    for start, usd in INSTAGRAM_TIERS:
        if count >= start:
            out = usd
    return out


def members_of(sheet: SalarySheet) -> list[SheetMember]:
    """SBORKA people with their shares; any other kind — the worker alone, 100 %."""
    rows = list(sheet.members.select_related("worker"))
    if sheet.kind == SheetKind.SBORKA and rows:
        return rows
    return [SheetMember(sheet=sheet, worker=sheet.worker, share=HUNDRED, position=0)]


# ------------------------------------------------------------------ advances
def advances_for(workers: list[Worker], start: date, end: date, *, team: bool = False) -> list:
    """«Avans» payments to these people in the period, oldest first. `team` (SBORKA):
    also those booked to their whole team («👥 … (butun komanda)» in the bot)."""
    keys = {S._worker_key(w.name): w for w in workers}
    if team:
        keys.update({team_key(w.group): None for w in workers})
        keys.pop("", None)
    rows = [
        t
        for t in S.salary_ops(start, end).filter(pay_type=PayType.ADVANCE)
        if S._worker_key(t.worker) in keys
    ]
    rows.sort(key=lambda t: (t.date, t.number))
    return rows


def _advance_row(t, workers_by_key: dict) -> dict:
    w = workers_by_key.get(S._worker_key(t.worker))
    usd = t.currency == "USD" and t.orig_amount is not None
    return {
        "id": t.id,
        "number": t.number,
        "date": t.date.isoformat(),
        "worker_id": w.pk if w else None,
        "worker": w.name if w else t.worker,
        "amount": str(q2(t.amount)),
        "currency": "USD" if usd else "UZS",
        "orig_amount": str(t.orig_amount) if usd else None,
        "rate": str(t.rate) if usd and t.rate else None,
        "given_by": t.member.name,
        "comment": t.comment or "",
    }


# ------------------------------------------------------------------ «Bonuslar»
def _same_person(receiver: str, worker: Worker) -> bool:
    """Does «Kimga» on a bonus (bot member names, comma-joined) name this worker?
    Word sets, either way round: «Yusupov» ↔ «Yusupov Ali»."""
    key = set(S._worker_key(worker.name).split())
    if not key:
        return False
    for part in (receiver or "").split(","):
        p = set(S._worker_key(part).split())
        if p and (p <= key or key <= p):
            return True
    return False


def _bonus_line(b: OrderBonus) -> dict:
    """A «Bonuslar» row as a sheet line (the form's shape)."""
    return {
        "section": LineSection.COLLECT,
        "order_ref": b.order_ref,
        "title": b.client,
        "on_date": b.ready_date.isoformat() if b.ready_date else None,
        "paid_on": b.paid_date.isoformat() if b.paid_date else None,
        "currency": b.currency,
        "amount": str(q2(b.total)),
        "rate": None,
        "order_bonus": b.pk,
    }


def _bonuses_in_period(sheet: SalarySheet):
    return OrderBonus.objects.filter(
        status="done",
        paid_date__gte=sheet.period_start,
        paid_date__lte=sheet.period_end,
    ).order_by("paid_date", "id")


def order_bonuses_for(sheet: SalarySheet) -> dict:
    """«Bonuslar» closed (money in, bonus fixed) inside the sheet's period whose «Kimga»
    is this worker. When no row names them, every row of the period is offered with
    `matched: false` so the accountant decides. `on_sheet` = already on that sheet №."""
    rows = list(_bonuses_in_period(sheet))
    used = dict(
        SheetLine.objects.filter(order_bonus__in=rows)
        .exclude(sheet=sheet)
        .values_list("order_bonus_id", "sheet__number")
    )
    mine = [b for b in rows if _same_person(b.receiver, sheet.worker)]
    pick = mine or rows
    return {
        "matched": bool(mine),
        "rows": [
            {
                **_bonus_line(b),
                "days": b.days,
                "percent": plain(b.percent or ZERO),
                "bonus": str(q2(b.bonus or ZERO)),
                "receiver": b.receiver,
                "on_sheet": used.get(b.pk),
            }
            for b in pick
        ],
    }


# ------------------------------------------------------------------ «Molyar» jobs
def _digits(phone) -> str:
    return re.sub(r"\D+", "", str(phone or ""))[-9:]


def _team_is_worker(ptype, worker: Worker) -> bool:
    """Is this «Molyar» team (PainterType) the worker? Same phone as the team's site
    user, or the team's / its user's name names the worker (word sets, as bonuses)."""
    user = ptype.user if ptype.user_id else None
    mine = _digits(worker.phone)
    if user is not None and mine and len(mine) == 9 and _digits(user.phone) == mine:
        return True
    names = [ptype.name or ""] + ([user.name or ""] if user is not None else [])
    return any(_same_person(n, worker) for n in names if n.strip())


def _part_usd(part, rate: Decimal) -> Decimal:
    """What a finished part pays the team, in $ (part price; else team price × m²)."""
    money = part.price
    if money is None and part.type_id and part.type.price is not None:
        money_amount = D(part.type.price.amount) * D(part.square)
        cur = str(part.type.price.currency)
    elif money is not None:
        money_amount, cur = D(money.amount), str(money.currency)
    else:
        return ZERO
    if cur == "USD":
        return q2(money_amount)
    return q2(money_amount / rate) if rate > 0 else ZERO


def _square(v) -> str:
    return plain(q2(v)) if v else "0"


def painter_jobs_for(sheet: SalarySheet) -> dict:
    """«Molyar» parts finished (Bajarildi) inside the sheet's period, as PAINT rows in $.
    Only this worker's team's parts; when no team is the worker, every finished part of
    the period is offered with `matched: false` (the accountant decides). `on_sheet` =
    the same order ID is already on another sheet of this worker (paid before)."""
    from order.constants import OrderStatus
    from order.painter.models import PainterPart

    parts = list(
        PainterPart.objects.filter(
            done=True,
            # USE_TZ is off: done_at is naive Tashkent time — a plain range keeps it simple
            done_at__gte=datetime.combine(sheet.period_start, time.min),
            done_at__lt=datetime.combine(sheet.period_end + timedelta(days=1), time.min),
        )
        .exclude(painter__order__status=OrderStatus.CANCELLED)
        # an outsourced team is paid from a wallet with the order ID, never on a sheet
        .exclude(type__outsource=True)
        .select_related("type__user", "painter__order")
        .order_by("done_at", "pk")
    )
    mine = [p for p in parts if _team_is_worker(p.type, sheet.worker)]
    pick = mine or parts
    refs = {str(p.painter.order.order_number) for p in pick if p.painter.order.order_number}
    infos = S.order_infos(refs) if refs else {}
    used: dict[str, int] = {}  # this worker's earlier sheet: never added again
    elsewhere: dict[str, list[str]] = {}  # someone else's sheet: shown, the accountant decides
    for ref, number, wid, name in (
        SheetLine.objects.filter(section=LineSection.PAINT, order_ref__in=refs)
        .exclude(sheet=sheet)
        .values_list("order_ref", "sheet__number", "sheet__worker_id", "sheet__worker__name")
        .order_by("sheet__number")
    ):
        if wid == sheet.worker_id:
            used.setdefault(ref, number)
        else:
            elsewhere.setdefault(ref, []).append(f"№{number} ({name})")
    rate = D(sheet.usd_rate)
    rows = []
    for p in pick:
        ref = str(p.painter.order.order_number or "")
        if not ref:
            continue
        info = infos.get(ref)
        client = info.client if info else f"Mijoz #{ref}"
        sq = _square(p.square)
        rows.append(
            {
                "section": LineSection.PAINT.value,
                "order_ref": ref,
                "order_id": p.painter.order_id,
                "title": f"{client} · {sq} m²"[:255],
                "currency": "USD",
                "amount": str(_part_usd(p, rate)),
                "square": sq,
                "team": p.type.name,
                "done_on": p.done_at.date().isoformat() if p.done_at else None,
                "on_sheet": used.get(ref),
                "elsewhere": elsewhere.get(ref, []),
            }
        )
    return {"matched": bool(mine), "rows": rows}


def _add_own_painter_jobs(sheet: SalarySheet) -> None:
    """A new MOLYAR sheet starts with this worker's team's finished parts of the period
    (none are added when no team is matched — «Molyar ishlaridan olish» shows them)."""
    found = painter_jobs_for(sheet)
    if not found["matched"]:
        return
    free = [r for r in found["rows"] if not r["on_sheet"] and D(r["amount"]) > 0]
    SheetLine.objects.bulk_create(
        [
            SheetLine(
                sheet=sheet,
                section=LineSection.PAINT,
                position=i,
                order_ref=r["order_ref"],
                order_id=r["order_id"],
                title=r["title"],
                currency="USD",
                amount=D(r["amount"]),
            )
            for i, r in enumerate(free, start=1)
        ]
    )


# ------------------------------------------------------------------ the maths
def _line_value(sheet: SalarySheet, ln: SheetLine) -> dict:
    """One row with what it adds to the sheet in so'm (`value`)."""
    rate = sheet.usd_rate
    amount = D(ln.amount)
    row = {
        "id": ln.pk,
        "section": ln.section,
        "order_ref": ln.order_ref,
        "order_id": ln.order_id,
        "title": ln.title,
        "on_date": ln.on_date.isoformat() if ln.on_date else None,
        "paid_on": ln.paid_on.isoformat() if ln.paid_on else None,
        "currency": ln.currency,
        "amount": str(q2(amount)),
        "rate": str(ln.rate) if ln.rate is not None else None,
        "days": None,
        "percent": None,
        "bonus_usd": None,
        "value": "0",
        "order_bonus": ln.order_bonus_id,
    }
    b = ln.order_bonus if ln.order_bonus_id else None
    if ln.section == LineSection.COLLECT and b is not None:
        # «Bonuslar» already fixed the days, percent and so'm when the money came in
        row["days"] = b.days
        row["percent"] = plain(b.percent or ZERO)
        row["value"] = str(q2(b.bonus or ZERO))
        return row
    if ln.section in (LineSection.JOB, LineSection.CAR):
        value = amount
    elif ln.section == LineSection.PAINT:
        value = amount * rate
    elif ln.section in USD_SECTIONS:
        pct = D(sheet.bonus_percent if ln.section == LineSection.TAKEN else sheet.bonus2_percent)
        bonus = amount * pct / HUNDRED
        row["percent"] = plain(pct)
        row["bonus_usd"] = str(q2(bonus))
        value = bonus * rate
    elif ln.section == LineSection.COLLECT:
        days = (ln.paid_on - ln.on_date).days if ln.on_date and ln.paid_on else None
        pct = collect_percent(days)
        row["days"], row["percent"] = days, None if pct is None else plain(pct)
        mult = Decimal(1) if ln.currency == "UZS" else rate
        value = amount * mult * (pct or ZERO) / HUNDRED
    elif ln.section == LineSection.DEDUCTION:
        value = amount if ln.currency == "UZS" else amount * (ln.rate or rate)
    else:  # pragma: no cover — guarded by the choices
        value = ZERO
    row["value"] = str(q2(value))
    return row


def compute(sheet: SalarySheet, *, lines=None, members=None) -> dict:
    """The whole sheet as data (the API, the page and the PDF all read this).
    `lines` / `members` replace the saved ones (the unsaved preview)."""
    kind = sheet.kind
    fields = KIND_FIELDS[kind]
    sections = KIND_SECTIONS[kind]
    src = sheet.lines.select_related("order_bonus") if lines is None else lines
    lines = [ln for ln in src if ln.section in sections]
    rows = [_line_value(sheet, ln) for ln in lines]
    by_sec: dict[str, list[dict]] = {s: [] for s in sections}
    for r in rows:
        by_sec[r["section"]].append(r)

    def total(sec) -> Decimal:
        return sum((D(r["value"]) for r in by_sec.get(sec, [])), ZERO)

    rate = D(sheet.usd_rate)
    earned: list[tuple[str, Decimal]] = []
    minus: list[tuple[str, Decimal]] = []
    if "fixed" in fields:
        earned.append(("Oklad" if kind == SheetKind.OFIS else "Fiksa (oylik maosh)", q2(sheet.fixed)))
    if kind == SheetKind.SBORKA:
        earned.append(("Jami buyurtmalar summasi", q2(total(LineSection.JOB))))
    if LineSection.PAINT in sections:
        earned.append(("Bo'yalgan ishlar", q2(total(LineSection.PAINT))))
    if "bonus" in fields:
        earned.append(
            (
                "Olingan zakazlar bonusi" if kind == SheetKind.MENEJER else "Buyurtma bonusi",
                q2(total(LineSection.TAKEN)),
            )
        )
    if "bonus2" in fields:
        earned.append(("Topshirilgan zakazlar bonusi", q2(total(LineSection.DELIVERED))))
    if LineSection.COLLECT in sections:
        earned.append(("Pul yechish bonusi", q2(total(LineSection.COLLECT))))
    insta_usd = ZERO
    if "instagram" in fields:
        insta_usd = instagram_usd(int(sheet.instagram_count or 0))
        earned.append(("Instagram bonusi", q2(insta_usd * rate)))
    if "late" in fields:
        minus.append(("Kech qolgan (shtraf)", q2(D(sheet.late_days) * D(sheet.late_rate))))
    if "absent" in fields:
        minus.append(("Kelmagan kunlar", q2(D(sheet.absent_days) * D(sheet.absent_rate))))
    if LineSection.DEDUCTION in sections:
        minus.append(("Ushlanmalar", q2(total(LineSection.DEDUCTION))))

    people = members if members else members_of(sheet)
    workers = [m.worker for m in people]
    by_key = {S._worker_key(w.name): w for w in workers}
    if sheet.snapshot is None:
        adv_rows = [
            _advance_row(t, by_key)
            for t in advances_for(
                workers, sheet.period_start, sheet.period_end, team=kind == SheetKind.SBORKA
            )
        ]
    else:  # frozen: never re-read the wallets
        adv_rows = sheet.snapshot.get("advances", [])
    adv_total = q2(sum((D(a["amount"]) for a in adv_rows), ZERO))

    earned_total = q2(sum((v for _, v in earned), ZERO))
    minus_total = q2(sum((v for _, v in minus), ZERO))
    rest = q2(earned_total - minus_total - adv_total)

    member_rows = []
    if kind == SheetKind.SBORKA:
        job_total = total(LineSection.JOB)
        for m in people:
            share_amount = q2(job_total * D(m.share) / HUNDRED)
            own = q2(sum((D(a["amount"]) for a in adv_rows if a["worker_id"] == m.worker_id), ZERO))
            member_rows.append(
                {
                    "worker_id": m.worker_id,
                    "name": m.worker.name,
                    "share": plain(m.share),
                    "amount": str(share_amount),
                    "advances": str(own),
                    "rest": str(q2(share_amount - own)),
                }
            )
    return {
        "lines": rows,
        "sections": [
            {"key": s, "title": SECTION_TITLES[s], "total": str(q2(total(s)))} for s in sections
        ],
        "advances": adv_rows,
        "members": member_rows,
        "totals": {
            "earned": [{"label": k, "amount": str(v)} for k, v in earned],
            "minus": [{"label": k, "amount": str(v)} for k, v in minus],
            "earned_total": str(earned_total),
            "minus_total": str(minus_total),
            "advances_total": str(adv_total),
            "rest": str(rest),
            "rest_usd": str(q2(rest / rate)) if rate > 0 else None,
            "car_total": str(q2(total(LineSection.CAR))) if LineSection.CAR in sections else None,
            "instagram_usd": str(insta_usd) if "instagram" in fields else None,
        },
    }


def warnings(sheet: SalarySheet) -> list[str]:
    """Things the boss should look at before approving (nothing here blocks)."""
    out: list[str] = []
    seen: dict[tuple[str, str], int] = {}
    for ln in sheet.lines.all():
        if ln.section in KIND_SECTIONS[sheet.kind] and ln.order_ref:
            k = (ln.section, ln.order_ref)
            seen[k] = seen.get(k, 0) + 1
    for (sec, ref), n in seen.items():
        if n > 1:
            out.append(f"ID {ref} «{SECTION_TITLES[sec]}» bo'limida {n} marta yozilgan.")
    # the same ID on other people's sheets is normal (several workers earn on one
    # order), so only a repeat inside this sheet is flagged
    manual = [
        ln.order_ref
        for ln in sheet.lines.all()
        if ln.section == LineSection.COLLECT and ln.order_ref and not ln.order_bonus_id
    ]
    if manual and LineSection.COLLECT in KIND_SECTIONS[sheet.kind]:
        tracked = sorted(
            OrderBonus.objects.filter(order_ref__in=manual).values_list("order_ref", flat=True)
        )
        if tracked:
            out.append(
                "Pul yechish bonusi qo'lda yozilgan, lekin «Bonuslar»da hisoblangan: "
                + ", ".join(tracked)
                + " — «Bonuslardan olish» bilan oling, ikki marta to'lanmasin."
            )
    if sheet.kind == SheetKind.MOLYAR:
        for ref, others in _paint_elsewhere(sheet).items():
            out.append(
                f"ID {ref} bo'yalgan ishi boshqa varaqda ham bor: {', '.join(others)} — "
                "ikki marta to'lanmasin (bitta buyurtmani ikki jamoa bo'yagan bo'lsa — to'g'ri)."
            )
    for ref in _sheet_cancelled_refs(sheet):
        out.append(f"Bekor qilingan buyurtma: ID {ref} — bu qator to'lanmaydi, olib tashlang.")
    if sheet.kind == SheetKind.SBORKA and sheet.snapshot is None:
        names = [m.worker.name for m in members_of(sheet)]
        if len(names) > 1:
            out.append(
                "Sheriklar avanslari ham shu varaqqa qo'shildi: " + ", ".join(names) + "."
            )
    if sheet.snapshot is None:
        untyped = SAL.untyped(sheet.worker, sheet.period_start, sheet.period_end)
        if untyped:
            out.append(
                f"Turi (Avans / Oylik) yozilmagan {len(untyped)} ta to'lov bor — varaqqa "
                "qo'shilmadi, «Amallar»da tekshiring."
            )
    return out


def _paint_elsewhere(sheet: SalarySheet) -> dict[str, list[str]]:
    """{order ID: ["№12 (Ali)", …]} — this sheet's painted IDs on other workers' sheets."""
    refs = set(
        sheet.lines.filter(section=LineSection.PAINT).exclude(order_ref="").values_list(
            "order_ref", flat=True
        )
    )
    out: dict[str, list[str]] = {}
    if not refs:
        return out
    for ref, number, name in (
        SheetLine.objects.filter(section=LineSection.PAINT, order_ref__in=refs)
        .exclude(sheet__worker=sheet.worker)
        .values_list("order_ref", "sheet__number", "sheet__worker__name")
        .order_by("sheet__number")
        .distinct()
    ):
        out.setdefault(ref, []).append(f"№{number} ({name})")
    return out


# ------------------------------------------------------------------ live preview
def _soft_dec(v) -> Decimal:
    try:
        out = D(v)
    except ServiceError:
        return ZERO
    return out if out.is_finite() and out >= 0 else ZERO


def _soft_int(v) -> int:
    try:
        return max(0, int(D(v)))
    except (ServiceError, ValueError, ArithmeticError):
        return 0


def _soft_date(v) -> date | None:
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _order_brief(info, rate: Decimal) -> dict:
    total = q2(info.total)
    if info.currency == "USD":
        total_usd = total
    else:
        total_usd = q2(total / rate) if rate > 0 else None
    return {
        "client": info.client,
        "status": info.status_label,
        "total": str(total),
        "currency": info.currency,
        "total_usd": str(total_usd) if total_usd is not None else None,
        "ready_date": info.ready_date.isoformat() if info.ready_date else None,
        "cancelled": bool(info.order is not None and info.order.status == "cancelled"),
    }


def preview_sheet(sheet: SalarySheet, data: dict) -> dict:
    """What the sheet would show with these unsaved inputs — nothing is written and
    nothing is refused: half-typed rows just count as 0. Each line also carries the
    order it points to (client, contract sum) so the page can fill the row in."""
    tmp = copy.copy(sheet)  # never saved
    kind = data.get("kind")
    tmp.kind = kind if kind in KIND_SECTIONS else sheet.kind
    for f in ("fixed", "bonus_percent", "bonus2_percent", "late_rate", "absent_rate"):
        if f in data:
            setattr(tmp, f, _soft_dec(data[f]))
    for f in ("late_days", "absent_days", "instagram_count"):
        if f in data:
            setattr(tmp, f, _soft_int(data[f]))
    rate = _soft_dec(data.get("usd_rate", sheet.usd_rate))
    tmp.usd_rate = rate if rate > 0 else sheet.usd_rate
    start, end = _soft_date(data.get("period_start")), _soft_date(data.get("period_end"))
    if start and end and start <= end and (end - start).days <= MAX_PERIOD_DAYS:
        tmp.period_start, tmp.period_end = start, end
    sections = KIND_SECTIONS[tmp.kind]

    raw = [ln for ln in list(data.get("lines") or [])[:MAX_LINES] if isinstance(ln, dict)]
    refs = {_norm_ref(ln.get("order_ref")) for ln in raw} - {""}
    infos = S.order_infos(refs) if refs else {}
    bonus_ids = []
    for ln in raw:
        try:
            bonus_ids.append(int(ln.get("order_bonus") or 0))
        except (TypeError, ValueError):
            pass
    bonuses = OrderBonus.objects.filter(status="done").in_bulk([i for i in bonus_ids if i])
    objs, rows = [], []
    for ln in raw:
        sec = ln.get("section")
        ref = _norm_ref(ln.get("order_ref"))
        cur = "USD" if ln.get("currency") == "USD" else "UZS"
        if sec in (LineSection.JOB, LineSection.CAR):
            cur = "UZS"
        if sec in DOLLAR_SECTIONS:
            cur = "USD"
        r = _soft_dec(ln.get("rate"))
        obj = SheetLine(
            sheet=tmp,
            section=sec,
            order_ref=ref,
            title=str(ln.get("title") or ""),
            on_date=_soft_date(ln.get("on_date")),
            paid_on=_soft_date(ln.get("paid_on")),
            currency=cur,
            amount=_soft_dec(ln.get("amount")),
            rate=r if r > 0 else None,
        )
        try:
            b = bonuses.get(int(ln.get("order_bonus") or 0))
        except (TypeError, ValueError):
            b = None
        if b is not None and sec == LineSection.COLLECT:
            obj.order_bonus = b
        info = infos.get(ref) if ref else None
        row = None
        if sec in sections:
            objs.append(obj)
            v = _line_value(tmp, obj)
            row = {k: v[k] for k in ("days", "percent", "bonus_usd", "value")}
        rows.append(
            {
                "calc": row,
                "found": (info is not None) if ref and sec in REF_SECTIONS else None,
                "order": _order_brief(info, D(tmp.usd_rate)) if info else None,
            }
        )

    members = None
    raw_m = data.get("members")
    if tmp.kind == SheetKind.SBORKA and raw_m:
        pairs = []
        for m in raw_m[:MAX_MEMBERS]:
            try:
                pairs.append((int(m.get("worker")), m))
            except (TypeError, ValueError, AttributeError):
                continue
        found = Worker.objects.in_bulk([i for i, _ in pairs])
        members = [
            SheetMember(sheet=tmp, worker=found[i], share=_soft_dec(m.get("share")), position=n)
            for n, (i, m) in enumerate(pairs)
            if i in found
        ]
    view = compute(tmp, lines=objs, members=members)
    return {
        "lines": rows,
        "sections": view["sections"],
        "members": view["members"],
        "advances": view["advances"],
        "totals": view["totals"],
    }


def refresh_totals(sheet: SalarySheet) -> SalarySheet:
    t = compute(sheet)["totals"]
    sheet.totals = {k: t[k] for k in ("earned_total", "minus_total", "advances_total", "rest")}
    sheet.save(update_fields=["totals", "updated_at"])
    return sheet


# ------------------------------------------------------------------ create / edit
def _check_period(start: date, end: date) -> None:
    if start > end:
        raise ServiceError("Davr boshi oxiridan keyin bo'lmasin.", "period_start")
    if (end - start).days > MAX_PERIOD_DAYS:
        raise ServiceError("Davr juda uzun (ko'pi bilan bir yil).", "period_end")


def _check_month(worker: Worker, month: date) -> None:
    """Same rule as the folder: no sheet for a month after the next salary month."""
    last = max(date.fromisoformat(SAL.next_month(worker) + "-01"), today().replace(day=1))
    if month > last:
        raise ServiceError("Kelgusi oy uchun oylik varaqasi ochib bo'lmaydi.", "month")


def _next_number() -> int:
    return (SalarySheet.objects.aggregate(m=Max("number"))["m"] or 0) + 1


def create_sheet(worker: Worker, *, month: str | None = None, kind: str | None = None, by=None) -> SalarySheet:
    """A new draft. Kind, fiksa, percents, rates and SBORKA partners are copied from the
    worker's previous sheet; the period follows the pay day (accounting/salary.py)."""
    if not worker.is_active:
        raise ServiceError("Bu xodim faol emas.", "worker")
    ym = month or SAL.next_month(worker)
    if not re.fullmatch(r"\d{4}-\d{2}", ym):
        raise ServiceError("Oy noto'g'ri (YYYY-MM).", "month")
    first = date.fromisoformat(ym + "-01")
    _check_month(worker, first)
    dup = SalarySheet.objects.filter(worker=worker, month=first).first()
    if dup:
        raise ServiceError(
            f"{worker.name} uchun {month_full(ym)} varag'i bor: №{dup.number}.", "month"
        )
    prev = worker.salary_sheets.order_by("-month", "-number").first()
    kind = kind or (prev.kind if prev else "")
    if kind not in SheetKind.values:
        raise ServiceError("Varaq turini tanlang.", "kind")
    start, end = SAL.period(worker, ym)
    rate = S.usd_rate()
    if not rate or rate <= 0:
        raise ServiceError("Dollar kursi topilmadi — Moliya sozlamalarida kiriting.")
    same = prev if prev and prev.kind == kind else None
    carried = {
        f: getattr(same, f)
        for f in ("fixed", "bonus_percent", "bonus2_percent", "late_rate", "absent_rate")
    } if same else {}
    for _ in range(5):
        try:
            with transaction.atomic():
                sheet = SalarySheet.objects.create(
                    number=_next_number(),
                    kind=kind,
                    worker=worker,
                    section=(same.section if same else "") or worker.group,
                    position=(same.position if same else "") or worker.position,
                    month=first,
                    period_start=start,
                    period_end=end,
                    usd_rate=rate,
                    created_by=by,
                    updated_by=by,
                    **carried,
                )
                if LineSection.COLLECT in KIND_SECTIONS[kind]:
                    _add_own_bonuses(sheet)
                if LineSection.PAINT in KIND_SECTIONS[kind]:
                    _add_own_painter_jobs(sheet)
                if kind == SheetKind.SBORKA:
                    old = list(same.members.all()) if same else []
                    if old:
                        for i, m in enumerate(old):
                            SheetMember.objects.create(
                                sheet=sheet, worker_id=m.worker_id, share=m.share, position=i
                            )
                    else:
                        SheetMember.objects.create(sheet=sheet, worker=worker, share=HUNDRED)
            break
        except IntegrityError:
            continue
    else:
        raise ServiceError("Varaqni ochib bo'lmadi, qayta urinib ko'ring.")
    return refresh_totals(sheet)


def _add_own_bonuses(sheet: SalarySheet) -> None:
    """A new SOTUV / ZAMER sheet starts with this worker's «Bonuslar» of the period."""
    found = order_bonuses_for(sheet)
    if not found["matched"]:
        return
    free = [r for r in found["rows"] if not r["on_sheet"]]
    bonuses = OrderBonus.objects.in_bulk([r["order_bonus"] for r in free])
    SheetLine.objects.bulk_create(
        [
            SheetLine(
                sheet=sheet,
                section=LineSection.COLLECT,
                position=i,
                order_ref=b.order_ref,
                order_id=b.order_id,
                title=b.client[:255],
                on_date=b.ready_date,
                paid_on=b.paid_date,
                currency=b.currency,
                amount=q2(b.total),
                order_bonus=b,
            )
            for i, b in enumerate((bonuses[r["order_bonus"]] for r in free), start=1)
        ]
    )


def _lock(sheet: SalarySheet) -> SalarySheet:
    return SalarySheet.objects.select_for_update().get(pk=sheet.pk)


def _clean_members(sheet: SalarySheet, kind: str, raw) -> list[dict] | None:
    if kind != SheetKind.SBORKA:
        return []
    if raw is None:
        return None  # keep as they are
    rows, seen = [], set()
    for i, m in enumerate(raw):
        wid = m.get("worker")
        w = Worker.objects.filter(pk=wid).first() if wid else None
        if w is None:
            raise ServiceError("Sherikni ro'yxatdan tanlang.", "members")
        if w.pk in seen:
            raise ServiceError(f"{w.name} ikki marta tanlangan.", "members")
        seen.add(w.pk)
        share = D(m.get("share"))
        if share <= 0 or share > HUNDRED:
            raise ServiceError("Ulush 0 dan katta va 100 % gacha bo'lsin.", "members")
        rows.append({"worker": w, "share": share, "position": i})
    if not rows or rows[0]["worker"].pk != sheet.worker_id:
        raise ServiceError("Birinchi qatorda varaq egasi turishi kerak.", "members")
    if len(rows) > MAX_MEMBERS:
        raise ServiceError("Ko'pi bilan 3 kishi (xodim + 2 sherik).", "members")
    if sum((r["share"] for r in rows), ZERO) != HUNDRED:
        raise ServiceError("Ulushlar yig'indisi 100 % bo'lishi kerak.", "members")
    return rows


def _bonus_rows(sheet: SalarySheet, raw) -> dict[int, OrderBonus]:
    """The «Bonuslar» rows the lines point to, each checked: closed, used once."""
    ids = []
    for ln in raw:
        try:
            if ln.get("order_bonus"):
                ids.append(int(ln["order_bonus"]))
        except (TypeError, ValueError) as e:
            raise ServiceError("Bonus noto'g'ri.", "lines") from e
    if not ids:
        return {}
    if len(ids) != len(set(ids)):
        raise ServiceError("Bitta bonus varaqqa ikki marta qo'shilgan.", "lines")
    rows = OrderBonus.objects.in_bulk(ids)
    for bid in ids:
        b = rows.get(bid)
        if b is None or b.status != "done":
            raise ServiceError("Bonus topilmadi yoki hali yopilmagan («Olindi» emas).", "lines")
    other = (
        SheetLine.objects.filter(order_bonus_id__in=ids)
        .exclude(sheet=sheet)
        .select_related("sheet__worker", "order_bonus")
        .first()
    )
    if other:
        raise ServiceError(
            f"ID {other.order_bonus.order_ref} bonusi №{other.sheet.number} varaqda bor "
            f"({other.sheet.worker.name}) — ikki marta to'lanmaydi.",
            "lines",
        )
    return rows


CANCELLED_LINE_MSG = "Bekor qilingan buyurtma oylikka yozilmaydi: ID "


def cancelled_refs(refs) -> set[str]:
    """Which of these order IDs belong to a cancelled order (nothing is paid on it)."""
    from order.constants import OrderStatus
    from order.models import Order

    nums = [int(r) for r in {str(r) for r in refs if r} if r.isdigit()]
    if not nums:
        return set()
    return {
        str(n)
        for n in Order.objects.filter(order_number__in=nums, status=OrderStatus.CANCELLED)
        .values_list("order_number", flat=True)
        .iterator()
    }


def _sheet_cancelled_refs(sheet: SalarySheet) -> list[str]:
    """IDs on the sheet's pay lines (everything but «ushlanma») whose order is cancelled."""
    refs = set(
        sheet.lines.filter(section__in=KIND_SECTIONS[sheet.kind])
        .exclude(section=LineSection.DEDUCTION)
        .exclude(order_ref="")
        .values_list("order_ref", flat=True)
    )
    return sorted(cancelled_refs(refs))


def _clean_lines(kind: str, raw, sheet: SalarySheet) -> list[dict] | None:
    if raw is None:
        return None
    if len(raw) > MAX_LINES:
        raise ServiceError(f"Qatorlar juda ko'p ({MAX_LINES} tagacha).", "lines")
    allowed = KIND_SECTIONS[kind]
    bonuses = _bonus_rows(sheet, raw)
    out = []
    refs = set()
    for i, ln in enumerate(raw, start=1):
        sec = ln.get("section")
        if sec not in allowed:
            raise ServiceError(f"{i}-qator: bu varaq turida «{sec}» bo'limi yo'q.", "lines")
        if ln.get("order_bonus"):
            if sec != LineSection.COLLECT:
                raise ServiceError(f"{i}-qator: bonus faqat pul yechish bo'limida.", "lines")
            b = bonuses[int(ln["order_bonus"])]
            out.append(
                {
                    "section": sec,
                    "position": i,
                    "order_ref": b.order_ref,
                    "title": (str(ln.get("title") or "").strip() or b.client)[:255],
                    "on_date": b.ready_date,
                    "paid_on": b.paid_date,
                    "currency": b.currency,
                    "amount": q2(b.total),
                    "rate": None,
                    "order_bonus": b,
                    "order_id": b.order_id,
                }
            )
            continue
        amount = D(ln.get("amount"))
        # owner's rule: an «ushlanma» row may stay at 0 (written down, nothing kept back)
        if amount < 0 or (amount == 0 and sec != LineSection.DEDUCTION):
            raise ServiceError(
                f"{i}-qator: summa manfiy bo'lmasin."
                if sec == LineSection.DEDUCTION
                else f"{i}-qator: summa 0 dan katta bo'lsin.",
                "lines",
            )
        cur = ln.get("currency") or ("USD" if sec in DOLLAR_SECTIONS else "UZS")
        if sec in (LineSection.JOB, LineSection.CAR):
            cur = "UZS"
        if sec in DOLLAR_SECTIONS:
            cur = "USD"
        if cur not in ("UZS", "USD"):
            raise ServiceError(f"{i}-qator: valyuta UZS yoki USD.", "lines")
        ref = _norm_ref(ln.get("order_ref"))
        if sec in REF_SECTIONS:
            if not ref:
                raise ServiceError(f"{i}-qator: buyurtma ID ni yozing.", "lines")
            refs.add(ref)
        rate = ln.get("rate")
        rate = D(rate) if rate not in (None, "") else None
        if rate is not None and rate <= 0:
            raise ServiceError(f"{i}-qator: kurs 0 dan katta bo'lsin.", "lines")
        on_date, paid_on = ln.get("on_date"), ln.get("paid_on")
        if sec == LineSection.COLLECT and on_date and paid_on and paid_on < on_date:
            raise ServiceError(
                f"{i}-qator: pul yechilgan sana topshirilgan sanadan oldin bo'lmasin.", "lines"
            )
        out.append(
            {
                "section": sec,
                "position": i,
                "order_ref": ref,
                "title": str(ln.get("title") or "").strip()[:255],
                "on_date": on_date if sec in (LineSection.COLLECT, LineSection.DEDUCTION) else None,
                "paid_on": paid_on if sec == LineSection.COLLECT else None,
                "currency": cur,
                "amount": q2(amount),
                "rate": rate if sec == LineSection.DEDUCTION and cur == "USD" else None,
            }
        )
    infos = S.order_infos(refs) if refs else {}
    missing = sorted(refs - set(infos))
    if missing:
        raise ServiceError("Bunday buyurtma ID topilmadi: " + ", ".join(missing), "lines")
    # owner's rule: work on a cancelled order is not paid; only a deduction («ushlanma»)
    # may still mention it
    dead = cancelled_refs(
        {
            r["order_ref"]
            for r in out
            if r["section"] != LineSection.DEDUCTION
            and r.get("order_ref")
            and "order_bonus" not in r
        }
    )
    if dead:
        raise ServiceError(CANCELLED_LINE_MSG + ", ".join(sorted(dead)), "lines")
    for r in out:
        if "order_bonus" in r:
            continue
        info = infos.get(r["order_ref"]) if r["order_ref"] else None
        r["order"] = info.order if info else None
        if info and not r["title"]:
            r["title"] = info.client[:255]
    return out


def update_sheet(sheet: SalarySheet, data: dict, *, by=None) -> SalarySheet:
    """Header fields + (optionally) the whole members / lines lists. Drafts only."""
    with transaction.atomic():
        sheet = _lock(sheet)
        if sheet.status != SheetStatus.DRAFT:
            raise ServiceError("Faqat qoralamani o'zgartirish mumkin — avval qaytaring.")
        kind = data.get("kind", sheet.kind)
        if kind not in SheetKind.values:
            raise ServiceError("Varaq turini tanlang.", "kind")
        for f in HEADER_FIELDS:
            if f in data and f != "kind":
                setattr(sheet, f, data[f])
        sheet.kind = kind
        if "month" in data:
            ym = str(data["month"] or "")
            if not re.fullmatch(r"\d{4}-\d{2}", ym):
                raise ServiceError("Oy noto'g'ri (YYYY-MM).", "month")
            first = date.fromisoformat(ym + "-01")
            _check_month(sheet.worker, first)
            dup = (
                SalarySheet.objects.filter(worker=sheet.worker, month=first)
                .exclude(pk=sheet.pk)
                .first()
            )
            if dup:
                raise ServiceError(f"Bu oy uchun varaq bor: №{dup.number}.", "month")
            sheet.month = first
        _check_period(sheet.period_start, sheet.period_end)
        if D(sheet.usd_rate) <= 0:
            raise ServiceError("USD kursi 0 dan katta bo'lsin.", "usd_rate")
        for f in ("fixed", "late_rate", "absent_rate", "bonus_percent", "bonus2_percent"):
            if D(getattr(sheet, f)) < 0:
                raise ServiceError("Manfiy son yozib bo'lmaydi.", f)
        for f in ("bonus_percent", "bonus2_percent"):
            if D(getattr(sheet, f)) > HUNDRED:
                raise ServiceError("Foiz 100 dan oshmasin.", f)
        members = _clean_members(sheet, kind, data.get("members"))
        lines = _clean_lines(kind, data.get("lines"), sheet)
        sheet.updated_by = by
        sheet.save()
        if members is not None:
            sheet.members.all().delete()
            for m in members:
                SheetMember.objects.create(sheet=sheet, **m)
            if kind == SheetKind.SBORKA and not members:
                SheetMember.objects.create(sheet=sheet, worker=sheet.worker, share=HUNDRED)
        elif kind == SheetKind.SBORKA and not sheet.members.exists():
            SheetMember.objects.create(sheet=sheet, worker=sheet.worker, share=HUNDRED)
        if lines is not None:
            sheet.lines.all().delete()
            SheetLine.objects.bulk_create([SheetLine(sheet=sheet, **r) for r in lines])
    return refresh_totals(sheet)


def delete_sheet(sheet: SalarySheet) -> None:
    with transaction.atomic():
        sheet = _lock(sheet)
        if sheet.status != SheetStatus.DRAFT or sheet.version:
            raise ServiceError(
                "Tasdiqlangan (yoki avval tasdiqlangan) varaqni o'chirib bo'lmaydi."
            )
        sheet.delete()


# ------------------------------------------------------------------ the flow
def _ready(sheet: SalarySheet) -> None:
    """Nothing to pay at all is a mistake, not a sheet."""
    if sheet.kind == SheetKind.SBORKA:
        if not sheet.lines.filter(section=LineSection.JOB).exists():
            raise ServiceError("Bajarilgan ishlar ro'yxati bo'sh.")
    elif sheet.kind == SheetKind.MOLYAR:
        if not sheet.lines.filter(section=LineSection.PAINT).exists():
            raise ServiceError("Bo'yalgan ishlar ro'yxati bo'sh.")
    elif D(sheet.fixed) <= 0 and not sheet.lines.filter(
        section__in=KIND_SECTIONS[sheet.kind]
    ).exists():
        raise ServiceError("Fiksa yozilmagan va bonus qatorlari yo'q.")
    dead = _sheet_cancelled_refs(sheet)
    if dead:
        raise ServiceError(CANCELLED_LINE_MSG + ", ".join(dead) + " — qatorni olib tashlang.")


def submit_sheet(sheet: SalarySheet, *, by=None) -> SalarySheet:
    """Bugalter: «Tasdiqlashga yuborish»."""
    with transaction.atomic():
        sheet = _lock(sheet)
        if sheet.status != SheetStatus.DRAFT:
            raise ServiceError("Varaq allaqachon yuborilgan.")
        _ready(sheet)
        sheet.status = SheetStatus.SUBMITTED
        sheet.submitted_by, sheet.submitted_at = by, timezone.now()
        sheet.returned_note = ""
        sheet.save()
    return refresh_totals(sheet)


def return_sheet(sheet: SalarySheet, *, reason: str = "", by=None) -> SalarySheet:
    """Back to a draft: the boss returns it (also an approved one) with a reason, or the
    accountant takes a submitted one back. The PDFs already filed stay in the folders."""
    with transaction.atomic():
        sheet = _lock(sheet)
        if sheet.status == SheetStatus.DRAFT:
            raise ServiceError("Varaq allaqachon qoralama.")
        sheet.status = SheetStatus.DRAFT
        sheet.snapshot = None
        sheet.returned_note = str(reason or "").strip()[:500]
        sheet.updated_by = by
        sheet.save()
        # a draft costs the clients nothing; the next approval books it again
        sheet.costs.all().delete()
    return refresh_totals(sheet)


def _slug(s: str) -> str:
    return re.sub(r"[^\w-]+", "_", s, flags=re.U).strip("_")[:60] or "xodim"


def paper_for(kind: str) -> str:
    """Default paper: a short ODDIY sheet fits A5, the rest is A4."""
    return "a5" if kind == SheetKind.ODDIY else "a4"


def approve_sheet(sheet: SalarySheet, *, by=None) -> SalarySheet:
    """Rahbar: «Tasdiqlash». Freezes the sheet, renders the PDF and files it into the
    folder of each worker on it (SBORKA: every partner too)."""
    from .pdf import render_pdf

    with transaction.atomic():
        sheet = _lock(sheet)
        if sheet.status == SheetStatus.APPROVED:
            raise ServiceError("Varaq allaqachon tasdiqlangan.")
        _ready(sheet)
        view = sheet_view(sheet)
        sheet.status = SheetStatus.APPROVED
        sheet.approved_by, sheet.approved_at = by, timezone.now()
        sheet.version += 1
        sheet.returned_note = ""
        view.update(
            status=sheet.status,
            status_label=sheet.get_status_display(),
            version=sheet.version,
            approved_by=getattr(by, "name", "") or "",
            approved_at=sheet.approved_at.isoformat(),
        )
        sheet.snapshot = view
        sheet.totals = {
            k: view["totals"][k] for k in ("earned_total", "minus_total", "advances_total", "rest")
        }
        sheet.save()
        book_costs(sheet, view)
        content = render_pdf(view, paper_for(sheet.kind))
        ym = ym_of(sheet.month)
        suffix = f"_v{sheet.version}" if sheet.version > 1 else ""
        who = getattr(by, "name", "") or "rahbar"
        for m in members_of(sheet):
            WK.save_file(
                m.worker,
                kind=WorkerFile.Kind.SALARY,
                name=f"Oylik_{ym}_{_slug(m.worker.name)}_No{sheet.number}{suffix}.pdf",
                content=content,
                month=sheet.month,
                comment=f"Saytdagi oylik varaqasi №{sheet.number} (tasdiqladi: {who})",
                user=by,
            )
    return sheet


# ------------------------------------------------------------------ stage 2: client costs
def cost_rows(view: dict) -> list[dict]:
    """What an approved sheet costs each client ID, in so'm. Every ID row adds its
    value; «mashina puli» is split over the sheet's IDs by contract sum (owner's rule:
    a bigger order means more trips; equal parts when no sum is known)."""
    per: dict[str, Decimal] = {}
    order_ids: dict[str, int | None] = {}
    for r in view.get("lines") or []:
        ref = r.get("order_ref") or ""
        if r.get("section") not in REF_SECTIONS or not ref:
            continue
        per[ref] = per.get(ref, ZERO) + max(D(r.get("value")), ZERO)
        if r.get("order_id"):
            order_ids[ref] = r["order_id"]
    out = [
        {"order_ref": ref, "order_id": order_ids.get(ref), "source": CostSource.LINE, "amount": q2(v)}
        for ref, v in per.items()
        if q2(v) > 0
    ]
    car = q2((view.get("totals") or {}).get("car_total") or 0)
    if car > 0 and per:
        # only the IDs the worker actually earned on (all of them if none did)
        refs = [ref for ref, v in per.items() if v > 0] or list(per)
        infos = S.order_infos(refs)
        weights = [max(D(getattr(infos.get(ref), "price_uzs", None) or 0), ZERO) for ref in refs]
        if sum(weights, ZERO) <= 0:
            weights = [Decimal(1)] * len(refs)
        whole = sum(weights, ZERO)
        parts = [q2(car * w / whole) for w in weights]
        # rounding: the tiyins left over go to the biggest order
        big = max(range(len(refs)), key=lambda i: weights[i])
        parts[big] += car - sum(parts, ZERO)
        out += [
            {"order_ref": ref, "order_id": order_ids.get(ref), "source": CostSource.CAR, "amount": p}
            for ref, p in zip(refs, parts)
            if p > 0
        ]
    return out


def book_costs(sheet: SalarySheet, view: dict) -> None:
    """(Re)write the sheet's client costs — called inside approve_sheet's transaction."""
    sheet.costs.all().delete()
    SheetCost.objects.bulk_create(
        [
            SheetCost(
                sheet=sheet,
                order_ref=r["order_ref"],
                order_id=r["order_id"],
                source=r["source"],
                amount=r["amount"],
            )
            for r in cost_rows(view)
        ]
    )


def _approved_costs():
    return SheetCost.objects.filter(sheet__status=SheetStatus.APPROVED)


def order_costs(refs) -> dict[str, Decimal]:
    """{order ref: so'm of approved salary sheets} — part of the order's «spent»."""
    refs = [str(r) for r in refs if r]
    if not refs:
        return {}
    return {
        r["order_ref"]: r["t"]
        for r in _approved_costs()
        .filter(order_ref__in=refs)
        .values("order_ref")
        .annotate(t=Sum("amount"))
    }


def order_cost_lines(ref: str) -> list[dict]:
    """The approved sheets behind an order's salary cost (the order's money card)."""
    rows = (
        _approved_costs()
        .filter(order_ref=str(ref))
        .select_related("sheet__worker")
        .order_by("sheet__month", "sheet__number", "source")
    )
    return [
        {
            "sheet_id": c.sheet_id,
            "number": c.sheet.number,
            "month": ym_of(c.sheet.month),
            "worker": c.sheet.worker.name,
            "kind_label": c.sheet.get_kind_display(),
            "source": c.source,
            "source_label": c.get_source_display(),
            "amount": c.amount,
        }
        for c in rows
    ]


# «🚚 Mashina / dostavka»: how the car money of a SBORKA sheet is paid from a wallet
CAR_CATEGORY = "mashina"


def sheet_car_windows() -> list[tuple[date, date, set[str]]]:
    """(from, to, names) of every approved SBORKA sheet with car money: a «Mashina /
    dostavka» expense to one of these people in that window IS that sheet's car money
    (the sheet splits it over its IDs), whatever ID — or none — it was typed with."""
    out = []
    sheets = (
        SalarySheet.objects.filter(
            status=SheetStatus.APPROVED, kind=SheetKind.SBORKA, snapshot__isnull=False
        )
        .select_related("worker")
        .prefetch_related("members__worker")
    )
    for sh in sheets:
        if not isinstance(sh.snapshot, dict):
            continue
        totals = sh.snapshot.get("totals") or {}
        if q2(totals.get("car_total") or 0) <= 0:
            continue
        keys = {S._worker_key(m.worker.name) for m in sh.members.all()}
        keys.add(S._worker_key(sh.worker.name))
        out.append((sh.period_start, sh.period_end + timedelta(days=GRACE_DAYS), keys - {""}))
    return out


def is_sheet_car_money(d: date, worker: str, category_code: str, windows) -> bool:
    who = S._worker_key(worker)
    return category_code == CAR_CATEGORY and any(a <= d <= b and who in k for a, b, k in windows)


def car_money_op_ids(refs) -> set[int]:
    """Wallet expenses on these orders that ARE an approved sheet's car money, so the
    order must not count them (owner's rule: the sheet splits the car money over the
    worker's IDs by contract sum, whatever ID the payment was typed with)."""
    refs = [str(r) for r in refs if r]
    if not refs:
        return set()
    windows = sheet_car_windows()
    if not windows:
        return set()
    from accounting.constants import OpKind
    from accounting.models import Operation

    ops = Operation.objects.filter(
        is_deleted=False,
        kind=OpKind.EXPENSE,
        category__code=CAR_CATEGORY,
        order_ref__in=refs,
        date__gte=min(w[0] for w in windows),
        date__lte=max(w[1] for w in windows),
    ).values_list("id", "date", "worker")
    return {i for i, d, who in ops if is_sheet_car_money(d, who, CAR_CATEGORY, windows)}


def cost_refs() -> set[str]:
    return set(_approved_costs().values_list("order_ref", flat=True).distinct())


def sheet_costs(sheet: SalarySheet) -> list[dict]:
    rows = list(sheet.costs.all())
    infos = S.order_infos([c.order_ref for c in rows]) if rows else {}
    return [
        {
            "order_ref": c.order_ref,
            "client": getattr(infos.get(c.order_ref), "client", "") or "",
            "source": c.source,
            "source_label": c.get_source_display(),
            "amount": str(q2(c.amount)),
        }
        for c in rows
    ]


# ------------------------------------------------------------------ stage 2: owed / paid
# a salary paid a few days before the pay day still counts for that month's sheet,
# and so does one paid any time after the sheet was approved (the accountant hands
# over the approved OSTATOK early); anything earlier belongs to an older (Excel)
# salary and is left alone
GRACE_DAYS = 5
PAY_STATUS = {
    "none": "To'lanadigan qoldiq yo'q",
    "unpaid": "To'lanmagan",
    "partial": "Qisman to'langan",
    "paid": "To'langan",
}


def team_key(group: str) -> str:
    """The «Kimga oylik» the bot writes when the whole team is picked —
    «👥 1-komanda (butun komanda)» (bot keyboards.team_name: the group without its
    «(…)» tail) — as a worker key, so such a payment pays that team's SBORKA sheet."""
    short = re.sub(r"\s*\(.*\)\s*$", "", group or "")
    return S._worker_key(f"👥 {short} (butun komanda)") if short.strip() else ""


def _sheet_keys(sheet: SalarySheet, people) -> set[str]:
    """Names a payment for this sheet can carry: each person on it, and for SBORKA
    also their team's «butun komanda» label."""
    keys = {S._worker_key(w.name) for w in people}
    if sheet.kind == SheetKind.SBORKA:
        keys |= {team_key(w.group) for w in people}
    return keys - {""}


def _pay_row(t, part: Decimal) -> dict:
    return {
        "id": t.id,
        "number": t.number,
        "date": t.date.isoformat(),
        "amount": str(q2(part)),
        "op_amount": str(q2(t.amount)),
        "worker": t.worker,
        "wallet": t.member.name if t.member_id else "",
        "comment": t.comment or "",
    }


def _opens_on(sheet: SalarySheet) -> date:
    """The first day an «Oylik» payment may pay this sheet: GRACE_DAYS before its pay
    day, or the day it was approved if that is earlier — money handed over after the
    approval is for an approved sheet, never an older Excel salary."""
    opens = sheet.period_end - timedelta(days=GRACE_DAYS)
    if sheet.approved_at:
        # USE_TZ is off: approved_at is a naive local (Tashkent) time
        opens = min(opens, sheet.approved_at.date())
    return opens


def ledger() -> dict:
    """Every approved sheet against the «Oylik» payments: {"sheets": {sheet id: {due,
    paid, payments}}, "loose": {worker key: [payments not matched to a sheet]}}.
    A payment goes to the person's oldest approved sheet with money left that it may
    pay (`_opens_on`); what is left over moves on to the next one."""
    sheets = list(
        SalarySheet.objects.filter(status=SheetStatus.APPROVED, snapshot__isnull=False)
        .select_related("worker")
        .prefetch_related("members__worker")
        .order_by("month", "number")
    )
    out: dict = {"sheets": {}, "loose": {}, "keys": {}}
    if not sheets:
        return out
    dues: dict[str, list[dict]] = {}
    entries: list[dict] = []
    for sh in sheets:
        out["sheets"][sh.pk] = {
            "due": ZERO,
            "paid": ZERO,
            "payments": [],
            "number": sh.number,
            "month": ym_of(sh.month),
            "worker": sh.worker.name,
        }
        if not isinstance(sh.snapshot, dict):
            continue
        # the prefetched members (members_of() would query again for every sheet)
        prefetched = list(sh.members.all())
        people = (
            [m.worker for m in prefetched]
            if sh.kind == SheetKind.SBORKA and prefetched
            else [sh.worker]
        )
        # one debt per sheet: SBORKA's whole OSTATOK is handed to the team (usually to
        # the bosh usta), so a payment to any partner pays the sheet, not one share
        due = max(q2((sh.snapshot.get("totals") or {}).get("rest")), ZERO)
        entry = {"sheet": sh, "due": due, "left": due, "opens": _opens_on(sh)}
        entries.append(entry)
        for key in _sheet_keys(sh, people):
            dues.setdefault(key, []).append(entry)
            out["keys"].setdefault(key, []).append(sh.pk)
    # from the first sheet's period on: earlier payments can never match, later ones
    # that match nothing are shown as «loose» on the sheet of their period
    start = min(sh.period_start for sh in sheets)
    ops = [
        t
        for t in S.salary_ops(start).filter(pay_type=PayType.SALARY)
        if S._worker_key(t.worker) in dues
    ]
    ops.sort(key=lambda t: (t.date, t.time or time.min, t.id))
    for t in ops:
        key = S._worker_key(t.worker)
        left = q2(t.amount)
        for d in dues[key]:
            if left <= 0:
                break
            if d["left"] <= 0 or t.date < d["opens"]:
                continue
            take = min(left, d["left"])
            d["left"] -= take
            left -= take
            out["sheets"][d["sheet"].pk]["payments"].append(_pay_row(t, take))
        if left > 0:
            out["loose"].setdefault(key, []).append(_pay_row(t, left))
    for d in entries:
        s = out["sheets"][d["sheet"].pk]
        s["due"] += d["due"]
        s["paid"] += d["due"] - d["left"]
    return out


def pay_status(due: Decimal, paid: Decimal) -> str:
    if due <= 0:
        return "none"
    if paid <= 0:
        return "unpaid"
    return "partial" if paid < due else "paid"


def owed_to(name: str) -> dict:
    """What is still to hand over to this person («Kimga oylik» as typed) on their
    approved sheets, oldest first — shown while the salary is being paid, so the
    accountant sees how much to give. SBORKA: the team's whole rest."""
    key = S._worker_key(name)
    led = ledger() if key else {"sheets": {}, "keys": {}}
    rows = []
    for pk in led["keys"].get(key, []):
        s = led["sheets"][pk]
        left = q2(s["due"] - s["paid"])
        if left > 0:
            rows.append(
                {
                    "id": pk,
                    "number": s["number"],
                    "month": s["month"],
                    "worker": s["worker"],
                    "due": str(q2(s["due"])),
                    "paid": str(q2(s["paid"])),
                    "left": str(left),
                }
            )
    total = sum((D(r["left"]) for r in rows), ZERO)
    return {"worker": name, "total": str(q2(total)), "sheets": rows}


def sheet_payment(sheet: SalarySheet, led: dict | None = None) -> dict | None:
    """The «To'lovlar» block of an approved sheet (None for a draft / submitted one).
    `loose` = this person's «Oylik» payments from the sheet's period on that no sheet
    took (paid too early, or more than owed) — for the accountant to check."""
    if sheet.status != SheetStatus.APPROVED or not sheet.snapshot:
        return None
    led = led if led is not None else ledger()
    row = led["sheets"].get(sheet.pk) or {"due": ZERO, "paid": ZERO, "payments": []}
    st = pay_status(row["due"], row["paid"])
    keys = _sheet_keys(sheet, [m.worker for m in members_of(sheet)])
    since = sheet.period_start.isoformat()
    loose = [
        p for k in keys for p in led["loose"].get(k, []) if p["date"] >= since
    ]
    loose.sort(key=lambda p: (p["date"], p["number"]))
    return {
        "due": str(q2(row["due"])),
        "paid": str(q2(row["paid"])),
        "left": str(q2(row["due"] - row["paid"])),
        "status": st,
        "status_label": PAY_STATUS[st],
        "payments": row["payments"],
        "loose": loose,
        "grace_days": GRACE_DAYS,
    }


# ------------------------------------------------------------------ read
def sheet_view(sheet: SalarySheet) -> dict:
    """Everything the page and the PDF show. An approved sheet is its snapshot."""
    if sheet.status == SheetStatus.APPROVED and sheet.snapshot:
        return dict(sheet.snapshot)
    c = compute(sheet)
    ym = ym_of(sheet.month)
    return {
        "id": sheet.pk,
        "number": sheet.number,
        "kind": sheet.kind,
        "kind_label": sheet.get_kind_display(),
        "worker_id": sheet.worker_id,
        "worker": sheet.worker.name,
        "section": sheet.section,
        "position": sheet.position,
        "month": ym,
        "month_label": month_full(ym),
        "period_start": sheet.period_start.isoformat(),
        "period_end": sheet.period_end.isoformat(),
        "pay_date": SAL.pay_date(sheet.worker, ym).isoformat(),
        "usd_rate": str(sheet.usd_rate),
        "fixed": str(q2(sheet.fixed)),
        "bonus_percent": plain(sheet.bonus_percent),
        "bonus2_percent": plain(sheet.bonus2_percent),
        "late_days": sheet.late_days,
        "late_rate": str(q2(sheet.late_rate)),
        "late_dates": sheet.late_dates,
        "absent_days": sheet.absent_days,
        "absent_rate": str(q2(sheet.absent_rate)),
        "absent_dates": sheet.absent_dates,
        "instagram_count": sheet.instagram_count,
        "note": sheet.note,
        "fields": list(KIND_FIELDS[sheet.kind]),
        "status": sheet.status,
        "status_label": sheet.get_status_display(),
        "version": sheet.version,
        **c,
    }


def sheets_qs():
    return SalarySheet.objects.select_related(
        "worker", "created_by", "submitted_by", "approved_by", "updated_by"
    )


def filter_sheets(qs, *, status: str = "", month: str = "", worker: str = "", search: str = ""):
    if status:
        qs = qs.filter(status__in=status.split(","))
    if month and re.fullmatch(r"\d{4}-\d{2}", month):
        qs = qs.filter(month=date.fromisoformat(month + "-01"))
    if worker and str(worker).isdigit():
        qs = qs.filter(Q(worker_id=int(worker)) | Q(members__worker_id=int(worker))).distinct()
    if search:
        qs = qs.filter(
            Q(worker__name__icontains=search)
            | Q(members__worker__name__icontains=search)
            | Q(lines__order_ref=search.strip().lstrip("#"))
        ).distinct()
    return qs


def options() -> dict:
    return {
        "kinds": [
            {
                "value": k.value,
                "label": k.label,
                "sections": list(KIND_SECTIONS[k.value]),
                "fields": list(KIND_FIELDS[k.value]),
            }
            for k in SheetKind
        ],
        "section_titles": SECTION_TITLES,
        "workers": [
            {"id": w.pk, "name": w.name, "group": w.group, "position": w.position}
            for w in Worker.objects.filter(is_active=True).defer("salary_template")
        ],
        "collect_tiers": [{"days": d, "percent": str(p)} for d, p in COLLECT_TIERS],
        "instagram_tiers": [{"from": n, "usd": str(u)} for n, u in INSTAGRAM_TIERS],
        "this_month": today().strftime("%Y-%m"),
        "next_month": add_months(today().strftime("%Y-%m"), 1),
    }
