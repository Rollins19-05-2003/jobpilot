/**
 * Single-user session auth for the dashboard.
 *
 * Why this exists: the API has always been bearer-protected, but the Next.js
 * proxy at /api/* attaches that bearer itself, server-side. So the token was
 * never exposed — and neither was anything else protected. Anyone who knew
 * the Vercel URL could read every job, contact and draft, and spend Gemini
 * and Hunter credits. The token secured the API from the internet; nothing
 * secured the proxy. This module is the missing half.
 *
 * Everything here uses Web Crypto rather than node:crypto because it runs in
 * the Edge middleware as well as in Node route handlers.
 */

export const COOKIE = "jobpilot_session";

/** 30 days. Long, because the alternative is re-typing a password on a phone
 *  at 8am, and a cookie that annoys its owner gets replaced by no cookie. */
const TTL_MS = 30 * 24 * 60 * 60 * 1000;

const enc = new TextEncoder();

function b64url(buf: ArrayBuffer): string {
  let s = "";
  for (const b of new Uint8Array(buf)) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function hmac(secret: string, message: string): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  return b64url(await crypto.subtle.sign("HMAC", key, enc.encode(message)));
}

/**
 * Constant-time comparison. `a === b` returns as soon as two bytes differ,
 * so the time it takes reveals how many leading characters a guess got
 * right — enough to recover a secret one character at a time. This always
 * walks the full length.
 */
export function safeEqual(a: string, b: string): boolean {
  const x = enc.encode(a);
  const y = enc.encode(b);
  let diff = x.length ^ y.length;
  const n = Math.max(x.length, y.length);
  for (let i = 0; i < n; i++) diff |= (x[i] ?? 0) ^ (y[i] ?? 0);
  return diff === 0;
}

/**
 * NOTE: Next.js inlines process.env references into the Edge bundle at BUILD
 * time, so changing these in the Vercel dashboard requires a redeploy to take
 * effect — editing the variable alone will not change who can log in.
 */
export const password = () => process.env.AUTH_PASSWORD || "";

/** Signing key. Falls back to the password so there is only one required
 *  secret; the useful side effect is that changing the password invalidates
 *  every existing session, which is exactly what you want from a password
 *  change. */
export const secret = () => process.env.AUTH_SECRET || password();

export const isConfigured = () => password().length > 0;

/** Vercel sets this on every deployment. */
export const isHosted = () => process.env.VERCEL === "1";

/**
 * Auth is optional for `npm run dev` — the same convenience the API makes
 * with API_TOKEN — but mandatory once deployed. A hosted instance with no
 * password must fail closed rather than quietly serve the dashboard to the
 * internet, which is the exact failure this module was written to end.
 */
export const authRequired = () => isConfigured() || isHosted();

export async function mint(): Promise<string> {
  const expiry = String(Date.now() + TTL_MS);
  return `${expiry}.${await hmac(secret(), expiry)}`;
}

export async function verify(token: string | undefined): Promise<boolean> {
  if (!token || !secret()) return false;
  const dot = token.lastIndexOf(".");
  if (dot < 1) return false;
  const expiry = token.slice(0, dot);
  const ms = Number(expiry);
  // Expiry is not a secret, so returning early on an old cookie leaks nothing.
  if (!Number.isFinite(ms) || ms < Date.now()) return false;
  return safeEqual(token.slice(dot + 1), await hmac(secret(), expiry));
}
