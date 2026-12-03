import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { AlertTriangle, Ban } from "lucide-react";
import { api, fieldErrors } from "@/api/client";
import { useAction, useGet } from "@/api/hooks";
import type { OrderCancelPreview, OrderDetail } from "@/api/types";
import { Badge, Button, Field, Input, Modal, PageLoader, Select, Textarea } from "@/components/ui";
import { cn } from "@/lib/cn";
import { inCur, som, useFinOptions } from "@/pages/finance/shared";

/** Everything a cancel changes: the order, production lists, home page, money. */
export const CANCEL_INVALIDATE = [
  "orders",
  "dashboard",
  "detailings",
  "assemblies",
  "painters",
  "rovers",
  "rover-reworks",
  "finance",
];

/** USD keeps cents, so'm is whole */
const roundCur = (v: number, cur: string) => (cur === "USD" ? Math.floor(v * 100) / 100 : Math.round(v));

/** «Bekor qilish» (owner only): how much of the prepayment goes back, from which wallet, why. */
export function CancelOrderModal({ order, onClose }: { order: OrderDetail; onClose: () => void }) {
  const { data: p, isLoading } = useGet<OrderCancelPreview>(`/orders/${order.id}/cancel-preview/`);
  const { data: options } = useFinOptions();
  const [currency, setCurrency] = useState<"UZS" | "USD">("UZS");
  const [amount, setAmount] = useState("");
  const [member, setMember] = useState("");
  const [reason, setReason] = useState("");
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [ready, setReady] = useState(false);

  // so'm per dollar: the one the backend used for this USD order's paid sum, else today's
  const rate = p && p.currency === "USD" && p.paid > 0 ? p.paid_uzs / p.paid : options?.usd_rate || 0;
  const toUzs = (v: number, cur: string) => (cur === "USD" ? v * rate : v);
  const fromUzs = (v: number, cur: string) => (cur === "USD" ? (rate ? v / rate : 0) : v);

  // prefill once: the suggestion in the order's currency, the wallet that can pay it
  useEffect(() => {
    if (!p || ready) return;
    const cur = p.currency === "USD" && rate ? "USD" : "UZS";
    setCurrency(cur);
    setAmount(String(roundCur(fromUzs(p.suggested, cur), cur)));
    const w = p.wallets.find((x) => x.balance >= p.suggested) ?? p.wallets[0];
    if (w) setMember(String(w.id));
    setReady(true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [p, ready, rate]);

  const value = Number(amount || 0);
  const valueUzs = toUzs(value, currency);
  const wallet = p?.wallets.find((w) => String(w.id) === member);
  const maxCur = p ? roundCur(fromUzs(p.paid_uzs, currency), currency) : 0;
  const tooMuch = !!p && valueUzs > p.paid_uzs + 1;
  const walletShort = value > 0 && !!wallet && valueUzs > wallet.balance;
  const reasonOk = reason.trim().length >= 3;
  const bad = !Number.isFinite(value) || value < 0;

  const save = useAction(
    () =>
      api
        .post<OrderDetail>(`/orders/${order.id}/cancel/`, {
          reason: reason.trim(),
          refund_amount: value > 0 ? amount : "0",
          currency,
          member: value > 0 && member ? Number(member) : null,
        })
        .then((r) => r.data),
    { success: "Buyurtma bekor qilindi", invalidate: CANCEL_INVALIDATE, onSuccess: onClose },
  );

  const switchCurrency = (cur: "UZS" | "USD") => {
    if (cur === currency) return;
    setAmount(String(roundCur(fromUzs(toUzs(value, currency), cur), cur)));
    setCurrency(cur);
  };

  const blocked = !!p && !p.cancellable;
  const canSave =
    !!p && p.cancellable && reasonOk && !bad && !tooMuch && !walletShort && (value === 0 || !!member);

  return (
    <Modal
      open
      onClose={onClose}
      title={`Buyurtma №${order.order_number} ni bekor qilish`}
      size="lg"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            Yopish
          </Button>
          {!blocked && (
            <Button
              variant="danger"
              icon={<Ban className="h-4 w-4" />}
              loading={save.isPending}
              disabled={!canSave}
              onClick={() => save.mutateAsync().catch((e) => setErrors(fieldErrors(e)))}
            >
              Bekor qilish
            </Button>
          )}
        </>
      }
    >
      {isLoading || !p ? (
        <PageLoader />
      ) : (
        <div className="space-y-4 text-sm">
          {blocked && (
            <div className="flex items-start gap-2 rounded-xl bg-rose-50 p-3 text-rose-700 dark:bg-rose-500/10 dark:text-rose-300">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
              <div>
                <b>Bekor qilib bo'lmaydi:</b> {p.reason_blocked}
                {p.pending_advance && (
                  <div className="mt-1">
                    Kutilayotgan avans: {inCur(p.pending_advance.amount, p.pending_advance.currency)}
                  </div>
                )}
              </div>
            </div>
          )}

          <div className="grid gap-3 sm:grid-cols-3">
            <Box label="Mijoz to'lagan" value={inCur(p.paid, p.currency)} hint={p.currency === "USD" ? `≈ ${som(p.paid_uzs)}` : undefined} />
            <Box label="Buyurtmaga sarflangan" value={som(p.spent)} tone="danger" />
            <Box label="Tavsiya etilgan qaytarish" value={som(p.suggested)} tone="ok" hint="to'langan − sarflangan" />
          </div>

          {(p.by_category.length > 0 || p.debt_unpaid > 0) && (
            <div>
              <h4 className="mb-1 font-medium">Sarflangan pul</h4>
              <ul className="divide-y divide-slate-100 dark:divide-slate-800">
                {p.by_category.map((c) => (
                  <li key={c.code} className="flex justify-between gap-3 py-1.5">
                    <span>
                      {c.emoji} {c.name}
                    </span>
                    <span className="tabular-nums">{som(c.amount)}</span>
                  </li>
                ))}
              </ul>
              {p.debt_unpaid > 0 && (
                <p className="muted mt-1 text-xs">Shundan hali to'lanmagan qarz: {som(p.debt_unpaid)}</p>
              )}
            </div>
          )}

          {p.sheets.length > 0 && (
            <div className="rounded-xl bg-amber-50 p-3 dark:bg-amber-500/10">
              <h4 className="mb-1 font-medium text-amber-800 dark:text-amber-300">Bu ID yozilgan oylik varaqlari</h4>
              <ul className="space-y-1">
                {p.sheets.map((s) => (
                  <li key={s.id} className="flex flex-wrap items-center gap-2">
                    <Link to={`/finance/salary/${s.id}`} className="text-brand-700 hover:underline dark:text-brand-300">
                      №{s.number}
                    </Link>
                    <span>{s.worker}</span>
                    <Badge tone={s.status === "approved" ? "ok" : "warn"}>{s.status_label}</Badge>
                    {s.status === "approved" ? (
                      <span className="muted text-xs">tasdiqlangan — avtomatik o'zgarmaydi</span>
                    ) : (
                      <span className="muted text-xs">bu buyurtma qatorini olib tashlash kerak</span>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {!blocked && (
            <div className="grid gap-4 sm:grid-cols-2">
              <Field
                label="Mijozga qaytariladi"
                error={errors.refund_amount ?? errors.currency ?? (tooMuch ? `To'langan summadan oshmasin (${inCur(maxCur, currency)})` : undefined)}
                hint={`0 — hech narsa qaytarilmaydi · ko'pi bilan ${inCur(maxCur, currency)}`}
              >
                <div className="flex">
                  <Input
                    type="number"
                    inputMode="decimal"
                    min={0}
                    className="rounded-r-none"
                    value={amount}
                    onChange={(e) => setAmount(e.target.value)}
                  />
                  <select
                    className="input w-24 rounded-l-none border-l-0"
                    value={currency}
                    onChange={(e) => switchCurrency(e.target.value as "UZS" | "USD")}
                  >
                    <option value="UZS">UZS</option>
                    {!!rate && <option value="USD">USD</option>}
                  </select>
                </div>
              </Field>
              <Field
                label="Qaysi hamyondan"
                error={
                  errors.member ??
                  (value > 0 && !member
                    ? "Hamyonni tanlang"
                    : walletShort && wallet
                      ? `Hamyonda faqat ${som(wallet.balance)} bor`
                      : undefined)
                }
                hint={currency === "USD" && value > 0 ? `≈ ${som(valueUzs)}` : undefined}
              >
                <Select value={member} disabled={value <= 0} onChange={(e) => setMember(e.target.value)}>
                  <option value="">—</option>
                  {p.wallets.map((w) => (
                    <option key={w.id} value={w.id}>
                      {w.name} — {som(w.balance)}
                    </option>
                  ))}
                </Select>
              </Field>
              <Field label="Bekor qilish sababi" className="sm:col-span-2" error={errors.reason}>
                <Textarea value={reason} maxLength={2000} onChange={(e) => setReason(e.target.value)} placeholder="Mijoz voz kechdi…" />
              </Field>
              <p className="muted text-xs sm:col-span-2">
                Buyurtma «Bekor qilingan» holatiga o'tadi va ishlab chiqarish ro'yxatlaridan chiqadi. SMS va Telegram xabari yuborilmaydi.
                Qaytarilgan pul hamyondan chiqim bo'lib yoziladi va keyin o'chirilmaydi.
              </p>
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}

function Box({ label, value, hint, tone }: { label: string; value: string; hint?: string; tone?: "ok" | "danger" }) {
  return (
    <div className="rounded-xl bg-slate-50 p-3 dark:bg-slate-800/50">
      <div className="muted text-xs">{label}</div>
      <div
        className={cn(
          "text-lg font-semibold tabular-nums",
          tone === "ok" && "text-emerald-700 dark:text-emerald-400",
          tone === "danger" && "text-rose-600",
        )}
      >
        {value}
      </div>
      {hint && <div className="muted text-xs">{hint}</div>}
    </div>
  );
}
