import { NextRequest, NextResponse } from "next/server";

import { COOKIE } from "../../../lib/auth";

export const dynamic = "force-dynamic";

/** A GET so it can be a plain link in the nav — there is nothing to protect
 *  against here, since the worst a forged logout can do is sign you out. */
export async function GET(req: NextRequest) {
  const res = NextResponse.redirect(new URL("/login", req.url));
  res.cookies.set(COOKIE, "", { httpOnly: true, path: "/", maxAge: 0 });
  return res;
}
