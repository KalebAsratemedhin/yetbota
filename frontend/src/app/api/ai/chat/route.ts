import { NextRequest, NextResponse } from "next/server";

/** The gateway by default; AI_API_BASE_URL bypasses it. */
const AI_SERVICE_BASE =
  process.env.AI_API_BASE_URL?.trim() ||
  process.env.NEXT_PUBLIC_AI_API_BASE_URL?.trim() ||
  process.env.NEXT_PUBLIC_API_BASE_URL?.trim() ||
  "http://localhost:8083";

/** Server-only; must match INTERNAL_SERVICE_TOKEN on the AI service. */
const SERVICE_TOKEN =
  process.env.INTERNAL_SERVICE_TOKEN?.trim() || "dev-internal-token";

const VISITOR_COOKIE = "yb_visitor";
const UUID_RE = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

function clientIp(req: NextRequest): string {
  return (
    req.headers.get("x-forwarded-for")?.split(",")[0]?.trim() ||
    req.headers.get("x-real-ip")?.trim() ||
    ""
  );
}

/**
 * Same-origin proxy for RAG chat. AI service has no CORS middleware yet;
 * the browser talks to Next, Next forwards to the AI service.
 *
 * Signed-in requests carry the user's token. Public ones carry a visitor id and IP,
 * vouched for by the service token; the AI service enforces all limits.
 */
export async function POST(req: NextRequest) {
  const auth = req.headers.get("authorization")?.trim();

  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ detail: "Invalid JSON body" }, { status: 400 });
  }

  const upstream = `${AI_SERVICE_BASE.replace(/\/$/, "")}/chat`;
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  let newVisitorId: string | null = null;
  if (auth) {
    headers.Authorization = auth;
  } else {
    const existing = req.cookies.get(VISITOR_COOKIE)?.value;
    const visitorId =
      existing && UUID_RE.test(existing)
        ? existing
        : (newVisitorId = crypto.randomUUID());
    headers["X-Service-Token"] = SERVICE_TOKEN;
    headers["X-Visitor-Id"] = visitorId;
    headers["X-Client-IP"] = clientIp(req);
  }

  try {
    const res = await fetch(upstream, {
      method: "POST",
      headers,
      body: JSON.stringify(body),
      cache: "no-store",
    });
    const text = await res.text();
    const contentType = res.headers.get("content-type") ?? "application/json";
    const response = new NextResponse(text, {
      status: res.status,
      headers: { "Content-Type": contentType },
    });
    const retryAfter = res.headers.get("retry-after");
    if (retryAfter) response.headers.set("Retry-After", retryAfter);
    if (newVisitorId) {
      response.cookies.set(VISITOR_COOKIE, newVisitorId, {
        httpOnly: true,
        sameSite: "lax",
        secure: process.env.NODE_ENV === "production",
        path: "/api/ai",
        maxAge: 60 * 60 * 24 * 365,
      });
    }
    return response;
  } catch {
    return NextResponse.json(
      {
        detail:
          "The assistant is temporarily unavailable. Please try again later.",
      },
      { status: 502 }
    );
  }
}
