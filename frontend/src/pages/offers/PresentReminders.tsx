import { useState } from "react";
import { BellPlus, Check } from "lucide-react";
import { api, fieldErrors } from "@/api/client";
import { useAction } from "@/api/hooks";
import type { PersonRef, PresentReminder } from "@/api/types";
import { useAuth } from "@/auth/AuthContext";
import { Button, Field, Input, Modal, Select, Textarea } from "@/components/ui";
import { cn } from "@/lib/cn";
import { dateTime } from "@/lib/format";
import { personName } from "../meterings/actions";
import { OFFER_INVALIDATE, useAssignees } from "./actions";

/** owner's rule: only a «Menejer» / «Bosh menejer» sets a client's reminder (the server checks again) */
export function useCanRemind() {
  const { can } = useAuth();
  return can("metering.present_to_client") || can("metering.manage_metering");
}

/** «Mijozga ko'rsatish»: the client's open reminders + «Eslatma qo'shish» (optional, per client). */
export function PresentReminders({
  meteringId,
  manager,
  reminders,
  canAdd = true,
}: {
  meteringId: number;
  manager: PersonRef | null;
  reminders: PresentReminder[];
  /** false = another manager's client (shown for my reminder only) */
  canAdd?: boolean;
}) {
  const canRemind = useCanRemind() && canAdd;
  const [adding, setAdding] = useState(false);
  if (!canRemind && !reminders.length) return null;
  return (
    <div className="space-y-2">
      {reminders.map((r) => (
        <ReminderLine key={r.id} meteringId={meteringId} r={r} />
      ))}
      {canRemind && (
        <Button size="sm" variant="outline" icon={<BellPlus className="h-4 w-4" />} onClick={() => setAdding(true)}>
          Eslatma qo'shish
        </Button>
      )}
      {adding && <AddReminderModal meteringId={meteringId} manager={manager} onClose={() => setAdding(false)} />}
    </div>
  );
}

function ReminderLine({ meteringId, r }: { meteringId: number; r: PresentReminder }) {
  const done = useAction(() => api.post(`/meterings/${meteringId}/reminders/${r.id}/done/`), {
    success: "Eslatma bajarildi",
    invalidate: OFFER_INVALIDATE,
  });
  return (
    <div
      className={cn(
        "flex flex-wrap items-start gap-2 rounded-xl border px-3 py-2 text-sm",
        r.is_due
          ? "border-rose-200 bg-rose-50/60 dark:border-rose-500/30 dark:bg-rose-500/5"
          : "border-amber-200 bg-amber-50/60 dark:border-amber-500/30 dark:bg-amber-500/5",
      )}
    >
      <div className="min-w-0 flex-1">
        <div className="whitespace-pre-line font-medium text-slate-900 dark:text-white">📌 {r.text}</div>
        <div className={cn("mt-0.5 text-xs", r.is_due ? "font-medium text-rose-600 dark:text-rose-400" : "muted")}>
          {dateTime(r.remind_at)} · {personName(r.user)}
          {r.created_by && r.created_by.id !== r.user?.id && ` · qo'ydi: ${personName(r.created_by)}`}
        </div>
      </div>
      {r.can_close && (
        <Button size="sm" variant="secondary" icon={<Check className="h-4 w-4" />} loading={done.isPending} onClick={() => done.mutate()}>
          Bajarildi
        </Button>
      )}
    </div>
  );
}

function tomorrowAt10() {
  const d = new Date();
  d.setDate(d.getDate() + 1);
  d.setHours(10, 0, 0, 0);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

/** POST /meterings/{id}/reminders/ {user, remind_at, text}; only managers can be picked */
function AddReminderModal({ meteringId, manager, onClose }: { meteringId: number; manager: PersonRef | null; onClose: () => void }) {
  const { user } = useAuth();
  const people = useAssignees(true);
  const managers = people.data?.managers ?? [];
  const preset = [manager?.id, user?.id].find((id) => id != null && managers.some((m) => m.id === id));
  const [f, setF] = useState({ user: "", remind_at: tomorrowAt10(), text: "" });
  const who = f.user || (preset != null ? String(preset) : "");
  const [errors, setErrors] = useState<Record<string, string>>({});
  const save = useAction(
    () => api.post(`/meterings/${meteringId}/reminders/`, { user: Number(who), remind_at: f.remind_at, text: f.text }),
    { success: "Eslatma qo'shildi", invalidate: OFFER_INVALIDATE, onSuccess: onClose },
  );
  const past = !!f.remind_at && new Date(f.remind_at).getTime() <= Date.now();
  return (
    <Modal
      open
      onClose={onClose}
      title="Eslatma qo'shish"
      size="sm"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>Bekor qilish</Button>
          <Button
            size="lg"
            disabled={!who || !f.remind_at || past || !f.text.trim()}
            loading={save.isPending}
            onClick={() => save.mutateAsync().catch((e) => setErrors(fieldErrors(e)))}
          >
            Saqlash
          </Button>
        </>
      }
    >
      <div className="space-y-3">
        <p className="muted text-sm">Belgilangan vaqtda tanlangan menejerga Telegramda xabar boradi.</p>
        <Field label="Vazifa" error={errors.text}>
          <Textarea rows={3} maxLength={500} value={f.text} placeholder="Masalan: mijozga qo'ng'iroq qilib, javobini so'rash" onChange={(e) => setF({ ...f, text: e.target.value })} />
        </Field>
        <Field label="Qachon eslatish" error={errors.remind_at ?? (past ? "O'tgan vaqt — kelajakdagi vaqtni kiriting" : undefined)}>
          <Input className="h-12 text-base" type="datetime-local" required value={f.remind_at} onChange={(e) => setF({ ...f, remind_at: e.target.value })} />
        </Field>
        <Field label="Kimga (menejer)" error={errors.user}>
          <Select value={who} onChange={(e) => setF({ ...f, user: e.target.value })}>
            <option value="">— tanlang —</option>
            {managers.map((m) => (
              <option key={m.id} value={m.id}>{personName(m)}</option>
            ))}
          </Select>
        </Field>
      </div>
    </Modal>
  );
}
