// Re-uses the existing teleflix typed client (openapi-fetch + zod). Backend OpenAPI
// regen via `pnpm gen:all` flows new /iptv/* routes into ./schema.ts automatically.

export { apiClient, unwrapOrThrow } from "@/api/teleflix/client";
export { ApiError } from "@/api/teleflix/errors";
export type { components, paths } from "@/api/teleflix/schema";
