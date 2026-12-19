/**
 * Server-side proxy to the FastAPI service.
 *
 * Every browser call goes to /api/<anything> and is forwarded to the API with
 * the bearer token attached here, on the server. The token is read from a
 * non-NEXT_PUBLIC env var, so it is never serialised into the client bundle
 * and never reaches a browser — which is the whole reason this file exists
 * instead of the pages calling the API directly.
 */
import { NextRequest, NextResponse } from "next/server";

const API_URL = (process.env.JOBPILOT_API_URL || "http://localhost:8000").replace(/\/$/, "");
const API_TOKEN = process.env.JOBPILOT_API_TOKEN || "";

// Long-running pipeline calls (/score sleeps 6s between Gemini calls).
export const maxDuration = 300;
export const dynamic = "force-dynamic";

async function forward(req: NextRequest, path: string[]) {
  const target = `${API_URL}/${path.join("/")}${req.nextUrl.search}`;

  const headers: Record<string, string> = { Accept: "application/json" };
  if (API_TOKEN) headers["Authorization"] = `Bearer ${API_TOKEN}`;

  let body: string | undefined;
  if (req.method !== "GET" && req.method !== "HEAD") {
    const text = await req.text();
    if (text) {
      body = text;
      headers["Content-Type"] = req.headers.get("content-type") || "application/json";
    }
  }

  try {
    const res = await fetch(target, { method: req.method, headers, body, cache: "no-store" });
    const contentType = res.headers.get("content-type") || "";

    // The xlsx export streams bytes, not JSON — pass it through untouched.
    if (!contentType.includes("application/json")) {
      const buf = await res.arrayBuffer();
      return new NextResponse(buf, {
        status: res.status,
        headers: {
          "content-type": contentType || "application/octet-stream",
          ...(res.headers.get("content-disposition")
            ? { "content-disposition": res.headers.get("content-disposition")! }
            : {}),
        },
      });
    }

    const text = await res.text();
    return new NextResponse(text || "null", {
      status: res.status,
      headers: { "content-type": "application/json" },
    });
  } catch (e) {
    // A dead API should render as a readable message in the UI, not a crash.
    return NextResponse.json(
      { detail: `cannot reach JobPilot API at ${API_URL} — is it running? (${e})` },
      { status: 502 },
    );
  }
}

type Ctx = { params: Promise<{ path: string[] }> };

export async function GET(req: NextRequest, ctx: Ctx) {
  return forward(req, (await ctx.params).path);
}
export async function POST(req: NextRequest, ctx: Ctx) {
  return forward(req, (await ctx.params).path);
}
export async function PATCH(req: NextRequest, ctx: Ctx) {
  return forward(req, (await ctx.params).path);
}
export async function PUT(req: NextRequest, ctx: Ctx) {
  return forward(req, (await ctx.params).path);
}
export async function DELETE(req: NextRequest, ctx: Ctx) {
  return forward(req, (await ctx.params).path);
}
