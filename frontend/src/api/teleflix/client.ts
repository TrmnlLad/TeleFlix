import createClient from "openapi-fetch";
import type { paths } from "./schema";
import { env } from "@/lib/env";
import { randomUuid } from "@/lib/random-uuid";
import { TELEFLIX_PROFILE_HEADER } from "@/lib/api-fetch";
import { useProfileStore } from "@/stores/profile-store";
import { ApiError } from "./errors";

export const apiClient = createClient<paths>({
  baseUrl: env.VITE_FLIXPOP_BASE,
});

apiClient.use({
  onRequest({ request }) {
    request.headers.set("X-Request-ID", randomUuid());
    const profileId = useProfileStore.getState().selectedId;
    if (profileId) request.headers.set(TELEFLIX_PROFILE_HEADER, profileId);
    return request;
  },
});

/**
 * Unwraps an openapi-fetch response. On error, throws an ApiError carrying the
 * backend's structured ErrorEnvelope (code, message, details, request_id).
 */
export async function unwrapOrThrow<T, E>(result: {
  data?: T;
  error?: E;
  response: Response;
}): Promise<T> {
  if (result.data !== undefined) return result.data;
  throw ApiError.fromResponse(result.response, result.error);
}
