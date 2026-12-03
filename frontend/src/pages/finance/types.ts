// Moliya (finance) API shapes — backend/api/views/finance.py

export type Role = "admin" | "staff" | "pending" | "blocked";

export interface Member {
  id: number;
  telegram_id: number;
  name: string;
  username: string;
  role: Role;
  role_label: string;
  user: number | null;
  user_detail: { id: number; name: string | null; phone: string } | null;
  is_site_entry: boolean;
  is_feedback: boolean;
  is_bonus_receiver: boolean;
  is_deadline_receiver: boolean;
  is_accountant: boolean;
  /** auto = by duties (site-entry / feedback → no wallet); on / off = set by hand */
  wallet_mode: "auto" | "on" | "off";
  wallet_mode_label?: string;
  is_task_only: boolean;
  has_wallet: boolean;
  joined_at: string;
}

export interface MemberShort {
  id: number;
  name: string;
  role: Role;
}

export interface FinCategory {
  id: number;
  code: string;
  kind: "expense" | "income" | "internal";
  emoji: string;
  name: string;
  keywords: string[];
  color: string;
  needs_order: boolean;
  no_order: boolean;
  admin_only: boolean;
  excluded: boolean;
  archive: boolean;
  ordering: number;
  is_active: boolean;
  /** only these wallets (member ids) may book it; empty = everyone */
  members?: number[];
}

export interface Operation {
  id: number;
  number: number;
  date: string;
  time: string | null;
  kind: "income" | "expense";
  kind_label: string;
  amount: string;
  currency: "UZS" | "USD";
  orig_amount: string | null;
  rate: string | null;
  category: number;
  category_detail: FinCategory;
  order: number | null;
  order_ref: string;
  comment: string;
  worker: string;
  pay_type: "" | "Avans" | "Oylik" | "Uy uchun";
  member: number;
  member_detail: MemberShort;
  author_detail: MemberShort | null;
  site_user_detail: { id: number; name: string | null; phone: string } | null;
  has_receipt: boolean;
  pair_number: number | null;
  debt_number: number | null;
  handover: "" | "accepted" | "deleted";
  is_deleted: boolean;
  source: "bot" | "site" | "import";
  source_label: string;
  created_at: string;
  updated_at: string;
}

export interface CatItem {
  code: string;
  name: string;
  emoji: string;
  color: string;
  amount: number;
  count: number;
}

export interface Summary {
  date_from: string;
  date_to: string;
  member: Member | null;
  expense: number;
  income: number;
  balance: number;
  given_to_staff: number;
  boss_personal: number;
  home: number;
  transfers: number;
  /** «Qaytim»: lowers the expense, not income */
  refund: number;
  count: number;
  expense_by_category: CatItem[];
  income_by_category: CatItem[];
  salary_by_worker: { name: string; amount: number }[];
  months: { month: string; label: string; income: number; expense: number }[];
  wallet_balance: number | null;
  usd_rate: number;
}

export interface WalletRow {
  member: Member;
  balance: number;
  period_income: number;
  period_expense: number;
  last_day: string | null;
  report_month: string;
  report_submitted: boolean;
}

export interface FinOrder {
  ref: string;
  client: string;
  phone: string;
  bucket: "yangi" | "jarayonda" | "kutish" | "yakun" | "tugadi";
  status_label: string;
  order_id: number | null;
  manual: boolean;
  total: number;
  currency: string;
  paid: number | null;
  rest: number | null;
  price_uzs: number;
  spent: number;
  warehouse_spent?: number;
  /** part of `spent` taken on credit and not paid yet */
  debt_unpaid?: number;
  collected: number;
  /** the order is cancelled: no profit figure; its result is on the «Foyda» page */
  cancelled?: boolean;
  /** the client's prepayment given back on cancel (so'm, already taken off `collected`) */
  refunded?: number;
  profit: number | null;
  /** stage 3: the overhead share fixed on the Готов day (null: before the start / not yet) */
  overhead?: number | null;
  overhead_rate?: number | null;
  net_profit?: number | null;
  spent_percent: number | null;
  end_date: string | null;
  ready_date: string | null;
  by_category: { code: string; amount: number; name?: string; emoji?: string }[];
  warehouse?: { number: number; date: string; product: string; quantity: number; unit_label: string; total: number }[];
  /** approved salary sheets booked on this ID (no wallet move); empty without payroll.view_salarysheet */
  payroll?: { sheet_id: number; number: number; month: string; worker: string; kind_label: string; source: "line" | "car"; source_label: string; amount: number }[];
  operations?: Operation[];
  /** the debts on this order; total / paid / remaining are this order's share */
  debts?: FinOrderDebt[];
  bonus?: Bonus | null;
}

export interface MonthReport {
  id: number;
  member: number;
  member_detail: MemberShort;
  month: string;
  submitted_at: string;
  balance: string;
  note: string;
}

export interface MoneyRequest {
  id: number;
  number: number;
  member: number;
  member_detail: MemberShort;
  amount: string;
  currency: string;
  orig_amount: string | null;
  reason: string;
  status: "pending" | "given" | "rejected";
  status_label: string;
  answer: string;
  answered_by_detail: MemberShort | null;
  operation_number: number | null;
  created_at: string;
  answered_at: string | null;
}

export interface Bonus {
  id: number;
  order_ref: string;
  client: string;
  description: string;
  total: string;
  currency: string;
  ready_date: string;
  rest: string | null;
  got_text: string;
  status: "waiting" | "done" | "expired";
  status_label: string;
  paid_date: string | null;
  days: number | null;
  percent: string | null;
  bonus: string | null;
  note: string;
  receiver: string;
}

/** GET /finance/bonuses/unpaid/ — Готов orders whose rest is not collected yet */
export interface UnpaidReady {
  count: number;
  rest: Record<string, string>;
  results: {
    order_id: number;
    order_ref: string;
    client: string;
    phone: string;
    total: string;
    currency: string;
    rest: string;
    ready_date: string | null;
    days: number | null;
    bonus_id: number | null;
    bonus_status: "waiting" | "done" | "expired" | null;
    bonus_status_label: string | null;
  }[];
}

export interface Warranty {
  id: number;
  order_ref: string;
  client: string;
  ready_date: string | null;
  given: boolean;
  given_at: string | null;
  given_by: string;
  note: string;
}

export interface SiteEntry {
  id: number;
  code: string;
  date: string;
  order_ref: string;
  client: string;
  sum_text: string;
  taken_by: string;
  rest_text: string;
  is_done: boolean;
  done_at: string | null;
  done_by: string;
}

export interface Feedback {
  id: number;
  order_ref: string;
  client: string;
  phone: string;
  ready_date: string | null;
  asked_date: string | null;
  status: "scheduled" | "asked" | "received";
  status_label: string;
  received_date: string | null;
  received_by: string;
  text: string;
  screenshot_url: string;
}

export interface Issue {
  level: "h" | "m" | "l";
  title: string;
  detail: string;
  fix: string;
}

/** One order's share of a debt, in the debt's currency. */
export interface DebtAllocation {
  id: number;
  order_ref: string;
  client: string;
  amount: string;
  paid: string;
  remaining: string;
}

export interface Debt {
  id: number;
  number: number;
  date: string;
  creditor: string;
  item: string;
  amount: string;
  currency: "UZS" | "USD";
  orig_amount: string | null;
  rate: string | null;
  /** total / paid / remaining are in `currency` */
  total: string;
  paid: string;
  remaining: string;
  category: { code: string; name: string; emoji: string };
  order_ref: string;
  client: string;
  status: "open" | "closed";
  status_label: string;
  closed_at: string | null;
  days: number;
  by_name: string;
  comment: string;
  created_at: string;
  payments?: Operation[];
  can_delete?: boolean;
  can_change?: boolean;
  /** missing in responses from a backend older than the split */
  allocations?: DebtAllocation[];
}

/** A row of FinOrder.debts. The share fields are missing on an older backend. */
export interface FinOrderDebt extends Debt {
  debt_total?: string;
  is_split?: boolean;
  share_status?: string;
}

export interface DebtStats {
  open_count: number;
  open_uzs: string;
  open_usd: string;
}

export interface FinMe {
  member: Member | null;
  view_all: boolean;
  balance: number | null;
}

/** GET /finance/options/: read-only lists for the finance forms. `members` is empty
 * without «Barcha hamyonlar», `workers` / `cars` without add/change_operation. */
export interface FinOptionMember {
  id: number;
  name: string;
  role: Role;
  has_wallet: boolean;
}

export interface FinOptions {
  categories: FinCategory[];
  usd_rate: number;
  members: FinOptionMember[];
  workers: { name: string; is_active: boolean; is_boss: boolean }[];
  cars: { name: string; is_active: boolean }[];
}

export interface Worker {
  id: number;
  group: string;
  name: string;
  position: string;
  ordering: number;
  is_active: boolean;
  /** the boss's own salary row: its pay types include «Uy uchun» */
  is_boss: boolean;
  pay_day: number | null;
  has_template: boolean;
  salary_template_name: string;
  salary_template_at: string | null;
}

export interface Car {
  id: number;
  name: string;
  ordering: number;
  is_active: boolean;
  /** company car: its costs are overhead (stage 3) */
  is_overhead?: boolean;
}

export interface ManualOrder {
  id: number;
  ref: string;
  client: string;
  phone: string;
  price: string;
  is_closed: boolean;
  opened: string | null;
  closed: string | null;
}

export interface WorkerListItem {
  name: string;
  group: string;
  position: string;
  is_active: boolean;
  in_catalog: boolean;
  total: number;
  count: number;
}

export interface WorkerCard {
  worker_id: number | null;
  pay_day: number | null;
  template_name: string;
  name: string;
  group: string;
  position: string;
  in_catalog: boolean;
  is_boss: boolean;
  advance: number;
  salary: number;
  home: number;
  other: number;
  total: number;
  all_time: number;
  count: number;
  last_date: string | null;
  by_giver: { name: string; amount: number; count: number }[];
  rows: {
    id: number;
    number: number;
    date: string;
    time: string;
    amount: number;
    currency: string;
    orig_amount: number | null;
    member: string;
    comment: string;
    pay_type: string;
  }[];
}

export interface WorkerCardResponse {
  date_from: string;
  date_to: string;
  workers: WorkerListItem[];
  card: WorkerCard | null;
}

/** GET /finance/workers/{id}/salary/?month= — what «Oylik chiqarish» fills in. */
export interface SalaryInfo {
  month: string;
  pay_day: number | null;
  pay_date: string;
  date_from: string;
  date_to: string;
  advance_total: number;
  advances: SalaryPayment[];
  untyped: SalaryPayment[];
}

export interface SalaryPayment {
  id: number;
  date: string;
  amount: number;
  member: string;
  comment: string;
}

/* «Ishchi kartasi» → the worker's own folder (GET /finance/workers/{id}/profile|files|months/) */
export interface WorkerProfile {
  birth_date: string | null;
  phone: string;
  address: string;
  passport_number: string;
  passport_issued_by: string;
  passport_issued_on: string | null;
  passport_expires: string | null;
  pinfl: string;
  license_number: string;
  license_categories: string;
  license_expires: string | null;
  hired_on: string | null;
  prior_experience_months: number;
  experience_note: string;
  experience: { here: number; prior: number; total: number };
}

export type WorkerFileKind = "salary" | "passport" | "license" | "contract" | "other";

export interface WorkerFile {
  id: number;
  kind: WorkerFileKind;
  kind_label: string;
  month: string | null;
  name: string;
  content_type: string;
  size: number;
  comment: string;
  uploaded_at: string;
  uploaded_by: string;
}

export interface WorkerMonth {
  month: string;
  count: number;
  advance: number;
  salary: number;
  home: number;
  other: number;
  total: number;
  files: WorkerFile[];
}
