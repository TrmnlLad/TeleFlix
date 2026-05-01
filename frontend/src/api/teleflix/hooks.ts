import { useMutation } from "@tanstack/react-query";
import { apiClient, unwrapOrThrow } from "./client";
import { ApiError } from "./errors";
import type { components } from "./schema";

export type ResolveRequest = components["schemas"]["ResolveRequest"];
export type ResolveResponse = components["schemas"]["ResolveResponse"];

export function useResolveTitle() {
  return useMutation<ResolveResponse, ApiError, ResolveRequest>({
    mutationKey: ["resolve"],
    mutationFn: async (req) => {
      const result = await apiClient.POST("/resolve", { body: req });
      return unwrapOrThrow(result);
    },
    retry: (count, err) => count < 1 && err instanceof ApiError && err.retryable,
  });
}
