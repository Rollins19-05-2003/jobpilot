"use client";

import { useState } from "react";

/**
 * Only ever redirect to a path on this site. An attacker who can choose
 * ?next= could otherwise bounce you to a lookalike login on their own host
 * the moment a real sign-in succeeds. "//evil.com" addresses another host
 * despite starting with a slash, hence the second check.
 */
function safeNext(next: string | null): string {
  if (!next || !next.startsWith("/") || next.startsWith("//")) return "/";
  return next;
}

export default function LoginPage() {
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const res = await fetch("/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => null);
        setError(data?.detail || `login failed (${res.status})`);
        setPassword("");
        setBusy(false);
        return;
      }
      // A full navigation rather than a client push: every page fetches on
      // mount, and this guarantees they all start from a logged-in state.
      const next = new URLSearchParams(window.location.search).get("next");
      window.location.href = safeNext(next);
    } catch {
      setError("could not reach the server");
      setBusy(false);
    }
  }

  return (
    <div className="login-wrap">
      <form className="login-card" onSubmit={submit}>
        <div className="login-brand">
          <span className="dot">◆</span> JobPilot
        </div>
        <p className="login-sub">This dashboard is private. Sign in to continue.</p>

        <label className="field">
          <span>Password</span>
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="current-password"
            autoFocus
            required
          />
        </label>

        {error && <p className="login-error" role="alert">{error}</p>}

        <button type="submit" className="primary login-submit" disabled={busy || !password}>
          {busy ? "Checking…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}
