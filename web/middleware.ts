/**
 * The gate. Every request that is not a static asset passes through here,
 * which is the point: protecting only the pages would leave /api/* — the
 * proxy that answers with your whole database — open to anyone.
 */
import { NextRequest, NextResponse } from "next/server";

import { COOKIE, authRequired, isConfigured, verify } from "./lib/auth";

export const config = {
  // Everything except Next's own static output. The login page and the two
  // auth endpoints are allowed through in the body below rather than here,
  // so that this matcher stays the single place that decides what is exempt.
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};

const PUBLIC = ["/login", "/auth/login", "/auth/logout"];

export async function middleware(req: NextRequest) {
  if (!authRequired()) return NextResponse.next();

  const { pathname } = req.nextUrl;
  if (PUBLIC.includes(pathname)) return NextResponse.next();

  // Deployed with no password set. Serving the dashboard anyway is how this
  // got exposed in the first place, so refuse instead.
  if (!isConfigured()) {
    return new NextResponse(
      "JobPilot is deployed without AUTH_PASSWORD set, so it is refusing to " +
        "serve. Set AUTH_PASSWORD in the Vercel project settings and redeploy.",
      { status: 503, headers: { "content-type": "text/plain" } },
    );
  }

  if (await verify(req.cookies.get(COOKIE)?.value)) return NextResponse.next();

  // An expired session during a background fetch should surface in the UI as
  // "signed out", not as a login page parsed as JSON.
  if (pathname.startsWith("/api/")) {
    return NextResponse.json({ detail: "signed out — reload and log in" }, { status: 401 });
  }

  const url = req.nextUrl.clone();
  url.pathname = "/login";
  url.search = pathname === "/" ? "" : `?next=${encodeURIComponent(pathname + req.nextUrl.search)}`;
  return NextResponse.redirect(url);
}
