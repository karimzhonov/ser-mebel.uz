"""GET /api/v1/dashboard/overview/?date_from=&date_to=&currency=

One screen for the whole furniture-to-order process: sales funnel, order pipeline,
deadlines, money, production load and the metering schedule. Every block is only
built for a user who may see that model (same permissions as the list pages); a
block the user may not see is returned as null.

"In the period" numbers use the date range; "now" numbers (orders per stage,
overdue, debt, production queues) are snapshots that ignore it.
"""

from collections import defaultdict
from datetime import datetime, timedelta

from django.db.models import Count, ExpressionWrapper, F, FloatField, Min, Q, Sum
from rest_framework.response import Response
from rest_framework.views import APIView

from accounting import services as finance
from call_center.constants import SolutionChoice
from call_center.models import Invoice
from core.geo import coord_str, obj_map_url
from metering.constants import MeteringStatus
from metering.models import Metering
from oauth.constants import PRODUCTION_HEAD_PERMISSION
from order.assembly.constants import ASSEMBLY_MANAGER_PERMISSION
from order.assembly.models import Assembly
from order.assembly.services import ready_for_assembly
from order.constants import ORDER_VIEW_PRICE_PERMISSION, OrderStatus, not_cancelled
from order.detailing.models import Detailing
from order.models import Order
from order.painter.models import Painter, PainterPart
from order.painter.services import ready_for_painter, ready_parts
from order.rover.models import Rover
from order.services import UNDERPAID_PCT, underpaid_orders

from ..serializers.common import UserShortSerializer, money_left
from ..utils import (
    apply_period,
    date_range,
    monthly_buckets,
    order_deadline,
    timeseries,
    today,
    warning_filter,
    warning_order_days,
)

MEASURED = [MeteringStatus.metering_done, MeteringStatus.done, MeteringStatus.sold_out]
OPEN_METERING = [MeteringStatus.created, MeteringStatus.other_day]
LIVE_ORDER = [OrderStatus.WAITING, *OrderStatus.active_statuses()]


def sales_only(user) -> bool:
    """The bosh menejer (manage_metering, not an administrator): Sotuv + O'lchov only."""
    return not user.is_superuser and user.has_perm("metering.manage_metering")


def production_only(user) -> bool:
    """The Ishlab chiqarish rahbari (not an administrator): owner's rule — his home shows
    the production, not the money: no «Dinamika» chart, no «Pul» block (nor the debt /
    profit tiles), no «65% dan kam to'lagan» list."""
    return (
        not user.is_superuser
        and user.has_perm(f"oauth.{PRODUCTION_HEAD_PERMISSION}")
        and not sales_only(user)
    )


def _pct(part, whole):
    return round(part * 100 / whole) if whole else None


class OverviewView(APIView):
    def get(self, request):
        params = request.query_params
        start, end = date_range(params)
        user = request.user
        # owner's rule: the bosh menejer's home shows only Sotuv + O'lchov, and from the
        # orders only the clients who have not paid the first payment yet
        sales = sales_only(user)
        full = not sales
        cash = full and not production_only(user)
        return Response(
            {
                "range": {"from": start, "to": end},
                "monthly": monthly_buckets(params),
                "sales_only": sales,
                "funnel": self.funnel(user, params),
                "orders": self.orders(user, params) if full else None,
                "money": self.money(user, params) if cash else None,
                "accounting": self.accounting(user, params) if cash else None,
                "production": self.production(user) if full else None,
                "meterings": self.meterings(user),
                "pipeline": self.pipeline(user),
                "call_center": self.call_center(user),
                "underpaid": self.underpaid(user) if cash or sales else None,
                "warehouse": self.warehouse(user, params) if full else None,
                "hr": self.hr(user) if full else None,
                "wallets": self.wallets(user) if full else None,
                "timeline": (
                    self.timeline(user, params, orders=full)
                    if cash or sales
                    else {"series": [], "points": []}
                ),
            }
        )

    # --- orders whose client has not paid the first payment ------------------------

    def underpaid(self, user):
        if not user.has_perms(["order.view_order", f"order.{ORDER_VIEW_PRICE_PERMISSION}"]):
            return None
        qs = underpaid_orders().select_related("client").order_by("paid_share", "-order_number")
        rows = list(qs[:10])
        return {
            "threshold": UNDERPAID_PCT,
            "count": qs.count(),
            "items": [
                {
                    "id": o.pk,
                    "number": o.order_number,
                    "client": str(o.client) if o.client_id else "—",
                    "phone": str(o.client.phone) if o.client_id else "",
                    "status": o.status,
                    "paid_pct": round(o.paid_share * 100),
                    "total": {"amount": round(float(o.total_sum), 2), "currency": o.price_currency},
                    "paid": {
                        "amount": float(o.lost_money.amount) if o.lost_money is not None else 0,
                        "currency": o.price_currency,
                    },
                }
                for o in rows
            ],
        }

    # --- sales funnel -------------------------------------------------------------

    def funnel(self, user, params):
        steps = []
        if user.has_perm("call_center.view_invoice"):
            invoices = apply_period(Invoice.objects.all(), "create_date", params)
            steps.append({"key": "invoices", "label": "Arizalar", "count": invoices.count()})
        if user.has_perm("metering.view_metering"):
            # One cohort: the meterings created in the period, followed to the order.
            m = apply_period(Metering.objects.all(), "create_date", params)
            agg = m.aggregate(
                total=Count("pk"),
                measured=Count("pk", filter=Q(status__in=MEASURED)),
                design=Count("pk", filter=Q(design__done=True)),
                price=Count("pk", filter=Q(price__done=True)),
                sold=Count("pk", filter=Q(order__isnull=False)),
                cancelled=Count("pk", filter=Q(status=MeteringStatus.dont_need)),
            )
            steps += [
                # Different cohort from the invoices above (meterings by their own
                # create_date), so no conversion is computed into this step.
                {
                    "key": "meterings",
                    "label": "O'lchovlar belgilandi",
                    "count": agg["total"],
                    "cohort": True,
                },
                {"key": "measured", "label": "O'lchov bajarildi", "count": agg["measured"]},
            ]
            # Same permissions as the Дизайн / Нарх list pages.
            if user.has_perm("design.view_design"):
                steps.append({"key": "design", "label": "Dizayn tayyor", "count": agg["design"]})
            if user.has_perm("price.view_price"):
                steps.append({"key": "price", "label": "Narx hisoblandi", "count": agg["price"]})
            steps.append(
                {"key": "sold", "label": "Buyurtma rasmiylashtirildi", "count": agg["sold"]}
            )
            cancelled = agg["cancelled"]
        else:
            cancelled = None
        if not steps:
            return None
        for prev, step in zip([None, *steps], steps):
            new_cohort = step.pop("cohort", False)
            step["conversion"] = (
                _pct(step["count"], prev["count"]) if prev and not new_cohort else None
            )
        # Overall conversion within the metering cohort (meterings -> orders).
        cohort = next((s for s in steps if s["key"] == "meterings"), None)
        return {
            "steps": steps,
            "total_conversion": _pct(steps[-1]["count"], cohort["count"]) if cohort else None,
            "cancelled": cancelled,
        }

    # --- orders ---------------------------------------------------------------------

    def orders(self, user, params):
        if not user.has_perm("order.view_order"):
            return None
        t = today()
        live = Order.objects.filter(status__in=LIVE_ORDER)
        by_status = dict(
            live.order_by().values_list("status").annotate(c=Count("pk")).values_list("status", "c")
        )
        overdue = warning_filter(live, "danger")  # same rows as /orders?warning=danger
        due_soon = live.filter(
            end_date__gte=t, end_date__lte=t + timedelta(days=warning_order_days())
        )

        # "Done in the period": first history row with status=done falls in the range.
        start, end = date_range(params)
        done_first = (
            # Deletion rows also carry the last status; they are not "finished".
            # Orders finished before history existed are not counted.
            Order.history.filter(status=OrderStatus.DONE)
            .exclude(history_type="-")
            .values("id")
            .annotate(first=Min("history_date"))
        )
        if start:
            done_first = done_first.filter(first__date__gte=start)
        if end:
            done_first = done_first.filter(first__date__lte=end)

        upcoming = (
            live.exclude(status=OrderStatus.WAITING)
            .filter(end_date__isnull=False)
            .select_related("client")
            .order_by("end_date")[:8]
        )
        factories = (
            live.order_by()
            .values("factory_id", "factory__name")
            .annotate(count=Count("pk"))
            .order_by("-count")
        )
        return {
            "by_status": [
                {"key": s, "count": by_status.get(s, 0)} for s in [s.value for s in LIVE_ORDER]
            ],
            "active": sum(by_status.values()),
            "overdue": overdue.count(),
            "due_soon": due_soon.count(),
            "new": apply_period(Order.objects.all(), "reception_date", params).count(),
            "done": done_first.count(),
            "deadlines": [
                {
                    "id": o.pk,
                    "number": o.order_number,
                    "client": str(o.client) if o.client_id else "—",
                    "status": o.status,
                    "end_date": o.end_date,
                    "deadline": order_deadline(o),
                }
                for o in upcoming
            ],
            "factories": [
                {"name": row["factory__name"], "count": row["count"]} for row in factories
            ],
        }

    # --- money on orders ------------------------------------------------------------

    def money(self, user, params):
        # Same gate as the order money columns: must see orders AND their prices.
        if not user.has_perms(["order.view_order", f"order.{ORDER_VIEW_PRICE_PERMISSION}"]):
            return None
        received = apply_period(Order.objects.all(), "reception_date", params).order_by()
        contracts = (
            received.filter(price__isnull=False)
            .values("price_currency")
            .annotate(
                total=Sum(
                    ExpressionWrapper(
                        F("price") * (1 - F("discount") / 100.0), output_field=FloatField()
                    )
                )
            )
        )
        paid = (
            received.filter(lost_money__isnull=False)
            .values("lost_money_currency")
            .annotate(total=Sum("lost_money"))
        )
        # Debt needs the per-order currency check (money_left), so it stays in Python,
        # but only over live orders and only the columns it reads.
        live = Order.objects.filter(status__in=LIVE_ORDER).only(
            "price", "price_currency", "lost_money", "lost_money_currency", "discount", "status"
        )
        debt = []
        for order in live:
            left = money_left(order)
            if left and left["amount"] > 0:
                debt.append(left)
        debt_total = defaultdict(float)
        for d in debt:
            debt_total[d["currency"]] += d["amount"]
        return {
            "contracts": [
                {"amount": round(float(r["total"] or 0), 2), "currency": r["price_currency"]}
                for r in contracts
            ],
            "paid": [
                {"amount": round(float(r["total"] or 0), 2), "currency": r["lost_money_currency"]}
                for r in paid
            ],
            "debt": [{"amount": round(v, 2), "currency": c} for c, v in sorted(debt_total.items())],
            "debtors": len(debt),
        }

    # --- income / expense (Moliya operations, company-wide, in so'm) ------------------

    def accounting(self, user, params):
        if not user.has_perms(("accounting.view_all_operations", "accounting.view_finance_home")):
            return None
        start, end = date_range(params)
        sm = finance.summary(start, end)
        return {
            "currency": "UZS",
            "income": round(float(sm["income"]), 2),
            "expense": round(float(sm["expense"]), 2),
            "profit": round(float(sm["balance"]), 2),
        }

    # --- warehouse (Ombor): stock value now + kirim/chiqim in the period -------------

    def warehouse(self, user, params):
        if not user.has_perm("warehouse.view_product"):
            return None
        from warehouse import services as W

        start, end = date_range(params)
        sm = W.summary(start, end)
        rate = sm["usd_rate"]
        low = sorted(sm["low_stock"], key=lambda p: p["quantity"])
        return {
            "products": sm["products"],
            "stock_value": round(float(sm["stock_value"]), 2),
            "stock_value_usd": round(float(sm["stock_value"] / rate), 2) if rate else None,
            "period_in": round(float(sm["period_in"]), 2),
            "period_out": round(float(sm["period_out"]), 2),
            "low_count": len(low),
            "low_stock": [
                {**p, "quantity": float(p["quantity"]), "min_quantity": float(p["min_quantity"])}
                for p in low[:8]
            ],
        }

    # --- HR: today's attendance (live, ignores the date range) -------------------------

    def hr(self, user):
        if not user.has_perm("hr.view_attendance"):
            return None
        from hr import services as H

        now_d = H.now()
        rows = H.day_rows(now_d.date(), now_d)
        counts = defaultdict(int)
        for r in rows:
            counts[r["status"]] += 1
        expected = sum(counts[k] for k in ("on_time", "late", "waiting", "absent", "excused"))

        def people(*statuses):
            return [
                {
                    "id": r["employee_id"],
                    "name": r["name"],
                    "status": r["status"],
                    "in_time": r["in_time"],
                    "late_min": r["late_min"],
                    "group": r["group"],
                }
                for r in rows
                if r["status"] in statuses
            ]

        return {
            "date": now_d.date(),
            "now": now_d.strftime("%H:%M"),
            "holiday": H.holiday(now_d.date()),
            "expected": expected,
            "counts": dict(counts),
            "attention": people("late", "absent", "waiting"),
        }

    # --- Moliya wallets: who holds how much right now (so'm) ---------------------------

    def wallets(self, user):
        if not user.has_perms(("accounting.view_all_operations", "accounting.view_finance_home")):
            return None
        bal = finance.balances()
        rows = sorted(
            (
                {
                    "id": m.id,
                    "name": m.name,
                    "role": m.role,
                    "balance": round(float(bal.get(m.id, 0)), 2),
                }
                for m in finance.wallets()
            ),
            key=lambda r: -r["balance"],
        )
        return {
            "currency": "UZS",
            "total": round(sum(r["balance"] for r in rows), 2),
            "count": len(rows),
            "rows": rows,
        }

    # --- production queues ------------------------------------------------------------

    def production(self, user):
        manager = user.has_perm(f"assembly.{ASSEMBLY_MANAGER_PERMISSION}") or user.has_perm(
            "oauth.user_production_head"
        )
        stages = []

        def stage(key, label, qs, link):
            agg = qs.aggregate(count=Count("pk"), square=Sum("square"))
            stages.append(
                {
                    "key": key,
                    "label": label,
                    "count": agg["count"],
                    "square": round(agg["square"] or 0, 1),
                    "link": link,
                }
            )

        if user.has_perm("detailing.view_detailing"):
            stage(
                "detailing",
                "Detalirovka",
                Detailing.objects.filter(done=False).filter(not_cancelled()),
                "/production/detailing",
            )
        if user.has_perm("rover.view_rover"):
            stage(
                "rover",
                "Rover",
                Rover.objects.filter(done=False, released_at__isnull=False).filter(not_cancelled()),
                "/production/rover",
            )
        if user.has_perm("painter.view_painter"):
            if manager:
                painters = ready_for_painter(Painter.objects.filter(done=False)).filter(
                    not_cancelled()
                )
            else:  # a molyar counts their own open parts (and those m²)
                painters = ready_parts(
                    PainterPart.objects.filter(done=False, type__user=user)
                ).filter(not_cancelled("painter__order__"))
            stage("painter", "Molyar", painters, "/production/painter")
        workload = None
        if user.has_perm("assembly.view_assembly"):
            assemblies = ready_for_assembly(Assembly.objects.all()).filter(not_cancelled())
            if not manager:
                assemblies = assemblies.filter(user=user)
            stage(
                "assembly",
                "Yig'ish",
                assemblies.filter(done=False),
                "/production/assembly",
            )
            stage(
                "installing",
                "O'rnatish",
                assemblies.filter(done=True, installing_done=False, finished_at__isnull=True),
                "/production/assembly",
            )
            if manager:
                rows = (
                    ready_for_assembly(
                        Assembly.objects.filter(installing_done=False, finished_at__isnull=True)
                    )
                    .filter(not_cancelled())
                    .order_by()
                    .values("user")
                    .annotate(count=Count("pk"), square=Sum("square"))
                    .order_by("-count")
                )
                users = {
                    u.pk: u
                    for u in type(user).objects.filter(
                        pk__in=[r["user"] for r in rows if r["user"]]
                    )
                }
                workload = [
                    {
                        "user": UserShortSerializer(users[r["user"]]).data if r["user"] else None,
                        "count": r["count"],
                        "square": round(r["square"] or 0, 1),
                    }
                    for r in rows
                ]
        if not stages:
            return None
        return {"stages": stages, "assemblers": workload}

    # --- metering schedule ------------------------------------------------------------

    def meterings(self, user):
        if not user.has_perm("metering.view_metering"):
            return None
        now = datetime.now()
        open_ = Metering.objects.filter(status__in=OPEN_METERING)
        upcoming = (
            open_.filter(date_time__gte=now).select_related("client").order_by("date_time")[:8]
        )
        return {
            "missed": open_.filter(date_time__lt=now).count(),
            "today": open_.filter(date_time__date=now.date()).count(),
            "upcoming": [
                {
                    "id": m.pk,
                    "client": str(m.client),
                    "phone": str(m.client.phone),
                    "address": m.address or "",
                    "lat": coord_str(m.lat),
                    "lon": coord_str(m.lon),
                    "map_url": obj_map_url(m),
                    "when": m.date_time,
                }
                for m in upcoming
            ],
        }

    def pipeline(self, user):
        """Zamer · Dizayn · Narx for superusers and «Bosh menejer» (manage_metering)."""
        from metering import services as metering_services

        if not metering_services.can_see_pipeline(user):
            return None
        return metering_services.pipeline_overview(metering_services._now())

    def call_center(self, user):
        if not user.has_perm("call_center.view_invoice"):
            return None
        return {
            "unanswered": Invoice.objects.filter(solution__isnull=True).count(),
            "callback": Invoice.objects.filter(solution=SolutionChoice.re_phone).count(),
        }

    # --- combined chart ---------------------------------------------------------------

    def timeline(self, user, params, orders=True):
        series = {}
        if user.has_perm("call_center.view_invoice"):
            qs = apply_period(Invoice.objects.all(), "create_date", params)
            series["invoices"] = timeseries(qs, "create_date", params)
        if user.has_perm("metering.view_metering"):
            qs = apply_period(Metering.objects.all(), "create_date", params)
            series["meterings"] = timeseries(qs, "create_date", params)
        if orders and user.has_perm("order.view_order"):
            qs = apply_period(Order.objects.all(), "reception_date", params)
            series["orders"] = timeseries(qs, "reception_date", params)
        merged = defaultdict(dict)
        for name, points in series.items():
            for p in points:
                # Monthly buckets on a DateTimeField come back as datetimes — key by day.
                merged[(p["date"] or "")[:10]][name] = p["value"]
        return {
            "series": list(series),
            "points": [
                {"date": day, **{name: values.get(name, 0) for name in series}}
                for day, values in sorted(merged.items())
                if day
            ],
        }
