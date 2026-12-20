"use client";

import { useCallback, useEffect, useState } from "react";
import { api, Draft, SendBudget, timeAgo } from "@/lib/api";

export default function Outreach() {
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [budget, setBudget] = useState<SendBudget | null>(null);
  const [filter, setFilter] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busyId, setBusyId] = useState<number | null>(null);
  const [edits, setEdits] = useState<Record<number, { subject: string; body: string }>>({});
  const [open, setOpen] = useState<Record<number, boolean>>({});

  const load = useCallback(async () => {
    setError("");
    try {
      const [d, b] = await Promise.all([
        api.get<Draft[]>(`/outreach/queue${filter ? `?status=${filter}` : ""}`),
        api.get<SendBudget>("/outreach/send-budget"),
      ]);
      setDrafts(d);
      setBudget(b);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, [filter]);

  useEffect(() => {
    void load();
  }, [load]);

  function draftValue(d: Draft) {
    return edits[d.id] ?? { subject: d.subject, body: d.body };
  }

  function edit(d: Draft, patch: Partial<{ subject: string; body: string }>) {
    setEdits((prev) => ({ ...prev, [d.id]: { ...draftValue(d), ...patch } }));
  }

  async function act(d: Draft, fn: () => Promise<unknown>) {
    setBusyId(d.id);
    setError("");
    try {
      await fn();
      setEdits((prev) => {
        const next = { ...prev };
        delete next[d.id];
        return next;
      });
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId(null);
    }
  }

  async function saveThen(d: Draft, after: () => Promise<unknown>) {
    const pending = edits[d.id];
    if (pending && (pending.subject !== d.subject || pending.body !== d.body)) {
      await api.patch(`/outreach/drafts/${d.id}`, pending);
    }
    return after();
  }

  const canSend = budget && budget.gmail_configured && budget.remaining > 0;

  return (
    <>
      <h1>Outreach queue</h1>
      <p className="sub">
        Nothing here has been sent. Review each one, edit if it needs it, then send.
      </p>

      {budget && (
        <div className={`banner ${budget.remaining > 0 ? "" : "bad"}`}>
          <b>
            {budget.sent_today}/{budget.daily_cap} sent today
          </b>{" "}
          — {budget.remaining} left.{" "}
          {!budget.gmail_configured && "Gmail isn't linked yet, so sending is disabled. "}
          The cap is enforced by the API: ten personal emails a day is what keeps a
          sending address out of spam folders.
          <div className="budget-bar">
            <i style={{ width: `${(budget.sent_today / Math.max(budget.daily_cap, 1)) * 100}%` }} />
          </div>
        </div>
      )}

      <div className="filters">
        <select value={filter} onChange={(e) => setFilter(e.target.value)}>
          <option value="">Not yet sent</option>
          <option value="queued">Queued</option>
          <option value="approved">Approved</option>
          <option value="sent">Sent</option>
          <option value="failed">Failed</option>
          <option value="discarded">Discarded</option>
        </select>
        <button className="ghost" onClick={() => void load()}>Refresh</button>
      </div>

      {error && <div className="banner bad">{error}</div>}
      {loading && <div className="loading">Loading…</div>}

      {!loading && drafts.length === 0 && (
        <div className="panel">
          <div className="empty">
            <strong>Queue is empty.</strong>
            Run autopilot from the Today page, or draft one from a job.
          </div>
        </div>
      )}

      {drafts.map((d) => {
        const value = draftValue(d);
        const dirty = value.subject !== d.subject || value.body !== d.body;
        const isOpen = open[d.id] ?? d.status !== "sent";
        const busy = busyId === d.id;
        return (
          <div key={d.id} className={`draft ${d.status}`}>
            <div className="draft-head">
              <div className="draft-who">
                <div className="name">{d.contact || "(unknown contact)"}</div>
                <div className="meta">
                  {d.company}
                  {d.to_email ? ` · ${d.to_email}` : " · no email"}
                  {d.job_title ? ` · re: ${d.job_title}` : ""}
                </div>
              </div>
              <div className="row">
                <span className="pill info">{d.template_version}</span>
                <span
                  className={`pill ${
                    d.status === "sent" ? "ok"
                      : d.status === "failed" ? "bad"
                      : d.status === "approved" ? "ok" : "warn"
                  }`}
                >
                  {d.status}
                </span>
                <button className="sm ghost" onClick={() => setOpen((p) => ({ ...p, [d.id]: !isOpen }))}>
                  {isOpen ? "Collapse" : "Expand"}
                </button>
              </div>
            </div>

            {d.error && (
              <div className="banner bad" style={{ margin: "12px 16px" }}>
                {d.error}
              </div>
            )}

            {isOpen && (
              <>
                <div className="draft-body" style={{ paddingTop: 14 }}>
                  <label className="field">
                    <span>Subject</span>
                    <input
                      value={value.subject}
                      onChange={(e) => edit(d, { subject: e.target.value })}
                      disabled={d.status === "sent"}
                    />
                  </label>
                  <label className="field" style={{ marginBottom: 0 }}>
                    <span>Body</span>
                    <textarea
                      rows={Math.min(16, value.body.split("\n").length + 3)}
                      value={value.body}
                      onChange={(e) => edit(d, { body: e.target.value })}
                      disabled={d.status === "sent"}
                    />
                  </label>
                </div>

                <div className="draft-actions">
                  {d.status === "sent" ? (
                    <span className="pill ok">sent {timeAgo(d.sent_at)}</span>
                  ) : (
                    <>
                      <button
                        className="primary"
                        disabled={busy || !canSend || !d.to_email}
                        onClick={() =>
                          void act(d, () =>
                            saveThen(d, () => api.post(`/outreach/send/${d.id}?approve=true`)),
                          )
                        }
                        title={
                          !budget?.gmail_configured ? "Link Gmail in Settings first"
                            : !d.to_email ? "This contact has no email address"
                            : budget && budget.remaining <= 0 ? "Daily cap reached"
                            : "Send via Gmail now"
                        }
                      >
                        {busy ? "Sending…" : dirty ? "Save & send" : "Approve & send"}
                      </button>
                      <button
                        disabled={busy || d.status === "approved"}
                        onClick={() =>
                          void act(d, () => saveThen(d, () => api.post(`/outreach/approve/${d.id}`)))
                        }
                      >
                        Approve only
                      </button>
                      {dirty && (
                        <button
                          disabled={busy}
                          onClick={() =>
                            void act(d, () => api.patch(`/outreach/drafts/${d.id}`, value))
                          }
                        >
                          Save edits
                        </button>
                      )}
                      <button
                        className="danger"
                        disabled={busy}
                        onClick={() => void act(d, () => api.post(`/outreach/discard/${d.id}`))}
                      >
                        Discard
                      </button>
                    </>
                  )}
                  <span style={{ marginLeft: "auto", color: "var(--muted)", fontSize: 12 }}>
                    drafted {timeAgo(d.generated_at)}
                    {d.edited ? " · edited" : ""}
                  </span>
                </div>
              </>
            )}
          </div>
        );
      })}
    </>
  );
}
