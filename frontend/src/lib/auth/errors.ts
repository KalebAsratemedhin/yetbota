import type { FetchBaseQueryError } from "@reduxjs/toolkit/query";
import type { ApiErrorBody, ApiErrorPayload } from "@/lib/auth/types";

function isApiErrorPayload(value: unknown): value is ApiErrorPayload {
  return (
    !!value &&
    typeof value === "object" &&
    "code" in value &&
    "message" in value &&
    typeof (value as ApiErrorPayload).code === "string" &&
    typeof (value as ApiErrorPayload).message === "string"
  );
}

/** Extract OpenAPI-shaped `{ error: { code, message, details? } }` from an RTK error. */
export function getApiErrorPayload(error: unknown): ApiErrorPayload | null {
  if (!error || typeof error !== "object" || !("status" in error)) return null;
  const data = (error as FetchBaseQueryError).data;
  if (!data || typeof data !== "object" || !("error" in data)) return null;

  const body = data as ApiErrorBody | { error: string };
  if (typeof body.error === "string") {
    return { code: "INTERNAL_ERROR", message: body.error };
  }
  if (isApiErrorPayload(body.error)) return body.error;
  return null;
}

/**
 * User-facing message for a failed request. Never returns raw server text
 * (field names, limits, stack traces); only fixed, friendly copy.
 */
export function getApiErrorMessage(error: unknown, fallback = "Something went wrong. Please try again."): string {
  const payload = getApiErrorPayload(error);
  if (payload) {
    if (payload.details?.some((d) => d.field.endsWith("duration_ms"))) {
      return "Clips must be 10 seconds or shorter.";
    }
    switch (payload.code) {
      case "INVALID_CREDENTIALS":
        return "Incorrect username or password.";
      case "USERNAME_TAKEN":
        return "That username is already taken.";
      case "UNAUTHORIZED":
        return "Please sign in and try again.";
      case "LOGIN_REQUIRED":
        return "You've used your free messages. Sign in to keep chatting.";
      case "NOT_FOUND":
        return "We couldn't find that. It may have been removed.";
      case "VALIDATION_FAILED":
        return "Some details aren't valid. Please check and try again.";
    }
  }

  if (!error || typeof error !== "object" || !("status" in error)) return fallback;

  const status = (error as FetchBaseQueryError).status;
  if (status === "FETCH_ERROR" || status === "TIMEOUT_ERROR") {
    return "Unable to connect. Please check your connection and try again.";
  }
  if (status === 401) return "Please sign in and try again.";
  if (status === 403) return "You don't have permission to do that.";
  if (status === 404) return "We couldn't find that. It may have been removed.";
  if (status === 413) return "That file is too large.";
  if (status === 429) return "Too many attempts. Please wait a moment and try again.";

  return fallback;
}

/** Only honor relative paths so ?next= cannot open-redirect. */
export function safeNextPath(raw: string | null): string {
  if (!raw) return "/";
  if (!raw.startsWith("/") || raw.startsWith("//")) return "/";
  return raw;
}
