import { z } from "zod";

const Env = z.object({
  // Empty string is a deliberate option — it makes the API client use relative URLs that
  // hit Vite's proxy. Set to an absolute URL only when calling the backend cross-origin
  // (e.g., during deployed-only builds where Vite isn't in the path).
  VITE_FLIXPOP_BASE: z
    .string()
    .refine((v) => v === "" || /^https?:\/\//.test(v), {
      message: "Must be empty (use Vite proxy) or an http(s) URL",
    })
    // Unset = same origin (Docker/nginx, Vite proxy), so a build without a
    // .env file still boots instead of throwing before the first render.
    .default(""),
  VITE_TMDB_TOKEN: z.string().min(20, "Set VITE_TMDB_TOKEN in .env"),
  VITE_BUILD_SHA: z.string().default("dev"),
});

export const env = Env.parse(import.meta.env);
