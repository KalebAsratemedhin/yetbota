import { createApi } from "@reduxjs/toolkit/query/react";
import { createReauthBaseQuery } from "@/lib/api/createReauthBaseQuery";
import type { ChatRequest, ChatResponse } from "@/lib/ai/types";

/**
 * Browser calls same-origin Next proxy (`/api/ai`) to avoid AI-service CORS.
 * The route forwards to the gateway, or to `AI_API_BASE_URL` when set.
 */
export const AI_API_BASE = "/api/ai";

export const aiApi = createApi({
  reducerPath: "aiApi",
  // AI service verifies tokens, so expired ones must be refreshed here too.
  baseQuery: createReauthBaseQuery(AI_API_BASE),
  endpoints: (build) => ({
    chat: build.mutation<ChatResponse, ChatRequest>({
      query: (body) => ({
        url: "/chat",
        method: "POST",
        body,
      }),
    }),
  }),
});

export const { useChatMutation } = aiApi;
