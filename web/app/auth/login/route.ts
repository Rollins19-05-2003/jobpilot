import { NextRequest, NextResponse } from "next/server";

import { COOKIE, isConfigured, mint, password, safeEqual } from "../../../lib/auth";

export const dynamic = "force-dynamic";

/**
 * Best-effort brute-force brake. Each serverless instance has its own memory,
 * so a determined attacker spread across instances gets more than MAX tries —
 * this is friction, not a guarantee. The actual defence is a long password,
 * which is why the setup instructions generate one rather than ask for one.
 */
const WINDOW_MS = 15 * 60 * 1000;
const MAX_ATTEMPTS = 8;
const attempts = new Map<string, { n: number; resets: number }>();

function rateLimited(ip: string): boolean {
  const now = Date.now();
  const rec = attempts.get(ip);
  if (!rec || now > rec.resets) {
    attempts.set(ip, { n: 1, resets: now + WINDOW_MS });
    return false;
  }
  rec.n += 1;
  return rec.n > MAX_ATTEMPTS;
}

export async function POST(req: NextRequest) {
  if (!isConfigured()) {
    return NextResponse.json({ detail: "AUTH_PASSWORD is not set on this deployment" }, { status: 503 });
  }

  const ip = req.headers.get("x-forwarded-for")?.split(",")[0]?.trim() || "local";
  if (rateLimited(ip)) {
    return NextResponse.json(
      { detail: "too many attempts — wait 15 minutes" },
      { status: 429 },
    );
  }

  const body = await req.json().catch(() => ({}));
  const supplied = typeof body?.password === "string" ? body.password : "";

  if (!safeEqual(supplied, password())) {
    // A wrong password should cost something, so guessing is slow even
    // before the counter above kicks in.
    await new Promise((r) => setTimeout(r, 600));
    return NextResponse.json({ detail: "wrong password" }, { status: 401 });
  }

  attempts.delete(ip);
  const res = NextResponse.json({ ok: true });
  res.cookies.set(COOKIE, await mint(), {
    httpOnly: true,                            // unreachable from any script
    secure: process.env.NODE_ENV === "production",
    sameSite: "lax",                           // survives a normal link click
    path: "/",
    maxAge: 30 * 24 * 60 * 60,
  });
  return res;
}
