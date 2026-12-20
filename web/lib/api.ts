"use client";

/** Thin client over the server-side proxy at /api/*. The bearer token lives
 *  in the proxy, not here — this file runs in the browser. */

export type Job = {
  id: number;
  source: string;
  company: string;
  title: string;
  location: string;
  url: string;
  fit_score: number | null;
  verdict: string | null;
  matched_skills: string[] | null;
  gaps: string[] | null;
  pitch_line: string | null;
  status: string;
  /** When the employer published the role. Null on rows ingested before
   *  posting dates were captured, and on boards that don't expose one. */
  posted_at: string | null;
  /** When we first saw it — only a fallback; on the first crawl of an old
   *  board this says "today" about a six-month-old listing. */
  created_at: string | null;
};

export type Contact = {
  id: number;
  company: string | null;
  company_id: number;
  first_name: string;
  last_name: string;
  role_title: string;
  email: string;
  persona: string;
  hook: string;
  hook_auto: boolean;
  headline: string;
  sourced_from: string;
  status: string;
  date_sent: string | null;
  follow_up_sent: boolean;
};

export type Draft = {
  id: number;
  contact_id: number;
  contact: string | null;
  company: string | null;
  template_version: string;
  subject: string;
  body: string;
  status: string;
  job_id: number | null;
  job_title: string | null;
  to_email: string;
  generated_at: string | null;
  sent_at: string | null;
  error: string;
  edited: boolean;
};

export type Company = {
  id: number;
  name: string;
  tier: number | null;
  tier_label: string;
  hq_location: string;
  why_target: string;
  linkedin_people_url: string;
  careers_url: string;
  priority: string;
  status: string;
  contacts: number;
};

export type ProviderRow = {
  provider: string;
  configured: boolean;
  monthly_budget: number;
  used_this_month: number;
  remaining: number;
};

export type Meta = {
  version: string;
  scoring_model: string;
  draft_model: string;
  gemini_configured: boolean;
  telegram_configured: boolean;
  gmail_configured: boolean;
  auth_enabled: boolean;
  strong_fit_threshold: number;
  min_fit_to_keep: number;
  daily_send_cap: number;
  sourcing: { providers: ProviderRow[]; any_configured: boolean };
};

export type SendBudget = {
  sent_today: number;
  daily_cap: number;
  remaining: number;
  gmail_configured: boolean;
};

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api${path}`, { cache: "no-store", ...init });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    const detail =
      (data && typeof data === "object" && "detail" in data
        ? String((data as { detail: unknown }).detail)
        : null) || `request failed (${res.status})`;
    throw new ApiError(detail, res.status);
  }
  return data as T;
}


export type SendRow = {
  draft_id: number;
  company: string | null;
  contact: string | null;
  role_title: string;
  email: string;
  persona: string;
  opening: string | null;
  subject: string;
  body: string;
  status: string;
  email_verified: boolean;
};

export type BulkRun = {
  jobs: number;
  queued: number;
  found: number;
  missing_job_ids: number[];
  credits_spent: Record<string, number>;
  credits_remaining: Record<string, number>;
  runs: {
    job_id: number;
    job_title: string;
    company: string;
    found: number;
    queued: number;
    contacts: { name: string; email: string; subject: string; persona: string }[];
    skipped: { person?: string; reason: string }[];
  }[];
};

export const api = {
  get: <T,>(p: string) => request<T>(p),
  post: <T,>(p: string, body?: unknown) =>
    request<T>(p, {
      method: "POST",
      ...(body !== undefined
        ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
        : {}),
    }),
  patch: <T,>(p: string, body: unknown) =>
    request<T>(p, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
};

export function scoreClass(score: number | null): string {
  if (score === null) return "s-low";
  if (score >= 75) return "s-high";
  if (score >= 50) return "s-mid";
  return "s-low";
}

/** Age of the posting itself, preferring the employer's date over our
 *  crawl time. Returns the label plus whether it counts as fresh, so the
 *  UI can mark a week-old role differently from a month-old one. */
export function postedAge(job: { posted_at: string | null; created_at: string | null }):
  { label: string; fresh: boolean; known: boolean } {
  const iso = job.posted_at ?? job.created_at;
  if (!iso) return { label: "—", fresh: false, known: false };
  const then = new Date(iso.endsWith("Z") || iso.includes("+") ? iso : `${iso}Z`).getTime();
  const days = Math.floor((Date.now() - then) / 86400000);
  const known = job.posted_at !== null;
  const label = !Number.isFinite(days)
    ? "—"
    : days <= 0 ? "today" : days === 1 ? "yesterday" : `${days}d old`;
  return { label: known ? label : `seen ${label}`, fresh: days <= 7, known };
}

export function timeAgo(iso: string | null): string {
  if (!iso) return "—";
  const then = new Date(iso.endsWith("Z") || iso.includes("+") ? iso : `${iso}Z`).getTime();
  const mins = Math.floor((Date.now() - then) / 60000);
  if (!Number.isFinite(mins)) return "—";
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return days === 1 ? "yesterday" : `${days}d ago`;
}
