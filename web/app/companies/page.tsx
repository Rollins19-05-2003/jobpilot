"use client";

import { useCallback, useEffect, useState } from "react";
import { api, Company } from "@/lib/api";

const STATUSES = ["not_started", "researching", "outreaching", "paused", "done"];

export default function Companies() {
  const [rows, setRows] = useState<Company[]>([]);
  const [tier, setTier] = useState("");
  const [priority, setPriority] = useState("");
  const [status, setStatus] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    setError("");
    try {
      const qs = new URLSearchParams();
      if (tier) qs.set("tier", tier);
      if (priority) qs.set("priority", priority);
      if (status) qs.set("status", status);
      setRows(await api.get<Company[]>(`/companies?${qs}`));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, [tier, priority, status]);

  useEffect(() => {
    void load();
  }, [load]);

  async function seed() {
    setBusy(true);
    try {
      await api.post("/companies/seed");
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function update(c: Company, patch: Record<string, string>) {
    try {
      await api.patch(`/companies/${c.id}`, patch);
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  return (
    <>
      <h1>Target companies</h1>
      <p className="sub">
        Five tiers, worked top-down. Autopilot adds rows automatically when a job turns
        up at an employer that isn&apos;t on the list yet.
      </p>

      <div className="filters">
        <select value={tier} onChange={(e) => setTier(e.target.value)}>
          <option value="">All tiers</option>
          {[1, 2, 3, 4, 5].map((t) => (
            <option key={t} value={t}>Tier {t}</option>
          ))}
        </select>
        <select value={priority} onChange={(e) => setPriority(e.target.value)}>
          <option value="">Any priority</option>
          <option value="high">High</option>
          <option value="med">Medium</option>
          <option value="low">Low</option>
        </select>
        <select value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">Any status</option>
          {STATUSES.map((s) => (
            <option key={s} value={s}>{s}</option>
          ))}
        </select>
        <button onClick={() => void seed()} disabled={busy}>
          {busy ? "Seeding…" : "Seed from companies.json"}
        </button>
        <a href="/api/export/tracker.xlsx">
          <button className="ghost">Export .xlsx</button>
        </a>
        <span style={{ color: "var(--muted)", fontSize: 13 }}>{rows.length} shown</span>
      </div>

      {error && <div className="banner bad">{error}</div>}
      {loading && <div className="loading">Loading…</div>}

      {!loading && rows.length === 0 && (
        <div className="panel">
          <div className="empty">
            <strong>No companies yet.</strong>
            Click “Seed from companies.json” to load your 50 targets.
          </div>
        </div>
      )}

      {rows.length > 0 && (
        <div className="panel">
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Tier</th>
                  <th>Company</th>
                  <th>Why</th>
                  <th>People</th>
                  <th>Priority</th>
                  <th>Status</th>
                  <th>Links</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((c) => (
                  <tr key={c.id}>
                    <td className="nowrap mono" style={{ fontSize: 12 }}>
                      {c.tier ? `T${c.tier}` : "—"}
                    </td>
                    <td className="nowrap">
                      <strong>{c.name}</strong>
                      <div style={{ fontSize: 12, color: "var(--muted)" }}>{c.hq_location}</div>
                    </td>
                    <td style={{ maxWidth: 380, fontSize: 13 }}>{c.why_target}</td>
                    <td className="num">{c.contacts}</td>
                    <td className="nowrap">
                      <select
                        value={c.priority}
                        onChange={(e) => void update(c, { priority: e.target.value })}
                        style={{ width: "auto", fontSize: 12, padding: "3px 6px" }}
                      >
                        <option value="high">high</option>
                        <option value="med">med</option>
                        <option value="low">low</option>
                      </select>
                    </td>
                    <td className="nowrap">
                      <select
                        value={c.status}
                        onChange={(e) => void update(c, { status: e.target.value })}
                        style={{ width: "auto", fontSize: 12, padding: "3px 6px" }}
                      >
                        {STATUSES.map((s) => (
                          <option key={s} value={s}>{s}</option>
                        ))}
                      </select>
                    </td>
                    <td className="nowrap" style={{ fontSize: 13 }}>
                      {c.linkedin_people_url && (
                        <a href={c.linkedin_people_url} target="_blank" rel="noreferrer">
                          people
                        </a>
                      )}
                      {c.linkedin_people_url && c.careers_url && " · "}
                      {c.careers_url && (
                        <a href={c.careers_url} target="_blank" rel="noreferrer">
                          careers
                        </a>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </>
  );
}
