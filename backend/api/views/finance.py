"""Moliya (finance) API — the site side of the finance Telegram bot.

Every write goes through accounting.services (the same functions the bot's internal API
calls); Telegram side effects are queued as events (accounting.events -> core.bot_notify),
so booking on the site posts to the channel and tells the wallet owner exactly like
booking in the bot.

Row scoping: without accounting.view_all_operations a user only sees the wallet of
the Telegram member linked to their account.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from decimal import Decimal
from urllib.parse import quote

from constance import config
from django.conf import settings
from django.db import transaction
from django.db.models import Max, Prefetch, Q, Sum
from django.http import HttpResponse
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from accounting import events as E
from accounting import salary as SAL
from accounting import services as S
from accounting import workers as WK
from accounting.constants import WAREHOUSE_CAT, WAREHOUSE_CAT_EMOJI, WAREHOUSE_CAT_NAME
from accounting.dto import debt_rows
from accounting.excel import build_xlsx
from accounting.models import (
    ClientFeedback,
    Debt,
    FinanceCar,
    FinanceCategory,
    ManualOrder,
    MoneyRequest,
    MonthReport,
    Operation,
    OrderBonus,
    SiteEntryTask,
    WarrantyLetter,
    Worker,
    WorkerFile,
)
from accounting.schedule import sync_periodic_tasks
from accounting.text import month_bounds, today
from core.bot_notify import fetch_file
from core.exceptions import ServiceError
from oauth.models import TelegramMember, TelegramRole

from ..permissions import (
    IsStaffUser,
    IsSuperUser,
    ModelPermissions,
    is_staff,
    require_any_perm,
    require_perm,
)
from ..serializers.finance import (
    ClientFeedbackSerializer,
    DebtPaySerializer,
    DebtUpdateSerializer,
    DebtWriteSerializer,
    FinanceCarSerializer,
    FinanceCategorySerializer,
    ManualOrderSerializer,
    MemberPublicSerializer,
    MoneyRequestSerializer,
    MonthReportSerializer,
    OperationBriefSerializer,
    OperationSerializer,
    OperationWriteSerializer,
    OrderBonusSerializer,
    SiteEntryTaskSerializer,
    TelegramMemberSerializer,
    TransferSerializer,
    WarrantyLetterSerializer,
    WorkerFileSerializer,
    WorkerProfileSerializer,
    WorkerSerializer,
)
from ..utils import apply_period, date_range, int_param

log = logging.getLogger("finance.api")

VIEW_ALL = "accounting.view_all_operations"
FEEDBACK_MAX_FILE = 10 * 1024 * 1024
ACC = "accounting."


def f(v) -> float:
    return round(float(v or 0), 2)


def acting_member(request) -> TelegramMember | None:
    return getattr(request.user, "telegram_member", None)


def scoped_member(request) -> TelegramMember | None:
    """None = may see everything; otherwise the only wallet this user may see."""
    if request.user.has_perm(VIEW_ALL):
        return None
    m = acting_member(request)
    if not m:
        raise PermissionDenied(
            "Profilingiz Telegram a'zoga ulanmagan — faqat o'z hamyoningizni ko'ra olasiz."
        )
    return m


# ===================================================================== catalogs
class _CatalogViewSet(viewsets.ModelViewSet):
    permission_classes = [ModelPermissions]
    pagination_class = None
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]


class FinanceCategoryViewSet(_CatalogViewSet):
    queryset = FinanceCategory.objects.prefetch_related("members")
    serializer_class = FinanceCategorySerializer

    def perform_destroy(self, instance):
        if instance.operations.exists() or instance.debts.exists():
            raise ServiceError(
                "Bu kategoriyada amallar bor — o'chirish o'rniga «Faol emas» qiling."
            )
        instance.delete()


class WorkerViewSet(_CatalogViewSet):
    """«Ishchilar» + «Oylik chiqarish»: each worker's Excel template and the sheet
    with their advances filled in (accounting/salary.py)."""

    queryset = Worker.objects.defer("salary_template")
    serializer_class = WorkerSerializer

    def perform_destroy(self, instance):
        # the folder (passport scans, past salary sheets) must not vanish with a
        # catalog delete — and delete_worker alone does not even let you read it
        if instance.files.exists():
            raise ServiceError(
                "Ishchining papkasida fayllar bor — o'chirish o'rniga «Faol emas» qiling."
            )
        instance.delete()

    def _worker(self):
        return Worker.objects.get(pk=self.get_object().pk)  # with the template bytes

    @action(
        detail=True,
        methods=["get", "post", "delete"],
        parser_classes=[MultiPartParser, FormParser],
    )
    def template(self, request, pk=None):
        """GET = download (a starter one when none is uploaded); POST file = upload;
        DELETE = remove."""
        w = self._worker()
        if request.method == "GET":
            require_perm(request.user, VIEW_ALL)
            return _xlsx(*SAL.template_file(w))
        require_perm(request.user, "accounting.change_worker")
        if request.method == "DELETE":
            SAL.remove_template(w)
        else:
            f = request.FILES.get("file")
            if not f:
                raise ServiceError("Faylni tanlang.")
            if f.size > SAL.MAX_TEMPLATE:
                raise ServiceError("Fayl juda katta (5 MB gacha).")
            SAL.save_template(w, f.name, f.read())
        w.salary_template = None
        return Response(WorkerSerializer(w).data)

    @action(detail=True, methods=["get"])
    def salary(self, request, pk=None):
        """?month=YYYY-MM (default: the next pay day), optional date_from/date_to:
        pay date, period, the advances that go into the sheet and untyped payments."""
        require_perm(request.user, VIEW_ALL)
        w = self.get_object()
        sh = SAL.salary_info(w, _month_param(request), *_period_override(request))

        def row(t):
            return {
                "id": t.id,
                "date": t.date,
                "amount": f(t.amount),
                "member": t.member.name,
                "comment": t.comment,
            }

        return Response(
            {
                "month": sh.ym,
                "pay_day": w.pay_day,
                "pay_date": sh.pay_date,
                "date_from": sh.start,
                "date_to": sh.end,
                "advance_total": f(sh.total),
                "advances": [row(t) for t in sh.rows],
                "untyped": [row(t) for t in SAL.untyped(w, sh.start, sh.end)],
            }
        )

    @action(detail=True, methods=["get"], url_path="salary/excel")
    def salary_excel(self, request, pk=None):
        require_perm(request.user, VIEW_ALL)
        return _xlsx(
            *SAL.salary_xlsx(self._worker(), _month_param(request), *_period_override(request))
        )

    # ------------------------------------------------ the worker's own folder
    # Personal data and files are company-private: reading them needs «every wallet»
    # (like the card itself), writing also accounting.change_worker.
    def _profile_data(self, w):
        return {
            **WorkerProfileSerializer(w).data,
            "experience": WK.experience_months(w),
        }

    @action(detail=True, methods=["get", "patch"])
    def profile(self, request, pk=None):
        """«Ma'lumotlar»: passport, prava, ish staji, phone / address / birth date."""
        require_perm(request.user, VIEW_ALL)
        w = self.get_object()
        if request.method == "PATCH":
            require_perm(request.user, "accounting.change_worker")
            ser = WorkerProfileSerializer(w, data=request.data, partial=True)
            ser.is_valid(raise_exception=True)
            WK.update_profile(w, **ser.validated_data)
        return Response(self._profile_data(w))

    @action(detail=True, methods=["get", "post"], parser_classes=[MultiPartParser, FormParser])
    def files(self, request, pk=None):
        """GET = every file (no bytes; ?kind= filters); POST multipart file + kind
        (+ month YYYY-MM for a salary sheet, comment) = upload."""
        require_perm(request.user, VIEW_ALL)
        w = self.get_object()
        if request.method == "POST":
            require_perm(request.user, "accounting.change_worker")
            upload = request.FILES.get("file")
            if not upload:
                raise ServiceError("Faylni tanlang.", "file")
            if upload.size > WK.MAX_FILE:
                raise ServiceError("Fayl juda katta (10 MB gacha).", "file")
            f = WK.save_file(
                w,
                kind=str(request.data.get("kind") or ""),
                name=upload.name,
                content=upload.read(),
                month=request.data.get("month") or None,
                comment=str(request.data.get("comment") or ""),
                user=request.user,
            )
            return Response(WorkerFileSerializer(f).data, status=201)
        qs = WK.files(w)
        kind = request.query_params.get("kind")
        if kind:
            qs = qs.filter(kind=kind)
        return Response(WorkerFileSerializer(qs, many=True).data)

    @action(detail=True, methods=["get", "delete"], url_path=r"files/(?P<file_id>\d+)")
    def file(self, request, pk=None, file_id=None):
        """GET = download the file; DELETE = remove it."""
        require_perm(request.user, VIEW_ALL)
        w = self.get_object()
        try:
            f = WorkerFile.objects.get(pk=file_id, worker=w)
        except WorkerFile.DoesNotExist:
            raise NotFound("Fayl topilmadi.") from None
        if request.method == "DELETE":
            require_perm(request.user, "accounting.change_worker")
            WK.delete_file(f)
            return Response(status=204)
        resp = HttpResponse(
            bytes(f.data), content_type=f.content_type or "application/octet-stream"
        )
        ascii_name = f.name.encode("ascii", "ignore").decode()
        ascii_name = re.sub(r'["\\;]', "", ascii_name) or "fayl"
        resp["Content-Disposition"] = (
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(f.name)}"
        )
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    @action(detail=True, methods=["get"])
    def months(self, request, pk=None):
        """Month by month (newest first): avans / oylik / uy uchun paid that month and
        the salary sheets kept for it."""
        require_perm(request.user, VIEW_ALL)
        w = self.get_object()
        return Response(
            [
                {
                    **{k: m[k] for k in ("month", "count")},
                    **{k: f(m[k]) for k in ("advance", "salary", "home", "other", "total")},
                    "files": WorkerFileSerializer(m["files"], many=True).data,
                }
                for m in WK.salary_months(w)
            ]
        )


def _period_override(request) -> tuple[date | None, date | None]:
    """date_from + date_to (both or neither) — the accountant's own period."""
    start, end = date_range(request.query_params)
    if bool(start) != bool(end):
        raise ValidationError({"date_from": "Davr boshi va oxirini birga kiriting."})
    return start, end


def _month_param(request) -> str | None:
    ym = str(request.query_params.get("month") or "").strip()
    if not ym:
        return None
    try:
        y, m = (int(x) for x in ym.split("-"))
        date(y, m, 1)
    except ValueError as e:
        raise ValidationError({"month": "YYYY-MM"}) from e
    return f"{y:04d}-{m:02d}"


def _xlsx(content: bytes, name: str) -> HttpResponse:
    resp = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    ascii_name = name.encode("ascii", "ignore").decode() or "oylik.xlsx"
    resp["Content-Disposition"] = (
        f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"
    )
    return resp


class FinanceCarViewSet(_CatalogViewSet):
    queryset = FinanceCar.objects.all()
    serializer_class = FinanceCarSerializer


class ManualOrderViewSet(_CatalogViewSet):
    queryset = ManualOrder.objects.all()
    serializer_class = ManualOrderSerializer
    search_fields = ["ref", "client"]


class TelegramMemberViewSet(viewsets.ModelViewSet):
    """Telegram roles: who uses the finance bot and as what (admin/staff/pending/blocked
    + duties). Separate from site permissions."""

    queryset = TelegramMember.objects.select_related("user").order_by("role", "name")
    serializer_class = TelegramMemberSerializer
    permission_classes = [ModelPermissions]
    pagination_class = None
    search_fields = ["name", "username"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_permissions(self):
        if self.action == "destroy":
            return [IsSuperUser()]
        return super().get_permissions()

    def get_queryset(self):
        qs = super().get_queryset()
        role = self.request.query_params.get("role")
        return qs.filter(role=role) if role else qs

    def perform_update(self, serializer):
        old_role = serializer.instance.role
        m = serializer.save()
        if old_role == TelegramRole.PENDING and m.role == TelegramRole.STAFF:
            E.member_approved(m)

    def perform_destroy(self, instance):
        if instance.operations.exists():
            raise ServiceError("Bu a'zoning amallari bor — o'chirish o'rniga «Bloklangan» qiling.")
        instance.delete()


# ===================================================================== operations
class OperationViewSet(viewsets.ModelViewSet):
    permission_classes = [ModelPermissions]
    serializer_class = OperationSerializer
    search_fields = ["comment", "worker", "order_ref", "member__name", "category__name"]
    ordering_fields = ["date", "number", "amount"]
    ordering = ["-date", "-number"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        qs = Operation.objects.select_related(
            "member", "author", "site_user", "category", "pair", "debt"
        ).prefetch_related(
            Prefetch("pair_of", queryset=Operation.objects.only("id", "number", "pair_id"))
        )
        p = self.request.query_params
        only = scoped_member(self.request)
        if only:
            qs = qs.filter(member=only)
        if p.get("deleted") == "1":
            qs = qs.filter(is_deleted=True)
        elif p.get("deleted") != "all":
            qs = qs.filter(is_deleted=False)
        start, end = date_range(p)
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)
        for name in ("member",):
            v = int_param(p, name)
            if v is not None:
                qs = qs.filter(member_id=v)
        if p.get("kind") in ("income", "expense"):
            qs = qs.filter(kind=p["kind"])
        if p.get("category"):
            qs = qs.filter(category__code__in=p["category"].split(","))
        if p.get("order_ref"):
            qs = qs.filter(order_ref=p["order_ref"])
        if p.get("source"):
            qs = qs.filter(source=p["source"])
        return qs

    def _write(self, partial=False) -> dict:
        s = OperationWriteSerializer(data=self.request.data, partial=partial)
        s.is_valid(raise_exception=True)
        return dict(s.validated_data)

    def create(self, request, *args, **kwargs):
        d = self._write()
        for k in ("member", "kind", "category_code"):
            if k not in d:
                raise ValidationError({k: "Majburiy maydon."})
        only = scoped_member(request)
        if only and d["member"].pk != only.pk:
            raise PermissionDenied("Faqat o'z hamyoningizga yozishingiz mumkin.")
        if not d["member"].has_wallet:
            raise ValidationError({"member": f"{d['member'].name}ning hamyoni yo'q."})
        cur = d.get("currency") or "UZS"
        amount = d.get("amount")
        if cur == "USD":
            if not d.get("orig_amount") or not d.get("rate"):
                raise ValidationError({"orig_amount": "Dollar summasi va kursi kerak."})
            amount = round(d["orig_amount"] * d["rate"])
        if not amount:
            raise ValidationError({"amount": "Summa kiriting."})
        author = acting_member(request)
        with transaction.atomic():
            op = S.create_operation(
                member=d["member"],
                author=author,
                kind=d["kind"],
                amount=amount,
                category_code=d["category_code"],
                currency=cur,
                orig_amount=d.get("orig_amount"),
                rate=d.get("rate"),
                order_ref=d.get("order_ref"),
                comment=d.get("comment", ""),
                worker=d.get("worker", ""),
                pay_type=d.get("pay_type", ""),
                source="site",
                site_user=request.user,
                on_date=d.get("date"),
                actor_admin=only is None,
            )
            S.boss_hand_out(op, author)
        E.operation_created(op, author=author, from_site=True)
        return Response(OperationSerializer(op).data, status=201)

    def partial_update(self, request, *args, **kwargs):
        op = self.get_object()
        d = self._write(partial=True)
        only = scoped_member(request)
        if not S.can_modify(only, op, admin=only is None, edit=True):
            raise PermissionDenied(
                "Faqat o'zingiz kiritgan, oxirgi 2 kundagi yozuvni o'zgartira olasiz "
                "(mijoz puli va o'tkazmalarni faqat rahbar o'zgartiradi)."
            )
        if only and "member" in d and d["member"].pk != only.pk:
            raise PermissionDenied("Faqat o'z hamyoningizga yozishingiz mumkin.")
        before = {
            "kind_label": op.get_kind_display(),
            "amount": str(op.amount),
            "category_name": op.category.name,
        }
        op = S.update_operation(op, d, site_user=request.user, actor_admin=only is None)
        E.operation_edited(op, before, f"{request.user.name or request.user.phone} (sayt)")
        return Response(OperationSerializer(Operation.objects.get(pk=op.pk)).data)

    def destroy(self, request, *args, **kwargs):
        op = self.get_object()
        only = scoped_member(request)
        if not S.can_modify(only, op, admin=only is None):
            raise PermissionDenied(
                "Faqat o'zingiz kiritgan, oxirgi 2 kundagi yozuvni o'chira olasiz."
            )
        deleted = S.delete_operation(op, by_user=request.user)
        E.operation_deleted(deleted, f"{request.user.name or request.user.phone} (sayt)")
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None):
        require_perm(request.user, "accounting.delete_operation", VIEW_ALL)
        op = Operation.objects.filter(pk=pk, is_deleted=True).first()
        if not op:
            raise NotFound()
        S.restore_operation(op, by_user=request.user)
        return Response(OperationSerializer(Operation.objects.get(pk=op.pk)).data)

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        """Who edited / deleted / restored this row, and what changed."""
        op = Operation.objects.filter(pk=pk).first()
        if not op:
            raise NotFound()
        only = scoped_member(request)
        if only and op.member_id != only.pk:
            raise NotFound()
        return Response(
            [
                {
                    "id": c.id,
                    "action": c.action,
                    "action_label": c.get_action_display(),
                    "at": c.at,
                    "by": c.by_name,
                    "via": c.via,
                    "changes": c.changes,
                }
                for c in op.changes.all()
            ]
        )

    @action(detail=True, methods=["get"])
    def receipt(self, request, pk=None):
        op = self.get_object()
        if not op.receipt_file_id:
            raise NotFound("Chek yo'q.")
        got = fetch_file(op.receipt_file_id)
        if not got:
            raise NotFound("Chekni Telegram'dan olib bo'lmadi.")
        resp = HttpResponse(got[0], content_type=got[1])
        resp["Cache-Control"] = "private, max-age=86400"
        return resp

    @action(detail=False, methods=["post"])
    def transfer(self, request):
        require_perm(request.user, "accounting.add_operation")
        s = TransferSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        only = scoped_member(request)
        if only and d["sender"].pk != only.pk:
            raise PermissionDenied("Faqat o'z hamyoningizdan bera olasiz.")
        author = acting_member(request)
        out, inc = S.create_transfer(
            sender=d["sender"],
            receiver=d["receiver"],
            amount=d["amount"],
            comment=d["comment"],
            author=author,
            source="site",
            site_user=request.user,
        )
        E.transfer_created(out, inc, author)
        return Response(OperationSerializer([out, inc], many=True).data, status=201)

    @action(detail=False, methods=["get"])
    def stats(self, request):
        """Totals for the current filter (what the list shows)."""
        qs = self.filter_queryset(self.get_queryset())
        inc = exp = 0
        for kind, amount in qs.values_list("kind", "amount"):
            if kind == "income":
                inc += amount
            else:
                exp += amount
        return Response({"income": f(inc), "expense": f(exp), "count": qs.count()})


# ===================================================================== dashboard / wallets / orders
def _period(request) -> tuple[date, date]:
    start, end = date_range(request.query_params)
    if not start and not end:
        start, end = month_bounds(today().strftime("%Y-%m"))
    return start or date(2000, 1, 1), end or today()


def _items(items):
    return [
        {
            "code": i["code"],
            "name": i["name"],
            "emoji": i["emoji"],
            "color": i["color"],
            "amount": f(i["sum"]),
            "count": i["n"],
        }
        for i in items
    ]


class FinanceSummaryView(APIView):
    """«Xulosa»: cards, by category, salaries, 12 months — for a period (and a member)."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        require_perm(request.user, ACC + "view_finance_summary")
        start, end = _period(request)
        member = scoped_member(request)
        mid = int_param(request.query_params, "member")
        if mid and not member:
            member = TelegramMember.objects.filter(pk=mid).first()
        sm = S.summary(start, end, member)
        months = S.months_series(member, 12)
        # company-wide pay is the worker card's data: a scoped user keeps his own wallet's
        hide_pay = request.user.has_perm(VIEW_ALL) and not request.user.has_perm(
            ACC + "view_worker_card"
        )
        return Response(
            {
                "date_from": start,
                "date_to": end,
                "member": MemberPublicSerializer(member).data if member else None,
                "expense": f(sm["expense"]),
                "income": f(sm["income"]),
                "balance": f(sm["balance"]),
                "given_to_staff": f(sm["given_to_staff"]),
                "boss_personal": f(sm["boss_personal"]),
                "home": f(sm["home"]),
                "transfers": f(sm["transfers"]),
                "refund": f(sm["refund"]),
                "count": sm["count"],
                "expense_by_category": _items(sm["expense_by_category"]),
                "income_by_category": _items(sm["income_by_category"]),
                "salary_by_worker": (
                    []
                    if hide_pay
                    else [{"name": n, "amount": f(v)} for n, v in sm["salary_by_worker"]]
                ),
                "months": [
                    {
                        "month": x["month"],
                        "label": x["label"],
                        "income": f(x["income"]),
                        "expense": f(x["expense"]),
                    }
                    for x in months
                ],
                "wallet_balance": f(S.balance(member)) if member else None,
                "usd_rate": f(S.usd_rate()),
            }
        )


class WorkerCardView(APIView):
    """«👷 Ishchi kartasi»: the worker list for a period and, with ?worker=, one worker's
    advances / salaries, who paid them and every payment. Company-wide pay, so only
    for those who see every wallet."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        require_perm(request.user, ACC + "view_worker_card", VIEW_ALL)
        start, end = _period(request)
        workers = [{**w, "total": f(w["total"])} for w in S.worker_list(start, end)]
        name = str(request.query_params.get("worker") or "").strip()
        card = None
        if name:
            c = S.worker_card(name, start, end)
            card = {
                **{
                    k: c[k]
                    for k in (
                        "worker_id",
                        "pay_day",
                        "template_name",
                        "name",
                        "group",
                        "position",
                        "in_catalog",
                        "is_boss",
                        "count",
                    )
                },
                **{k: f(c[k]) for k in ("advance", "salary", "home", "other", "total", "all_time")},
                "last_date": c["last_date"],
                "by_giver": [
                    {"name": g["name"], "amount": f(g["sum"]), "count": g["count"]}
                    for g in c["by_giver"]
                ],
                "rows": [
                    {
                        "id": t.id,
                        "number": t.number,
                        "date": t.date,
                        "time": t.time.strftime("%H:%M") if t.time else "",
                        "amount": f(t.amount),
                        "currency": t.currency,
                        "orig_amount": f(t.orig_amount) if t.orig_amount is not None else None,
                        "member": t.member.name,
                        "comment": t.comment,
                        "pay_type": t.pay_type,
                    }
                    for t in c["rows"]
                ],
            }
        return Response({"date_from": start, "date_to": end, "workers": workers, "card": card})


class WalletsView(APIView):
    permission_classes = [IsStaffUser]

    def get(self, request):
        require_perm(request.user, ACC + "view_finance_wallets")
        only = scoped_member(request)
        start, end = _period(request)
        bal = S.balances()
        rep_month = S.month_for_report()
        reported = set(
            MonthReport.objects.filter(month=rep_month).values_list("member_id", flat=True)
        )
        rows = []
        members = [only] if only else S.wallets()
        # the «Xulosa» wallet table of code.txt: given = every kirim, spent = chiqim
        # without transfers to colleagues
        per = {
            r["member_id"]: r
            for r in Operation.objects.filter(
                is_deleted=False, date__gte=start, date__lte=end, member__in=members
            )
            .values("member_id")
            .annotate(
                inc=Sum("amount", filter=Q(kind="income")),
                exp=Sum("amount", filter=Q(kind="expense") & ~Q(category__code="otkazma")),
            )
        }
        last = dict(
            Operation.objects.filter(is_deleted=False, member__in=members)
            .values("member_id")
            .annotate(d=Max("date"))
            .values_list("member_id", "d")
        )
        for m in members:
            p = per.get(m.id, {})
            rows.append(
                {
                    "member": MemberPublicSerializer(m).data,
                    "balance": f(bal.get(m.id, 0)),
                    "period_income": f(p.get("inc")),
                    "period_expense": f(p.get("exp")),
                    "last_day": last.get(m.id),
                    "report_month": rep_month,
                    "report_submitted": m.id in reported,
                }
            )
        staff_total = sum(r["balance"] for r in rows if r["member"]["role"] == TelegramRole.STAFF)
        # owner's rule: the boss's wallet is the company cash
        cash_total = sum(r["balance"] for r in rows if r["member"]["role"] == TelegramRole.ADMIN)
        return Response(
            {"results": rows, "staff_total": f(staff_total), "cash_total": f(cash_total)}
        )


def _cat_names(codes) -> dict:
    """{code: (name, emoji)} for an order's spending categories (+ the warehouse pseudo one)."""
    names = {
        c.code: (c.name, c.emoji)
        for c in FinanceCategory.objects.filter(code__in=[c for c in codes if c != WAREHOUSE_CAT])
    }
    names[WAREHOUSE_CAT] = (WAREHOUSE_CAT_NAME, WAREHOUSE_CAT_EMOJI)
    return names


def _order_row(info, st, names: dict | None = None, share=None) -> dict:
    """`share`: the order's OrderOverhead (stage 3) — the net profit takes it off."""
    if names is None:
        names = _cat_names(st["cats"])
    cancelled = bool(info.order is not None and info.order.status == "cancelled")
    # a cancelled order sold nothing: no profit figure (its result is on the «Foyda» page)
    profit = info.price_uzs - st["spent"] if info.price_uzs and not cancelled else None
    overhead = share.amount if share is not None else None
    return {
        "ref": info.ref,
        "client": info.client,
        "phone": info.phone,
        "bucket": info.bucket,
        "status_label": info.status_label,
        "order_id": info.order.id if info.order else None,
        "manual": bool(info.manual),
        "total": f(info.total),
        "currency": info.currency,
        "paid": None if info.paid is None else f(info.paid),
        "rest": None if info.rest is None else f(info.rest),
        "price_uzs": f(info.price_uzs),
        "spent": f(st["spent"]),
        "warehouse_spent": f(st.get("warehouse") or 0),
        # part of «spent» taken on credit and not paid yet («Qarzlar»)
        "debt_unpaid": f(st.get("debt") or 0),
        "collected": f(st["collected"]),
        # a cancelled order: the client's prepayment given back (lowers `collected`)
        "cancelled": cancelled,
        "refunded": f(st.get("refunded") or 0),
        "profit": None if profit is None else f(profit),
        # stage 3: the share of the overhead fixed on its Готов day (None before / not yet)
        "overhead": None if overhead is None else f(overhead),
        "overhead_rate": None if share is None else float(share.rate),
        "net_profit": None if profit is None or overhead is None else f(profit - overhead),
        "spent_percent": (
            round(float(st["spent"] * 100 / info.price_uzs)) if info.price_uzs else None
        ),
        "end_date": info.end_date,
        "ready_date": info.ready_date,
        "by_category": [
            {
                "code": k,
                "amount": f(v),
                "name": names.get(k, (k, ""))[0],
                "emoji": names.get(k, (k, ""))[1],
            }
            for k, v in sorted(st["cats"].items(), key=lambda kv: -kv[1])
        ],
    }


class FinanceOrdersView(APIView):
    """Money per order: spent (bot/site expenses), collected, contract, profit."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        require_perm(request.user, ACC + "view_finance_orders", VIEW_ALL)
        p = request.query_params
        buckets = (p.get("bucket") or "jarayonda,yangi,kutish,yakun").split(",")
        refs = []
        infos = {i.ref: i for i in S.open_orders(buckets)}
        if p.get("with_ops") == "1" or "tugadi" in buckets:
            booked = set(
                Operation.objects.filter(is_deleted=False)
                .exclude(order_ref="")
                .values_list("order_ref", flat=True)
                .distinct()
            ) - set(infos)
            from warehouse.services import allocation_refs

            booked |= allocation_refs() - set(infos)
            from payroll.services import cost_refs

            booked |= cost_refs() - set(infos)
            for ref, info in S.order_infos(booked).items():
                if info.bucket in buckets:
                    infos[ref] = info
        q = (p.get("search") or "").strip().lower()
        chosen = [i for i in infos.values() if not q or q in i.ref.lower() or q in i.client.lower()]
        stats = S.order_stats_bulk([i.ref for i in chosen])
        empty = {"spent": S.ZERO, "collected": S.ZERO, "cats": {}}
        names = _cat_names({c for st in stats.values() for c in st["cats"]})
        from accounting.overhead import shares

        parts = shares([i.ref for i in chosen])
        for info in chosen:
            refs.append(_order_row(info, stats.get(info.ref, empty), names, parts.get(info.ref)))
        refs.sort(
            key=lambda r: (
                not r["ref"].isdigit(),
                -(int(r["ref"]) if r["ref"].isdigit() else 0),
                r["ref"],
            )
        )
        return Response({"results": refs})


# ===================================================================== debts («Qarzlar»)
class DebtModelPermissions(ModelPermissions):
    """view/add/change/delete_debt. The view's get_queryset is row-scoped (it raises for an
    unlinked user), so DRF must not call it during the permission check."""

    def _queryset(self, view):
        return Debt.objects.none()


def _op_ser(request, many=False):
    """Full operation rows only for view_operation holders; a debt page shows the rest a
    trimmed row."""
    full = request.user.has_perm(ACC + "view_operation")
    cls = OperationSerializer if full else OperationBriefSerializer
    return lambda obj: cls(obj, many=many)


class DebtViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """Owner's rule: a staff member sees / pays only the debts he wrote himself; users
    with view_all_operations see all. Paying books an expense in the chosen wallet,
    scoped like OperationViewSet.create."""

    permission_classes = [DebtModelPermissions]
    queryset = Debt.objects.none()
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        p = self.request.query_params
        status = p.get("status", "open") if self.action == "list" else "all"
        qs = S.debts_qs(status, scoped_member(self.request))
        if p.get("order_ref"):
            qs = S.debts_with_order(qs, p["order_ref"])
        if self.action != "list":
            return qs
        q = (p.get("search") or "").strip()
        if q:
            qs = qs.filter(
                Q(creditor__icontains=q)
                | Q(item__icontains=q)
                | S.debt_order_q(q, contains=True)
                | Q(comment__icontains=q)
            )
        if status == "open":
            return qs.order_by("date", "number")
        if status == "closed":
            return qs.order_by("-closed_at", "-number")
        return qs.order_by("-date", "-number")

    def _rows(self, debts) -> list[dict]:
        return debt_rows(debts)

    def _one(self, pk) -> dict:
        d = S.debts_qs("all").get(pk=pk)
        return self._rows([d])[0]

    def _admin(self, request) -> bool:
        return request.user.has_perm(VIEW_ALL)

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        rows = self._rows(page)
        me, admin = acting_member(request), self._admin(request)
        perm = request.user.has_perm("accounting.delete_debt")
        for row, d in zip(rows, page):
            row["can_delete"] = perm and S.can_delete_debt(me, d, admin)
        return self.get_paginated_response(rows)

    def retrieve(self, request, *args, **kwargs):
        d = self.get_object()
        row = self._rows([d])[0]
        pays = (
            d.payments.filter(is_deleted=False)
            .select_related("member", "author", "site_user", "category", "pair", "debt")
            .prefetch_related(
                Prefetch("pair_of", queryset=Operation.objects.only("id", "number", "pair_id"))
            )
            .order_by("date", "number")
        )
        row["payments"] = _op_ser(request, many=True)(pays).data
        me, admin = acting_member(request), self._admin(request)
        can = S.can_modify_debt(me, d, admin)
        row["can_change"] = can and request.user.has_perm("accounting.change_debt")
        row["can_delete"] = request.user.has_perm("accounting.delete_debt") and S.can_delete_debt(
            me, d, admin
        )
        return Response(row)

    def create(self, request, *args, **kwargs):
        s = DebtWriteSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        only = scoped_member(request)
        me = acting_member(request)
        if only and not only.has_wallet:
            raise ValidationError({"detail": "Sizning hamyoningiz yo'q."})
        debt = S.create_debt(
            creditor=d["creditor"],
            item=d["item"],
            category_code=d["category_code"],
            order_ref=d.get("order_ref", ""),
            allocations=d.get("allocations"),
            currency=d["currency"],
            amount=d.get("amount"),
            orig_amount=d.get("orig_amount"),
            on_date=d.get("date"),
            comment=d.get("comment", ""),
            created_by=me,
            site_user=request.user,
            source="site",
            actor_admin=only is None,
        )
        return Response(self._one(debt.pk), status=201)

    def partial_update(self, request, *args, **kwargs):
        debt = self.get_object()
        s = DebtUpdateSerializer(data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        only = scoped_member(request)
        if not S.can_modify_debt(acting_member(request), debt, only is None):
            raise PermissionDenied(
                "Faqat o'zingiz kiritgan, oxirgi 2 kundagi qarzni o'zgartira olasiz."
            )
        S.update_debt(debt, dict(s.validated_data), actor_admin=only is None)
        return Response(self._one(debt.pk))

    def destroy(self, request, *args, **kwargs):
        debt = self.get_object()
        S.delete_debt_by(debt, acting_member(request), self._admin(request), by_user=request.user)
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def pay(self, request, pk=None):
        require_perm(request.user, "accounting.add_debt")
        debt = self.get_object()
        s = DebtPaySerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        only = scoped_member(request)
        author = acting_member(request)
        # owner's rule: a debt is paid only from the payer's own wallet, whoever they are
        if not author:
            raise PermissionDenied(
                "Profilingiz Telegram a'zoga ulanmagan — qarzni o'z hamyoningizdan to'lash uchun "
                "avval ulang."
            )
        if d["member"].pk != author.pk:
            raise PermissionDenied("Faqat o'z hamyoningizdan to'lay olasiz.")
        if not d["member"].has_wallet:
            raise ValidationError({"member": f"{d['member'].name}ning hamyoni yo'q."})
        with transaction.atomic():
            _, ops = S.pay_debt_legs(
                debt,
                payer=d["member"],
                author=author,
                allocation=d.get("allocation"),
                amount=d.get("amount"),
                on_date=d.get("date"),
                site_user=request.user,
                source="site",
                actor_admin=only is None,
            )
        for op in ops:
            E.operation_created(op, author=author, from_site=True)
        by_pk = {
            o.pk: o
            for o in Operation.objects.select_related(
                "member", "author", "site_user", "category", "pair", "debt"
            ).filter(pk__in=[o.pk for o in ops])
        }
        rows = _op_ser(request, many=True)([by_pk[o.pk] for o in ops]).data
        return Response({"debt": self._one(debt.pk), "operation": rows[0], "operations": rows})

    @action(detail=False, methods=["get"])
    def stats(self, request):
        st = S.debt_stats(scoped_member(request))
        return Response(
            {
                "open_count": st["open_count"],
                "open_uzs": str(st["open_uzs"]),
                "open_usd": str(st["open_usd"]),
            }
        )


def _order_debts(request, info) -> list[dict]:
    """The order page's debts: only THIS order's share of each (siblings of a split debt
    are not exposed). Row-scoped like the debts list: without VIEW_ALL only the debts the
    acting member wrote, nothing for a user not linked to a member (the page itself stays
    open, unlike scoped_member())."""
    owner = None
    if not request.user.has_perm(VIEW_ALL):
        owner = acting_member(request)
        if owner is None:
            return []
    qs = S.debts_with_order(S.debts_qs("all", owner), info.ref).order_by("date", "number")
    out = []
    for row in debt_rows(qs):
        mine = next((a for a in row["allocations"] if a["order_ref"] == info.ref), None)
        split = len(row["allocations"]) > 1
        row["debt_total"] = row["total"]
        row["is_split"] = split
        if mine:
            row["share_status"] = "closed" if S.D(mine["remaining"]) <= 0 else "open"
            if split:
                share = S.D(mine["amount"])
                if row["currency"] == "USD":
                    row["orig_amount"] = mine["amount"]
                    row["amount"] = str(S.q2(round(share * S.D(row["rate"]))))
                else:
                    row["amount"] = mine["amount"]
                row["total"], row["paid"], row["remaining"] = (
                    mine["amount"],
                    mine["paid"],
                    mine["remaining"],
                )
                row["order_ref"], row["client"] = info.ref, info.client
                row["allocations"] = [mine]
        else:
            row["share_status"] = row["status"]
        out.append(row)
    return out


class FinanceOrderDetailView(APIView):
    permission_classes = [IsStaffUser]

    def get(self, request, ref):
        require_perm(request.user, ACC + "view_finance_orders", VIEW_ALL)
        u = request.user
        info = S.order_info(ref)
        if not info:
            raise NotFound("Buyurtma topilmadi.")
        st = S.order_stats(info.ref)
        from accounting.overhead import shares

        row = _order_row(info, st, share=shares([info.ref]).get(info.ref))
        can_ops = u.has_perm(ACC + "view_operation")
        row["operations"] = OperationSerializer(st["rows"], many=True).data if can_ops else []
        row["debts"] = _order_debts(request, info) if u.has_perm(ACC + "view_debt") else []
        row["warehouse"] = [
            {**r, "quantity": f(r["quantity"]), "total": f(r["total"])}
            for r in st["warehouse_rows"]
        ]
        # approved salary sheets booked on this ID (payroll stage 2): who earned how much
        # is shown only to those who may open the sheets (the total stays in «spent»)
        row["payroll"] = (
            [{**r, "amount": f(r["amount"])} for r in st.get("payroll_rows", [])]
            if u.has_perm("payroll.view_salarysheet")
            else []
        )
        bn = (
            OrderBonus.objects.filter(order_ref=info.ref).first()
            if u.has_perm(ACC + "view_order_bonus_line")
            else None
        )
        row["bonus"] = OrderBonusSerializer(bn).data if bn else None
        return Response(row)


def _money_rows(rows: list[dict]) -> list[dict]:
    return [{k: (f(v) if isinstance(v, Decimal) else v) for k, v in r.items()} for r in rows]


class OverheadView(APIView):
    """Stage 3 «Foyda»: umumiy xarajat by month against the shares the orders took, the
    current rate and the profit that may be taken out (accounting/overhead.py)."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        require_perm(request.user, ACC + "view_finance_summary", VIEW_ALL)
        from accounting import overhead as OH

        months = min(max(int_param(request.query_params, "months") or 6, 1), 24)
        rep = OH.report(months)
        r, pool = rep["rate"], rep["pool"]
        return Response(
            {
                "since": rep["since"],
                "rate": {
                    "months": r["months"],
                    "overhead": f(r["overhead"]),
                    "sales": f(r["sales"]),
                    "rate": float(r["rate"]),
                },
                "months": [
                    {
                        **{k: m[k] for k in ("month", "label", "counted")},
                        "total": f(m["total"]),
                        "allocated": f(m["allocated"]),
                        "difference": f(m["difference"]),
                        "sales": f(m["sales"]),
                        "parts": _money_rows(m["parts"]),
                        "sheets": _money_rows(m["sheets"]),
                    }
                    for m in rep["months"]
                ],
                "pool": {
                    **{k: f(pool[k]) for k in ("gross", "overhead", "withdrawn", "available")},
                    "paid_orders": _money_rows(pool["paid_orders"]),
                    "waiting": _money_rows(pool["waiting"]),
                    "cancelled": _money_rows(pool["cancelled"]),
                },
                "can_withdraw": request.user.has_perm(ACC + "withdraw_profit")
                and acting_member(request) is not None,
                # owner's rule: profit is taken out of the boss's OWN wallet only
                "wallets": [
                    {"id": m.pk, "name": m.name, "balance": f(S.balance(m))}
                    for m in [acting_member(request)]
                    if m is not None and request.user.has_perm(ACC + "withdraw_profit")
                ],
            }
        )


class ProfitWithdrawView(APIView):
    """«Foyda yechish»: an expense in «💰 Foyda yechish» from a boss wallet."""

    permission_classes = [IsStaffUser]

    def post(self, request):
        require_perm(request.user, ACC + "withdraw_profit")
        from accounting import overhead as OH

        # owner's rule: only out of the acting person's own wallet
        member = acting_member(request)
        if member is None:
            raise PermissionDenied(
                "Profilingiz Telegram a'zoga ulanmagan — foyda o'z hamyoningizdan yechiladi."
            )
        asked = int_param(request.data, "member")
        if asked is not None and asked != member.pk:
            raise PermissionDenied("Foyda faqat o'z hamyoningizdan yechiladi.")
        try:
            amount = Decimal(str(request.data.get("amount") or "0"))
        except ArithmeticError:
            amount = Decimal("NaN")
        if not amount.is_finite() or abs(amount) > OH.MAX_WITHDRAW:
            raise ValidationError({"amount": "Summa noto'g'ri."})
        op = OH.withdraw_profit(
            member, amount, comment=str(request.data.get("comment") or ""), site_user=request.user
        )
        return Response({"number": op.number, "amount": f(op.amount)}, status=201)


class FinanceOrderOptionsView(APIView):
    """Order picker for the operation form (same lists as the bot keyboards)."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        require_any_perm(request.user, ACC + "view_operation", ACC + "view_debt")
        buckets = (request.query_params.get("bucket") or "jarayonda,yangi,kutish,yakun").split(",")
        return Response(
            [{"ref": i.ref, "client": i.client, "bucket": i.bucket} for i in S.open_orders(buckets)]
        )


class ChecksView(APIView):
    permission_classes = [IsStaffUser]

    def get(self, request):
        require_perm(request.user, ACC + "view_finance_checks", VIEW_ALL)
        return Response(S.checks())


class ExportView(APIView):
    permission_classes = [IsStaffUser]

    def get(self, request):
        require_perm(
            request.user,
            ACC + "view_finance_summary",
            ACC + "view_operation",
            ACC + "view_finance_checks",
            ACC + "view_worker_card",
            ACC + "view_finance_wallets",
            VIEW_ALL,
        )
        start, end = _period(request)
        content = build_xlsx(start, end)
        resp = HttpResponse(
            content,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = (
            f'attachment; filename="SerMebel_{start:%Y-%m-%d}_{end:%Y-%m-%d}.xlsx"'
        )
        return resp


class FinanceOptionsView(APIView):
    """Read-only lists the finance forms need (categories, USD rate, wallet members,
    workers, cars), so a form does not borrow the Settings permissions. Members and the
    worker / car names are cut to what the caller may use them for."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        u = request.user
        require_any_perm(
            u,
            ACC + "view_operation",
            ACC + "view_debt",
            ACC + "view_finance_summary",
            ACC + "view_finance_orders",
            ACC + "view_monthreport",
        )
        members, workers, cars = [], [], []
        cats = FinanceCategory.objects.prefetch_related("members")
        if not u.has_perm(VIEW_ALL):
            cats = cats.filter(admin_only=False)  # staff never saw these (categories CRUD 403)
        if u.has_perm(VIEW_ALL):
            members = [
                {"id": m.id, "name": m.name, "role": m.role, "has_wallet": m.has_wallet}
                for m in TelegramMember.objects.select_related("user").order_by("role", "name")
            ]
        if u.has_perm(ACC + "add_operation") or u.has_perm(ACC + "change_operation"):
            workers = [
                {"name": w.name, "is_active": w.is_active, "is_boss": w.is_boss}
                for w in Worker.objects.only("name", "is_active", "is_boss")
            ]
            cars = [
                {"name": c.name, "is_active": c.is_active}
                for c in FinanceCar.objects.only("name", "is_active")
            ]
        return Response(
            {
                "categories": FinanceCategorySerializer(cats, many=True).data,
                "usd_rate": f(S.usd_rate()),
                "members": members,
                "workers": workers,
                "cars": cars,
            }
        )


SETTING_KEYS = [
    "FIN_REMINDER_HOUR",
    "FIN_ADMIN_REPORT_HOUR",
    "FIN_MONTH_END_DAYS",
    "FIN_WARN_PERCENT",
    "FIN_USD_RATE",
    "FIN_CHANNEL_ID",
    "FIN_READY_DAYS",
    "FIN_BONUS_SINCE",
    "FIN_WARRANTY_SINCE",
    "FIN_BOSS_SALARY",
    "FIN_OVERHEAD_SINCE",
]


SETTING_RANGES = {
    "FIN_REMINDER_HOUR": (0, 23),
    "FIN_ADMIN_REPORT_HOUR": (0, 23),
    "FIN_MONTH_END_DAYS": (1, 15),
    "FIN_WARN_PERCENT": (1, 100),
    "FIN_USD_RATE": (0, 1_000_000),
    "FIN_READY_DAYS": (1, 365),
    "FIN_BOSS_SALARY": (0, 10_000_000_000),
}


class FinanceSettingsView(APIView):
    permission_classes = [ModelPermissions]
    queryset = FinanceCategory.objects.none()

    def get(self, request):
        data = {k: getattr(config, k) for k in SETTING_KEYS}
        data["usd_rate_effective"] = f(S.usd_rate())
        return Response(data)

    def patch(self, request):
        require_perm(request.user, "accounting.change_financecategory")
        types = {k: type(settings.CONSTANCE_CONFIG[k][0]) for k in SETTING_KEYS}
        clean = {}
        for k, v in request.data.items():
            if k not in SETTING_KEYS:
                raise ValidationError({k: "Noma'lum sozlama."})
            try:
                value = types[k](v if v is not None else types[k]())
            except (TypeError, ValueError):
                raise ValidationError({k: "Noto'g'ri qiymat."})
            lo_hi = SETTING_RANGES.get(k)
            if lo_hi and not lo_hi[0] <= value <= lo_hi[1]:
                raise ValidationError({k: f"{lo_hi[0]} dan {lo_hi[1]} gacha bo'lishi kerak."})
            if k in ("FIN_BONUS_SINCE", "FIN_WARRANTY_SINCE", "FIN_OVERHEAD_SINCE") and value:
                try:
                    date.fromisoformat(value)
                except ValueError:
                    raise ValidationError({k: "Sana YYYY-MM-DD formatida bo'lishi kerak."})
            clean[k] = value
        for k, value in clean.items():
            setattr(config, k, value)
        if clean.keys() & {"FIN_REMINDER_HOUR", "FIN_ADMIN_REPORT_HOUR"}:
            sync_periodic_tasks()
        return self.get(request)


# ===================================================================== reports, requests, bonus & tasks
class MonthReportViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = MonthReportSerializer
    permission_classes = [ModelPermissions]

    def get_queryset(self):
        qs = MonthReport.objects.select_related("member")
        only = scoped_member(self.request)
        if only:
            qs = qs.filter(member=only)
        if self.request.query_params.get("month"):
            qs = qs.filter(month=self.request.query_params["month"])
        return qs

    @action(detail=False, methods=["get"])
    def preview(self, request):
        """What «📤 Oylik hisob» would submit for a member and month."""
        require_perm(request.user, ACC + "add_monthreport")
        only = scoped_member(request)
        mid = int_param(request.query_params, "member")
        member = only or TelegramMember.objects.filter(pk=mid).first()
        if not member:
            raise ValidationError({"member": "Xodimni tanlang."})
        ym = request.query_params.get("month") or S.month_for_report()
        sm = S.month_summary(member, ym)
        return Response(
            {
                k: (f(v) if k in ("opening", "income", "expense", "closing") else v)
                for k, v in sm.items()
            }
        )

    @action(detail=False, methods=["post"])
    def submit(self, request):
        require_perm(request.user, "accounting.add_monthreport")
        only = scoped_member(request)
        member = only or TelegramMember.objects.filter(pk=request.data.get("member")).first()
        if not member:
            raise ValidationError({"member": "Xodimni tanlang."})
        rep = S.submit_month(
            member, request.data.get("month") or S.month_for_report(), request.data.get("note", "")
        )
        return Response(MonthReportSerializer(rep).data, status=201)


class MoneyRequestViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = MoneyRequestSerializer
    permission_classes = [ModelPermissions]

    def get_queryset(self):
        qs = MoneyRequest.objects.select_related("member", "answered_by", "operation")
        only = scoped_member(self.request)
        if only:
            qs = qs.filter(member=only)
        if self.request.query_params.get("status"):
            qs = qs.filter(status=self.request.query_params["status"])
        return qs

    def _req(self, pk):
        req = self.get_queryset().filter(pk=pk).first()
        if not req:
            raise NotFound()
        return req

    @action(detail=True, methods=["post"])
    def give(self, request, pk=None):
        require_perm(request.user, "accounting.change_moneyrequest", VIEW_ALL)
        req = self._req(pk)
        m = S.request_amount(req, request.data.get("amount"))
        op = S.give_request(req, acting_member(request), m, site_user=request.user)
        req.refresh_from_db()
        # an answer given on the site is not announced in the channel (post_to_channel=false)
        E.request_answered(
            req, "given", f"{request.user.name or request.user.phone} (sayt)", True, op
        )
        return Response(MoneyRequestSerializer(req).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        require_perm(request.user, "accounting.change_moneyrequest", VIEW_ALL)
        req = S.reject_request(self._req(pk), acting_member(request))
        E.request_answered(
            req, "rejected", f"{request.user.name or request.user.phone} (sayt)", True
        )
        return Response(MoneyRequestSerializer(req).data)


class OrderBonusViewSet(mixins.ListModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    queryset = OrderBonus.objects.all()
    serializer_class = OrderBonusSerializer
    permission_classes = [ModelPermissions]
    search_fields = ["order_ref", "client"]
    http_method_names = ["get", "patch", "post", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        st = self.request.query_params.get("status")
        if st == "waiting":
            # money still to collect: shown whatever the period, however old the Готов
            return qs.filter(status=st)
        qs = qs.filter(status=st) if st else qs
        return apply_period(qs, "ready_date", self.request.query_params)

    @action(detail=False, methods=["get"])
    def unpaid(self, request):
        """«Kutilmoqda»: every Готов order whose rest is not collected yet (bonus tracked
        or not), with the count and the rest per currency."""
        rows = S.unpaid_ready_orders(request.query_params.get("search", ""))
        totals: dict[str, Decimal] = {}
        for r in rows:
            totals[r["currency"]] = totals.get(r["currency"], Decimal(0)) + r["rest"]
            r["total"], r["rest"] = str(r["total"]), str(r["rest"])
        return Response(
            {
                "count": len(rows),
                "rest": {cur: str(v) for cur, v in totals.items()},
                "results": rows,
            }
        )

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        """Close as fully paid (when the rest is 0 on the site), like «✅ Zakazni yopish»."""
        require_perm(request.user, "accounting.change_orderbonus")
        bn = self.get_object()
        if bn.status != "waiting":
            raise ServiceError("Bu bonus allaqachon yopilgan.")
        ms = S.money_state(bn)
        # Same as «✅ Zakazni yopish» in the bot: only when the client owes nothing.
        if ms["rest"] > S.bonus_tolerance(bn.currency):
            raise ServiceError(
                "Qoldiq hali 0 emas — zakazni faqat qoldiq 0 bo'lganda yopish mumkin."
            )
        bn = S.bonus_finish(bn, f"Yopdi: {request.user.name or request.user.phone} (sayt)")
        E.bonus_done(bn)
        return Response(OrderBonusSerializer(bn).data)


class WarrantyLetterViewSet(
    mixins.ListModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet
):
    queryset = WarrantyLetter.objects.all()
    serializer_class = WarrantyLetterSerializer
    permission_classes = [ModelPermissions]
    search_fields = ["order_ref", "client"]
    http_method_names = ["get", "patch", "post", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        g = self.request.query_params.get("given")
        qs = qs.filter(given=g == "1") if g in ("0", "1") else qs
        return apply_period(qs, "ready_date", self.request.query_params)

    @action(detail=True, methods=["post"])
    def give(self, request, pk=None):
        require_perm(request.user, "accounting.change_warrantyletter")
        w = S.warranty_give(
            self.get_object().order_ref, request.user.name or str(request.user.phone)
        )
        return Response(WarrantyLetterSerializer(w).data)


class SiteEntryTaskViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    queryset = SiteEntryTask.objects.all()
    serializer_class = SiteEntryTaskSerializer
    permission_classes = [ModelPermissions]

    def get_queryset(self):
        qs = super().get_queryset()
        d = self.request.query_params.get("done")
        qs = qs.filter(is_done=d == "1") if d in ("0", "1") else qs
        return apply_period(qs, "date", self.request.query_params)

    @action(detail=True, methods=["post"])
    def done(self, request, pk=None):
        require_perm(request.user, "accounting.change_siteentrytask")
        task = S.site_entry_done(self.get_object(), request.user.name or str(request.user.phone))
        E.site_entry_done(task, f"{task.done_by} (sayt)")
        return Response(SiteEntryTaskSerializer(task).data)


class ClientFeedbackViewSet(
    mixins.ListModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet
):
    queryset = ClientFeedback.objects.all()
    serializer_class = ClientFeedbackSerializer
    permission_classes = [ModelPermissions]
    search_fields = ["order_ref", "client"]
    http_method_names = ["get", "patch", "post", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        st = self.request.query_params.get("status")
        qs = qs.filter(status=st) if st else qs
        return apply_period(qs, "ready_date", self.request.query_params)

    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser, FormParser])
    def receive(self, request, pk=None):
        """«✅ Fikr olindi» on the site — the bot's «📝 Fikr oldim» without the bot: the
        feedback text and/or a screenshot (optional: the feedback may be taken by phone).
        Moves the row to «Olindi» and tells the admins like the bot does."""
        require_perm(request.user, "accounting.change_clientfeedback")
        fb = self.get_object()
        text = str(request.data.get("text") or "").strip()
        upload = request.FILES.get("file")
        if not text and not upload:
            raise ServiceError("Mijoz fikrini yozing yoki skrinshot yuklang.", "text")
        ext = ""
        if upload:
            if not (upload.content_type or "").startswith("image/"):
                raise ServiceError("Skrinshot rasm bo'lishi kerak.", "file")
            if upload.size > FEEDBACK_MAX_FILE:
                raise ServiceError("Rasm juda katta (10 MB gacha).", "file")
            ext = upload.name.rsplit(".", 1)[-1] if "." in upload.name else ""
        name = request.user.name or str(request.user.phone)
        fb = S.receive_feedback_photo(
            fb.order_ref, name, text, "", upload.read() if upload else None, ext=ext
        )
        caption = fb.text or ("📷 Skrinshot saytga yuklandi" if upload else "")
        E.feedback_received(fb, f"{name} (sayt)", caption, fb.screenshot_file_id)
        return Response(ClientFeedbackSerializer(fb).data)


class HandoverView(APIView):
    """/topshiruv on the site: cash a worker collected and has not handed over yet."""

    permission_classes = [ModelPermissions]
    queryset = Operation.objects.none()

    def get(self, request):
        require_perm(request.user, VIEW_ALL)
        return Response(OperationSerializer(S.handover_pending(), many=True).data)

    def post(self, request):
        require_perm(request.user, VIEW_ALL, "accounting.change_operation")
        op = Operation.objects.filter(pk=request.data.get("operation")).first()
        if not op:
            raise NotFound()
        if request.data.get("action") == "drop":
            S.handover_drop(op, by_user=request.user)
        else:
            boss = acting_member(request)
            if not boss or not boss.is_admin:
                raise ServiceError(
                    "Qabul qilish uchun profilingiz Telegram'da «Rahbar» rolidagi a'zoga ulangan bo'lishi kerak."
                )
            S.handover_accept(op, boss)
        return Response(OperationSerializer(Operation.objects.get(pk=op.pk)).data)


class OrderAdvanceView(APIView):
    """«Avans tasdiqlash»: advances entered at order creation, waiting for the boss.
    GET ?status=pending|accepted|rejected|all; POST {advance, action: accept|reject,
    amount_text?} — accept books the money into the boss's cash."""

    permission_classes = [IsStaffUser]

    def get(self, request):
        from accounting.dto import advance_dto
        from accounting.models import OrderAdvance

        require_perm(request.user, ACC + "view_advances", VIEW_ALL)
        st = request.query_params.get("status") or "pending"
        qs = OrderAdvance.objects.select_related("order__client", "created_by")
        if st != "all":
            qs = qs.filter(status=st)
        return Response([advance_dto(a) for a in qs[:300]])

    def post(self, request):
        from accounting.dto import advance_dto
        from accounting.models import OrderAdvance

        require_perm(request.user, ACC + "change_advances", VIEW_ALL)
        adv = OrderAdvance.objects.filter(pk=request.data.get("advance")).first()
        if not adv:
            raise NotFound()
        boss = acting_member(request)
        if not boss or not boss.is_admin:
            raise ServiceError(
                "Tasdiqlash uchun profilingiz Telegram'da «Rahbar» rolidagi a'zoga ulangan bo'lishi kerak."
            )
        if request.data.get("action") == "reject":
            adv = S.advance_reject(adv, boss)
        else:
            text = str(request.data.get("amount_text") or "").strip() or None
            adv = S.advance_accept(adv, boss, text, by_user=request.user)
        return Response(advance_dto(adv))


class MeFinanceView(APIView):
    """Which Telegram member (if any) the logged-in user is — the SPA uses it to
    pre-select «my wallet»."""

    def get(self, request):
        if not is_staff(request.user):
            raise PermissionDenied()
        m = acting_member(request)
        return Response(
            {
                "member": TelegramMemberSerializer(m).data if m else None,
                "view_all": request.user.has_perm(VIEW_ALL),
                "balance": f(S.balance(m)) if m else None,
            }
        )
