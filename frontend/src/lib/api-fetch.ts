// Bare-fetch wrapper that injects the X-Teleflix-Profile header
// (Bigplans4 §5.8). The typed openapi-fetch client (api/teleflix/client.ts)
// already injects via its `apiClient.use({ onRequest })` middleware;
// this helper covers the bare-`fetch()` callsites.
//
// `sendBeacon` cannot carry custom headers (browser limitation). The
// release-on-unmount path in `iptv-player.tsx` falls back to the beacon
// without the header; the backend's `require_profile` defaults to
// `"default"` for header-less requests, so the audit log is the only
// thing that loses fidelity. Release is keyed by session_id, not
// profile_id, so correctness is preserved.

import { useProfileStore } from "@/stores/profile-store";

export const TELEFLIX_PROFILE_HEADER = "X-Teleflix-Profile";

export function withProfileHeader(init?: RequestInit): RequestInit {
  const headers = new Headers(init?.headers);
  const profileId = useProfileStore.getState().selectedId;
  if (profileId) headers.set(TELEFLIX_PROFILE_HEADER, profileId);
  return { ...init, headers };
}

/** `fetch` wrapper that injects the profile header. Use everywhere the
 * typed openapi-fetch client doesn't reach (bare m3u8 acquire, segment
 * release, status batch, etc.). */
export function apiFetch(
  input: RequestInfo | URL,
  init?: RequestInit,
): Promise<Response> {
  return fetch(input, withProfileHeader(init));
}
