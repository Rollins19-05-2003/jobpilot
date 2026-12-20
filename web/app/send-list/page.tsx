"use client";

import { useCallback, useEffect, useState } from "react";
import { api, SendRow } from "@/lib/api";

/** The paste-and-send view.
 *
 *  Deliberately needs no Gmail credentials: everything required to send a
 *  message by hand is on the row, with one-click copy for each part and a
 *  CSV of the lot. Sending stays a human act — this page just removes the
 *  retyping. */
export default function SendListPage() {
  const [rows, setRows] = useState<SendRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState("");
  const [copied, setCopied] = useState<string>("");
  const [open, setOpen] = useState<number | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setErr("");
    try {
      setRows(await api.get<SendRow[]>("/outreach/send-list"));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function copy(text: string, tag: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(tag);
      setTimeout(() => setCopied((c) => (c === tag ? "" : c)), 1400);
    } catch {
      setErr("clipboard blocked by the browser — select the text manually");
    }
  }

  const allEmails = rows.map((r) => r.email).filter(Boolean).join(", ");

  return (
    <>
      <div className="row" style={{ justifyContent: "space-between", marginBottom: 14 }}>
        <div>
          <h2 style={{ margin: 0 }}>Send list</h2>
          <p style={{ margin: "4px 0 0", color: "var(--muted)", fontSize: 13 }}>
            {rows.length} message{rows.length === 1 ? "" : "s"} ready to paste. Nothing here
            has been sent, and this page cannot send.
          </p>
        </div>
        <div className="row">
          <button className="sm" onClick={() => void load()} disabled={loading}>
            {loading ? "Loading…" : "Refresh"}
          </button>
          <button
            className="sm"
            onClick={() => void copy(allEmails, "all-emails")}
            disabled={!rows.length}
          >
            {copied === "all-emails" ? "Copied!" : "Copy all addresses"}
          </button>
          <a className="sm button" href="/api/outreach/send-list.csv">
            Download CSV
          </a>
        </div>
      </div>

      {err && <div className="panel error">{err}</div>}

      {!loading && !rows.length && (
        <div className="panel">
          <p style={{ margin: 0 }}>
            Nothing drafted yet. Go to <a href="/jobs">Jobs</a>, tick the openings you want,
            and press <strong>Draft outreach for selected</strong>.
          </p>
        </div>
      )}

      {rows.map((r) => {
        const isOpen = open === r.draft_id;
        const full = `${r.subject}\n\n${r.body}`;
        return (
          <div className="panel" key={r.draft_id} style={{ marginBottom: 10 }}>
            <div className="panel-head">
              <div style={{ minWidth: 0, flex: 1 }}>
                <h3 style={{ margin: 0 }}>
                  {r.contact ?? "(unnamed)"}{" "}
                  <span style={{ fontWeight: 400, color: "var(--muted)" }}>
                    · {r.role_title || r.persona} · {r.company}
                  </span>
                </h3>
                <div style={{ fontSize: 13, marginTop: 3 }}>
                  <span className="mono">{r.email}</span>{" "}
                  {r.email_verified ? (
                    <span className="pill good" title="provider verified this address">
                      verified
                    </span>
                  ) : (
                    <span className="pill warn" title="inferred from the company pattern — check before sending">
                      unverified
                    </span>
                  )}
                  {r.opening && (
                    <span style={{ color: "var(--muted)" }}> · re: {r.opening}</span>
                  )}
                </div>
              </div>
              <div className="row">
                <button className="sm" onClick={() => void copy(r.email, `e${r.draft_id}`)}>
                  {copied === `e${r.draft_id}` ? "Copied!" : "Copy email"}
                </button>
                <button className="sm" onClick={() => void copy(r.subject, `s${r.draft_id}`)}>
                  {copied === `s${r.draft_id}` ? "Copied!" : "Copy subject"}
                </button>
                <button className="sm primary" onClick={() => void copy(full, `m${r.draft_id}`)}>
                  {copied === `m${r.draft_id}` ? "Copied!" : "Copy message"}
                </button>
                <button className="sm" onClick={() => setOpen(isOpen ? null : r.draft_id)}>
                  {isOpen ? "Hide" : "Read"}
                </button>
              </div>
            </div>

            <div style={{ fontSize: 14, marginTop: 8 }}>
              <strong>{r.subject}</strong>
            </div>
            {isOpen && (
              <pre
                style={{
                  whiteSpace: "pre-wrap",
                  fontFamily: "inherit",
                  fontSize: 14,
                  lineHeight: 1.55,
                  marginTop: 8,
                  padding: 12,
                  borderRadius: 8,
                  background: "var(--panel-2, rgba(127,127,127,0.08))",
                  overflowX: "auto",
                }}
              >
                {r.body}
              </pre>
            )}
          </div>
        );
      })}
    </>
  );
}
