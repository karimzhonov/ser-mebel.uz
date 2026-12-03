import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useGet } from "@/api/hooks";
import { useAuth } from "@/auth/AuthContext";
import { DateRangeFilter, iso, monthStartISO } from "@/components/DateRangeFilter";
import { Badge, Card, DataTable, Modal, PageHeader, SearchInput, Segmented, StatTile } from "@/components/ui";
import { date } from "@/lib/format";
import { useUrlState } from "@/lib/useUrlState";
import { CatLabel, inCur, som, useFinOptions } from "./shared";
import type { FinOrder, WalletRow } from "./types";

export function FinanceWalletsPage() {
  const nav = useNavigate();
  const { can } = useAuth();
  const { state, set } = useUrlState({ date_from: monthStartISO(), date_to: iso(new Date()) });
  const { data, isFetching } = useGet<{ results: WalletRow[]; staff_total: number; cash_total: number }>("/finance/wallets/", state);
  return (
    <div>
      <PageHeader title="Hamyonlar" subtitle="Har bir xodim qo'lidagi pul (Telegram botdagi «👛 Hamyonlar»)" />
      <div className="mb-4 flex flex-wrap items-center gap-3">
        <DateRangeFilter from={state.date_from} to={state.date_to} onChange={(date_from, date_to) => set({ date_from, date_to })} />
      </div>
      <div className="mb-4 grid gap-3 sm:grid-cols-3">
        <StatTile label="💼 Rahbar kassasida" value={som(data?.cash_total ?? 0)} tone={(data?.cash_total ?? 0) < 0 ? "danger" : "info"} hint="korxonaning umumiy kassasi" />
        <StatTile label="💰 Xodimlar qo'lida jami" value={som(data?.staff_total ?? 0)} tone="primary" />
        <StatTile label="🏦 Korxona puli jami" value={som((data?.cash_total ?? 0) + (data?.staff_total ?? 0))} tone="ok" hint="kassa + xodimlar qo'lidagi" />
      </div>
      <Card padded={false}>
        <DataTable
          rows={data?.results}
          loading={isFetching}
          rowKey={(r) => r.member.id}
          onRowClick={can("accounting.view_operation") ? (r) => nav(`/finance/operations?member=${r.member.id}&date_from=${state.date_from}&date_to=${state.date_to}`) : undefined}
          rowClassName={(r) => (r.balance < 0 && r.member.role !== "admin" ? "bg-rose-50/60 dark:bg-rose-500/5" : undefined)}
          columns={[
            {
              key: "n",
              header: "Xodim",
              cell: (r) => (
                <span className="font-medium">
                  {r.member.role === "admin" ? "💼 " : "👤 "}
                  {r.member.name}
                </span>
              ),
            },
            {
              key: "b",
              header: "Hamyonda",
              cell: (r) =>
                r.member.role === "admin" ? (
                  <span className={`font-semibold tabular-nums ${r.balance < 0 ? "text-rose-600" : ""}`}>
                    {som(r.balance)} <span className="muted text-xs font-normal">kassa</span>
                  </span>
                ) : (
                  <span className={`font-semibold tabular-nums ${r.balance < 0 ? "text-rose-600" : ""}`}>{som(r.balance)}</span>
                ),
            },
            { key: "i", header: "Davrda berildi", cell: (r) => <span className="tabular-nums">{som(r.period_income)}</span> },
            { key: "e", header: "Davrda sarfladi", cell: (r) => <span className="tabular-nums">{som(r.period_expense)}</span> },
            { key: "l", header: "Oxirgi yozuv", cell: (r) => date(r.last_day), hideOnMobile: true },
            {
              key: "r",
              header: "Oylik hisob",
              cell: (r) =>
                r.member.role === "admin" ? "—" : <Badge tone={r.report_submitted ? "ok" : "warn"}>{r.report_submitted ? "topshirdi" : "yo'q"} · {r.report_month}</Badge>,
              hideOnMobile: true,
            },
          ]}
        />
      </Card>
    </div>
  );
}

const BUCKETS = [
  { value: "jarayonda,yangi,kutish,yakun", label: "Faol" },
  { value: "jarayonda", label: "🧾 Ishda" },
  { value: "yangi", label: "🆕 Деталировка" },
  { value: "kutish", label: "⏳ Ожидание" },
  { value: "yakun", label: "✅ Готов (qoldiq)" },
  { value: "tugadi", label: "📁 Tugagan" },
];

export function FinanceOrdersPage() {
  const { state, set } = useUrlState({ bucket: BUCKETS[0].value, search: "" });
  const { data, isFetching } = useGet<{ results: FinOrder[] }>("/finance/orders/", { ...state, with_ops: "1" });
  const [open, setOpen] = useState<string | null>(null);
  return (
    <div>
      <PageHeader title="Buyurtmalar bo'yicha moliya" subtitle="Har bir zakazga sarflangan pul, mijozdan olingan, foyda va qoldiq" />
      <div className="mb-4">
        <Segmented value={state.bucket} onChange={(bucket) => set({ bucket })} options={BUCKETS} />
      </div>
      <Card padded={false}>
        <div className="border-b border-slate-100 p-4 dark:border-slate-800">
          <SearchInput value={state.search} onChange={(search) => set({ search })} placeholder="ID yoki mijoz" />
        </div>
        <DataTable
          rows={data?.results}
          loading={isFetching}
          rowKey={(r) => r.ref}
          onRowClick={(r) => setOpen(r.ref)}
          columns={[
            {
              key: "r",
              header: "Zakaz",
              cell: (r) => (
                <span>
                  <span className="font-semibold">{r.ref}</span> · {r.client}
                  {r.manual && <Badge className="ml-1">qo'lda</Badge>}
                  {r.cancelled && (
                    <Badge tone="danger" className="ml-1 md:hidden">
                      bekor
                    </Badge>
                  )}
                </span>
              ),
            },
            {
              key: "st",
              header: "Holat",
              cell: (r) => (r.cancelled ? <Badge tone="danger">Bekor qilingan</Badge> : <span className="text-sm">{r.status_label}</span>),
              hideOnMobile: true,
            },
            { key: "t", header: "Shartnoma", cell: (r) => <span className="tabular-nums">{r.total ? inCur(r.total, r.currency) : "—"}</span> },
            { key: "rest", header: "Mijoz qoldig'i", cell: (r) => <span className="tabular-nums">{r.rest === null ? "—" : inCur(r.rest, r.currency)}</span> },
            {
              key: "s",
              header: "Sarflandi",
              cell: (r) => (
                <span className="tabular-nums">
                  {som(r.spent)}
                  {r.spent_percent !== null && <span className={`ml-1 text-xs ${r.spent_percent > 80 ? "text-rose-600" : "muted"}`}>{r.spent_percent}%</span>}
                </span>
              ),
            },
            {
              key: "p",
              header: "Foyda",
              cell: (r) => (r.profit === null ? "—" : <span className={`font-semibold tabular-nums ${r.profit < 0 ? "text-rose-600" : "text-emerald-600"}`}>{som(r.profit)}</span>),
            },
          ]}
        />
      </Card>
      {open && <OrderModal refId={open} onClose={() => setOpen(null)} />}
    </div>
  );
}

function OrderModal({ refId, onClose }: { refId: string; onClose: () => void }) {
  const { data: o } = useGet<FinOrder>(`/finance/orders/${encodeURIComponent(refId)}/`);
  return (
    <Modal open onClose={onClose} title={o ? `🧾 ${o.ref} — ${o.client}` : refId} size="lg">
      {o && <OrderFinanceBody o={o} />}
    </Modal>
  );
}

/** The order's «Moliya» tab: same money picture as «Buyurtmalar moliyasi». */
export function OrderFinance({ orderNumber }: { orderNumber: number }) {
  const { data: o, isLoading } = useGet<FinOrder>(`/finance/orders/${orderNumber}/`);
  return (
    <Card title="Buyurtma moliyasi">
      {o ? <OrderFinanceBody o={o} /> : !isLoading && <p className="muted text-sm">Ma'lumot yo'q</p>}
    </Card>
  );
}

function OrderFinanceBody({ o }: { o: FinOrder }) {
  const { data: options } = useFinOptions();
  const byCode = Object.fromEntries((options?.categories ?? []).map((c) => [c.code, c]));
  return (
    <div className="space-y-4">
      {(o.cancelled || !!o.refunded) && (
        <div className="flex flex-wrap items-center gap-2 rounded-xl bg-rose-50 px-3 py-2 text-sm dark:bg-rose-500/10">
          {o.cancelled && <Badge tone="danger">Bekor qilingan</Badge>}
          {!!o.refunded && (
            <span>
              💸 Mijozga qaytarildi: <b className="tabular-nums">{som(o.refunded)}</b>
              <span className="muted"> (to'langan summadan ayirilgan)</span>
            </span>
          )}
          {o.cancelled && <span className="muted">Foyda/zarar «Foyda» sahifasida, bekor qilinganlar ro'yxatida.</span>}
        </div>
      )}
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <StatTile label="Shartnoma" value={o.total ? inCur(o.total, o.currency) : "—"} tone="primary" hint={o.currency === "USD" ? `≈ ${som(o.price_uzs)}` : undefined} />
        <StatTile label="Saytda olingan" value={o.paid === null ? "—" : inCur(o.paid, o.currency)} tone="ok" hint={o.rest !== null ? `qoldiq ${inCur(o.rest, o.currency)}` : undefined} />
        <StatTile label="Sarflandi" value={som(o.spent)} tone="danger" hint={[o.spent_percent !== null ? `${o.spent_percent}%` : "", o.debt_unpaid ? `shundan qarz ${som(o.debt_unpaid)}` : ""].filter(Boolean).join(" · ") || undefined} />
        <StatTile label={o.profit !== null && o.profit < 0 ? "Zarar" : "Foyda"} value={o.profit === null ? "—" : som(o.profit)} tone={o.profit !== null && o.profit < 0 ? "danger" : "ok"} />
      </div>
      {o.overhead != null && (
        <p className="text-sm">
          🏢 Umumiy xarajat ulushi: <b className="tabular-nums">{som(o.overhead)}</b>
          {o.overhead_rate != null && <span className="muted"> (stavka {(o.overhead_rate * 100).toFixed(1)}%)</span>}
          {o.net_profit != null && (
            <>
              {" "}· Sof foyda: <b className={o.net_profit < 0 ? "tabular-nums text-rose-600" : "tabular-nums text-emerald-700 dark:text-emerald-400"}>{som(o.net_profit)}</b>
            </>
          )}
        </p>
      )}
      {o.bonus && (
        <p className="text-sm">
          🎁 Bonus: <b>{o.bonus.status_label}</b> · Готов {date(o.bonus.ready_date)}
          {o.bonus.bonus && <> · {o.bonus.percent}% = {som(o.bonus.bonus)}</>}
        </p>
      )}
      {o.by_category.length > 0 && (
        <ul className="space-y-1 text-sm">
          {o.by_category.map((c) => (
            <li key={c.code} className="flex justify-between">
              {byCode[c.code] ? <CatLabel c={byCode[c.code]} /> : <span>{c.emoji} {c.name || c.code}</span>}
              <span className="tabular-nums">{som(c.amount)}</span>
            </li>
          ))}
        </ul>
      )}
      {o.warehouse && o.warehouse.length > 0 && (
        <div>
          <h4 className="mb-1 text-sm font-medium">📦 Ombordan berilgan</h4>
          <div className="divide-y divide-slate-100 text-sm dark:divide-slate-800">
            {o.warehouse.map((w) => (
              <div key={`${w.number}-${w.product}`} className="flex justify-between gap-3 py-2">
                <span>
                  <span className="muted">#{w.number} · {date(w.date)}</span> · {w.product} {w.quantity} {w.unit_label}
                </span>
                <span className="whitespace-nowrap tabular-nums text-rose-600">{som(w.total)}</span>
              </div>
            ))}
          </div>
        </div>
      )}
      {o.payroll && o.payroll.length > 0 && (
        <div>
          <h4 className="mb-1 text-sm font-medium">👷 Oylik varaqlaridan</h4>
          <div className="divide-y divide-slate-100 text-sm dark:divide-slate-800">
            {o.payroll.map((p) => (
              <div key={`${p.number}-${p.source}`} className="flex justify-between gap-3 py-2">
                <span>
                  <Link to={`/finance/salary/${p.sheet_id}`} className="text-brand-600 hover:underline">
                    №{p.number}
                  </Link>{" "}
                  · {p.month} · {p.worker}
                  {p.source === "car" && <span className="muted"> · {p.source_label}</span>}
                </span>
                <span className="whitespace-nowrap tabular-nums text-rose-600">{som(p.amount)}</span>
              </div>
            ))}
          </div>
        </div>
      )}
      {o.debts && o.debts.length > 0 && (
        <div>
          <h4 className="mb-1 text-sm font-medium">📕 Qarzlar</h4>
          <div className="divide-y divide-slate-100 text-sm dark:divide-slate-800">
            {o.debts.map((d) => (
              <div key={d.id} className="flex justify-between gap-3 py-2">
                <span>
                  <span className="muted">#{d.number} · {date(d.date)}</span> · {d.creditor} — {d.item}
                  {d.is_split && d.debt_total && <span className="muted"> · umumiy qarz {inCur(d.debt_total, d.currency)}</span>}
                </span>
                <span className="whitespace-nowrap text-right tabular-nums">
                  {inCur(d.total, d.currency)}
                  <span className="muted block text-xs">
                    to'langan {inCur(d.paid, d.currency)} · <span className={Number(d.remaining) > 0 ? "text-rose-600" : ""}>qoldiq {inCur(d.remaining, d.currency)}</span>
                  </span>
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
      <div className="divide-y divide-slate-100 text-sm dark:divide-slate-800">
        {o.operations?.map((t) => (
          <div key={t.id} className="flex justify-between gap-3 py-2">
            <span>
              <span className="muted">#{t.number} · {date(t.date)}</span> · {t.member_detail.name} · {t.category_detail.emoji} {t.category_detail.name}
              {t.comment && <span className="muted"> — {t.comment}</span>}
            </span>
            <span className={`whitespace-nowrap tabular-nums ${t.kind === "income" ? "text-emerald-600" : "text-rose-600"}`}>
              {som(t.kind === "income" ? t.amount : -Number(t.amount), true)}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}
