"use client";

import { useEffect, useState } from "react";
import { api, Meta, SendBudget } from "@/lib/api";

function Status({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  return (
    <tr>
      <td className="nowrap">
        <span className={`pill ${ok ? "ok" : "bad"}`}>{ok ? "ready" : "not set"}</span>
      </td>
      <td>{children}</td>
    </tr>
  );
}

export default function Settings() {
  const [meta, setMeta] = useState<Meta | null>(null);
  const [budget, setBudget] = useState<SendBudget | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    void (async () => {
      try {
        setMeta(await api.get<Meta>("/meta"));
        setBudget(await api.get<SendBudget>("/outreach/send-budget"));
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      }
    })();
  }, []);

  if (error) return (
    <>
      <h1>Settings</h1>
      <div className="banner bad">{error}</div>
    </>
  );
  if (!meta) return <div className="loading">Loading…</div>;

  return (
    <>
      <h1>Settings</h1>
      <p className="sub">
        Everything is configured by environment variable on the API, not here — this
        page reports what the running service can actually do.
      </p>

      <h2>Capabilities</h2>
      <div className="panel">
        <div className="scroll">
          <table>
            <tbody>
              <Status ok={meta.gemini_configured}>
                <strong>Gemini</strong> — scoring with <span className="mono">{meta.scoring_model}</span>,
                drafting with <span className="mono">{meta.draft_model}</span>.
                {!meta.gemini_configured && " Set GEMINI_API_KEY."}
              </Status>
              <Status ok={meta.telegram_configured}>
                <strong>Telegram</strong> — the daily digest.
                {!meta.telegram_configured && " Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."}
              </Status>
              <Status ok={meta.gmail_configured}>
                <strong>Gmail</strong> — sending approved drafts.
                {!meta.gmail_configured &&
                  " Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GMAIL_SENDER, then visit /gmail/oauth/start on the API to get a refresh token."}
              </Status>
              <Status ok={meta.auth_enabled}>
                <strong>API auth</strong> — bearer token.
                {meta.auth_enabled
                  ? " On."
                  : " Off. Fine on localhost; set API_TOKEN and REQUIRE_AUTH=true before deploying."}
              </Status>
            </tbody>
          </table>
        </div>
      </div>

      <h2>Sourcing providers</h2>
      <p className="sub">
        Free tiers, tracked locally so a runaway loop can&apos;t burn a month&apos;s quota.
        Apollo&apos;s people-search costs nothing; only revealing an email spends a credit.
      </p>
      <div className="panel">
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Provider</th>
                <th>State</th>
                <th>Used this month</th>
                <th>Remaining</th>
                <th>Role</th>
              </tr>
            </thead>
            <tbody>
              {meta.sourcing.providers.map((p) => (
                <tr key={p.provider}>
                  <td><strong>{p.provider}</strong></td>
                  <td>
                    <span className={`pill ${p.configured ? "ok" : ""}`}>
                      {p.configured ? "configured" : "no key"}
                    </span>
                  </td>
                  <td className="num">{p.used_this_month} / {p.monthly_budget}</td>
                  <td className="num">{p.remaining}</td>
                  <td style={{ fontSize: 13 }}>
                    {p.provider === "apollo"
                      ? "Finds people (free) and reveals work emails (1 credit)."
                      : p.provider === "pdl"
                      ? "Deepens profiles for personalisation. No emails on the free tier."
                      : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      <h2>Rails</h2>
      <div className="panel">
        <div className="panel-body">
          <ul style={{ margin: 0, paddingLeft: 20, color: "var(--ink-2)", fontSize: 14 }}>
            <li style={{ marginBottom: 7 }}>
              <strong>Daily send cap: {meta.daily_send_cap}</strong> — enforced by the API.
              {budget && ` ${budget.sent_today} used today.`}
            </li>
            <li style={{ marginBottom: 7 }}>
              <strong>No draft sends itself.</strong> Every message requires an explicit
              approve or send call made by you.
            </li>
            <li style={{ marginBottom: 7 }}>
              <strong>Hooks must be grounded.</strong> If the model can&apos;t cite a fact
              from the person&apos;s profile or the job description, the draft is skipped
              rather than written vaguely.
            </li>
            <li style={{ marginBottom: 7 }}>
              <strong>Plain text only</strong> — no HTML, no links, no tracking pixel on a
              first touch.
            </li>
            <li>
              <strong>Scoring thresholds:</strong> strong fit ≥ {meta.strong_fit_threshold}%,
              anything under {meta.min_fit_to_keep}% is auto-archived.
            </li>
          </ul>
        </div>
      </div>

      <h2>Linking Gmail</h2>
      <div className="panel">
        <div className="panel-body" style={{ fontSize: 14, color: "var(--ink-2)" }}>
          <ol style={{ paddingLeft: 20, margin: 0 }}>
            <li style={{ marginBottom: 7 }}>
              In Google Cloud Console (your personal account), enable the Gmail API and
              create an OAuth client of type <em>Web application</em>.
            </li>
            <li style={{ marginBottom: 7 }}>
              Add redirect URI{" "}
              <span className="mono">{"<API_URL>"}/gmail/oauth/callback</span>.
            </li>
            <li style={{ marginBottom: 7 }}>
              Put the client id and secret in the API&apos;s environment, restart, then open{" "}
              <span className="mono">/gmail/oauth/start</span> on the API and approve.
            </li>
            <li>
              Copy the returned <span className="mono">refresh_token</span> into{" "}
              <span className="mono">GOOGLE_REFRESH_TOKEN</span> and restart. Scope is{" "}
              <span className="mono">gmail.send</span> only — it cannot read your inbox.
            </li>
          </ol>
        </div>
      </div>
    </>
  );
}
