"use client";

import { useCallback, useEffect, useState } from "react";
import { api, Job, Meta, postedAge, scoreClass } from "@/lib/api";

const STATUSES = ["found", "shortlisted", "applied", "replied", "interview", "offer", "rejected", "skipped"];

type AutopilotRun = {
  queued: number;
  found: number;
  contacts: { name: string; title: string; email: string; hook: string; hook_auto: boolean }[];
  skipped: { person?: string; reason: string }[];
};

export default function Jobs() {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [meta, setMeta] = useState<Meta | null>(null);
  const [status, setStatus] = useState("found");
  const [minScore, setMinScore] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busyId, setBusyId] = useState<number | null>(null);
  const [runs, setRuns] = useState<Record<number, AutopilotRun>>({});
  const [expanded, setExpanded] = useState<number | null>(null);

  const load = useCallback(async () => {
    setError("");
    try {
      const qs = new URLSearchParams();
      if (status) qs.set("status", status);
      if (minScore) qs.set("min_score", String(minScore));
      const [j, m] = await Promise.all([
        api.get<Job[]>(`/jobs?${qs}`),
        api.get<Meta>("/meta"),
      ]);
      setJobs(j);
      setMeta(m);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, [status, minScore]);

  useEffect(() => {
    void load();
  }, [load]);

  async function setJobStatus(job: Job, next: string) {
    setBusyId(job.id);
    try {
      await api.patch(`/jobs/${job.id}`, { status: next });
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId(null);
    }
  }

  async function findContacts(job: Job) {
    setBusyId(job.id);
    setError("");
    try {
      const run = await api.post<AutopilotRun>(`/autopilot/job/${job.id}`);
      setRuns((prev) => ({ ...prev, [job.id]: run }));
      setExpanded(job.id);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId(null);
    }
  }

  return (
    <>
      <h1>Jobs</h1>
      <p className="sub">
        Everything ingested from your target boards, scored against profile.json.
      </p>

      <div className="filters">
        <select value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">All statuses</option>
          {STATUSES.map((s) => (
            <option key={s} value={s}>{s}</option>
          ))}
        </select>
        <select value={minScore} onChange={(e) => setMinScore(Number(e.target.value))}>
          <option value={0}>Any score</option>
          <option value={50}>50%+</option>
          <option value={75}>75%+ (strong)</option>
          <option value={85}>85%+</option>
        </select>
        <button className="ghost" onClick={() => void load()}>Refresh</button>
        <span style={{ color: "var(--muted)", fontSize: 13 }}>{jobs.length} shown</span>
      </div>

      {error && <div className="banner bad">{error}</div>}
      {loading && <div className="loading">Loading…</div>}

      {!loading && jobs.length === 0 && (
        <div className="panel">
          <div className="empty">
            <strong>No jobs match.</strong>
            Try clearing the filters, or fetch new jobs from the Today page.
          </div>
        </div>
      )}

      {jobs.map((j) => {
        const run = runs[j.id];
        const isOpen = expanded === j.id;
        return (
          <div className="panel" key={j.id} style={{ marginBottom: 10 }}>
            <div className="panel-head">
              <span className={`score ${scoreClass(j.fit_score)}`}>{j.fit_score ?? "—"}</span>
              <div style={{ minWidth: 0, flex: 1 }}>
                <h3>
                  <a href={j.url} target="_blank" rel="noreferrer">{j.title}</a>
                </h3>
                <div style={{ fontSize: 13, color: "var(--muted)" }}>
                  {j.company} · {j.location} · <span className="mono">{j.source}</span> ·{" "}
                  <span title={j.posted_at ? "employer's posting date" : "date we first saw it"}
                        style={{ color: postedAge(j).fresh ? "var(--good)" : undefined,
                                 fontWeight: postedAge(j).fresh ? 600 : undefined }}>
                    {postedAge(j).label}
                  </span>
                </div>
              </div>
              <div className="row">
                <span className="pill">{j.status}</span>
                <button
                  className="sm"
                  onClick={() => setExpanded(isOpen ? null : j.id)}
                >
                  {isOpen ? "Less" : "More"}
                </button>
              </div>
            </div>

            {isOpen && (
              <div className="panel-body">
                {j.verdict && <p style={{ marginTop: 0 }}>{j.verdict}</p>}
                <div className="grid-2">
                  <div>
                    <div style={{ fontSize: 11, textTransform: "uppercase", letterSpacing: ".09em", color: "var(--ok)", fontWeight: 650, marginBottom: 6 }}>
                      Matched
                    </div>
                    <div className="row">
                      {(j.matched_skills ?? []).map((s) => (
                        <span className="pill ok" key={s}>{s}</span>
                      ))}
                      {!j.matched_skills?.length && <span className="sub">—</span>}
                    </div>
                  </div>
                  <div>
                    <div style={{ fontSize: 11, textTransform: "uppercase", letterSpacing: ".09em", color: "var(--bad)", fontWeight: 650, marginBottom: 6 }}>
                      Gaps
                    </div>
                    <div className="row">
                      {(j.gaps ?? []).map((s) => (
                        <span className="pill bad" key={s}>{s}</span>
                      ))}
                      {!j.gaps?.length && <span className="sub">none noted</span>}
                    </div>
                  </div>
                </div>

                {j.pitch_line && (
                  <div className="hook" style={{ margin: "16px 0 0" }}>
                    <span className="tag">Pitch line</span>
                    {j.pitch_line}
                  </div>
                )}

                {run && (
                  <div className="banner" style={{ marginTop: 16 }}>
                    <b>
                      Found {run.found}, queued {run.queued}.
                    </b>
                    {run.contacts.map((c) => (
                      <div key={c.name} style={{ marginTop: 8 }}>
                        <b>{c.name}</b> — {c.title} ({c.email})
                        <div style={{ color: "var(--muted)", marginTop: 2 }}>
                          {c.hook_auto ? "auto-hook: " : "hook: "}
                          {c.hook}
                        </div>
                      </div>
                    ))}
                    {run.skipped.map((s, i) => (
                      <div key={i} style={{ marginTop: 6, color: "var(--muted)" }}>
                        skipped {s.person ? `${s.person}: ` : ""}{s.reason}
                      </div>
                    ))}
                  </div>
                )}

                <div className="row" style={{ marginTop: 18 }}>
                  <button
                    className="primary"
                    disabled={busyId === j.id || !meta?.sourcing.any_configured}
                    onClick={() => void findContacts(j)}
                    title={
                      meta?.sourcing.any_configured
                        ? "Source people, write a grounded hook, queue a draft"
                        : "Add an Apollo API key in Settings first"
                    }
                  >
                    {busyId === j.id ? "Working…" : "Find contacts & draft"}
                  </button>
                  <select
                    value={j.status}
                    disabled={busyId === j.id}
                    onChange={(e) => void setJobStatus(j, e.target.value)}
                    style={{ width: "auto" }}
                  >
                    {STATUSES.map((s) => (
                      <option key={s} value={s}>{s}</option>
                    ))}
                  </select>
                  <a className="btn" href={j.url} target="_blank" rel="noreferrer">
                    <button className="ghost">Open JD ↗</button>
                  </a>
                </div>
              </div>
            )}
          </div>
        );
      })}
    </>
  );
}
