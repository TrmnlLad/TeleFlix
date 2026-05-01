// Build /iptv/image-proxy?u=… for a provider stream_icon URL.
// The provider serves icons over plain HTTP; routing through our proxy avoids
// browser mixed-content blocks and keeps SSRF tight via the backend allowlist.

import { apiUrl } from "@/lib/api-base";

export function logoUrl(streamIcon: string | null | undefined): string | undefined {
  if (!streamIcon) return undefined;
  const b64 = btoa(streamIcon).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return apiUrl(`/iptv/image-proxy?u=${b64}`);
}
