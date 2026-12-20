"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { Draft, Job, Meta, SendBudget, api, postedAge, scoreClass } from "@/lib/api";

type Stats = {
  sent: number;
  replies: number;
  reply_rate_pct: number;
  followups_due: number;
  advice?: string;
};

export default function Today() {
  const [meta, setMeta] = useState<Meta | null>(null);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [queue, setQueue] = useState<Draft[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [budget, setBudget] = useState<SendBudget | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [note, setNote] = useState("");

  const load = useCallback(async () => {
    setError("");
    try {
      const [m, j, q, s, b] = await Promise.all([
        api.get<Meta>("/meta"),
        api.get<Job[]>("/jobs?status=found"),
        api.get<Draft[]>("/outreach/queue"),
        api.get<Stats>("/outreach/stats"),
        api.get<SendBudget>("/outreach/send-budget"),
      ]);
      setMeta(m);
      setJobs(j);
      setQueue(q);
      setStats(s);
      setBudget(b);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function run(path: string, label: string) {
    setBusy(label);
    setNote("");
    setError("");
    try {
      const result = await api.post<Record<string, unknown>>(path);
      setNote(`${label}: ${JSON.stringify(result)}`);
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  }

  if (error && !meta) {
    return (
      <>
        <h1>Today</h1>
        <div className="banner bad">
          <b>Can&apos;t reach the API.</b> {error}
        </div>
      </>
    );
  }
  if (!meta) return <div className="loading">Loading…</div>;

  const strong = jobs.filter((j) => (j.fit_score ?? 0) >= meta.strong_fit_threshold);
  const waiting = queue.filter((d) => d.status !== "failed");
  const failed = queue.filter((d) => d.status === "failed");

  return (
    <>
      <h1>Today</h1>
      <p className="sub">
        {meta.scoring_model} scoring · {meta.draft_model} drafting
        {meta.auth_enabled ? " · authenticated" : " · auth off"}
      </p>

      <div className="tiles">
        <div className="tile">
          <div className="label">Open roles</div>
          <div className="value">{jobs.length}</div>
          <div className="foot">unworked, status “found”</div>
        </div>
        <div className="tile">
          <div className="label">Strong fits</div>
          <div className="value accent">{strong.length}</div>
          <div className="foot">≥ {meta.strong_fit_threshold}% match</div>
        </div>
        <div className="tile">
          <div className="label">Queue</div>
          <div className="value">{waiting.length}</div>
          <div className="foot">drafts awaiting you</div>
        </div>
        <div className="tile">
          <div className="label">Sends left today</div>
          <div className={`value ${budget && budget.remaining > 0 ? "ok" : "bad"}`}>
            {budget ? budget.remaining : "—"}
          </div>
          <div className="foot">cap {meta.daily_send_cap}/day</div>
        </div>
        <div className="tile">
          <div className="label">Reply rate</div>
          <div className="value">{stats ? `${stats.reply_rate_pct}%` : "—"}</div>
          <div className="foot">{stats ? `${stats.replies}/${stats.sent} sent` : ""}</div>
        </div>
      </div>

      {stats?.advice && (
        <div className="banner bad">
          <b>Stop and rewrite.</b> {stats.advice}
        </div>
      )}
      {!meta.sourcing.any_configured && (
        <div className="banner">
          <b>No sourcing provider configured.</b> Autopilot can score and draft, but it
          can&apos;t find humans until you add an Apollo key. See{" "}
          <Link href="/settings">Settings</Link>.
        </div>
      )}
      {!meta.gmail_configured && (
        <div className="banner">
          <b>Gmail not linked.</b> Drafts will queue but can&apos;t be sent yet.{" "}
          <Link href="/settings">Link it</Link>.
        </div>
      )}
      {failed.length > 0 && (
        <div className="banner bad">
          <b>{failed.length} send{failed.length > 1 ? "s" : ""} failed.</b>{" "}
          <Link href="/outreach">Review the queue</Link>.
        </div>
      )}

      <h2>Run the pipeline</h2>
      <div className="row">
        <button onClick={() => run("/ingest", "ingest")} disabled={!!busy}>
          {busy === "ingest" ? "Fetching…" : "Fetch new jobs"}
        </button>
        <button onClick={() => run("/score", "score")} disabled={!!busy}>
          {busy === "score" ? "Scoring…" : "Score unscored"}
        </button>
        <button onClick={() => run("/autopilot/daily", "autopilot")} disabled={!!busy || !meta.sourcing.any_configured}>
          {busy === "autopilot" ? "Sourcing…" : "Autopilot: source + draft"}
        </button>
        <button onClick={() => run("/digest", "digest")} disabled={!!busy || !meta.telegram_configured}>
          {busy === "digest" ? "Sending…" : "Send Telegram digest"}
        </button>
      </div>
      {note && <div className="banner ok mono" style={{ fontSize: 12 }}>{note}</div>}
      {error && <div className="banner bad">{error}</div>}
      <p className="sub" style={{ marginTop: 10 }}>
        Scoring sleeps 6s between Gemini calls to stay inside the free tier — a full
        batch takes a few minutes.
      </p>

      <h2>Best open roles</h2>
      <div className="panel">
        {jobs.length === 0 ? (
          <div className="empty">
            <strong>Nothing in the pipeline.</strong>
            Run “Fetch new jobs” to pull from your target boards.
          </div>
        ) : (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Fit</th>
                  <th>Role</th>
                  <th>Company</th>
                  <th>Location</th>
                  <th>Found</th>
                </tr>
              </thead>
              <tbody>
                {jobs.slice(0, 8).map((j) => (
                  <tr key={j.id}>
                    <td className="nowrap">
                      <span className={`score ${scoreClass(j.fit_score)}`}>
                        {j.fit_score ?? "—"}
                      </span>
                    </td>
                    <td>
                      <strong>
                        <a href={j.url} target="_blank" rel="noreferrer">
                          {j.title}
                        </a>
                      </strong>
                      {j.verdict && (
                        <div style={{ fontSize: 13, color: "var(--muted)", marginTop: 2 }}>
                          {j.verdict}
                        </div>
                      )}
                    </td>
                    <td className="nowrap">{j.company}</td>
                    <td className="nowrap">{j.location}</td>
                    <td className="nowrap" style={{ color: "var(--muted)", fontSize: 13 }}>
                      <span style={{ color: postedAge(j).fresh ? "var(--good)" : undefined,
                                     fontWeight: postedAge(j).fresh ? 600 : undefined }}>
                        {postedAge(j).label}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
      {jobs.length > 8 && (
        <p className="sub" style={{ marginTop: 10 }}>
          <Link href="/jobs">See all {jobs.length} →</Link>
        </p>
      )}

      {waiting.length > 0 && (
        <>
          <h2>Waiting on you</h2>
          <div className="panel">
            <div className="scroll">
              <table>
                <thead>
                  <tr>
                    <th>Contact</th>
                    <th>Company</th>
                    <th>About</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>
                  {waiting.slice(0, 5).map((d) => (
                    <tr key={d.id}>
                      <td><strong>{d.contact}</strong></td>
                      <td className="nowrap">{d.company}</td>
                      <td>{d.job_title || d.subject}</td>
                      <td className="nowrap">
                        <span className={`pill ${d.status === "approved" ? "ok" : "warn"}`}>
                          {d.status}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
          <p className="sub" style={{ marginTop: 10 }}>
            <Link href="/outreach">Review and send →</Link>
          </p>
        </>
      )}
    </>
  );
}
