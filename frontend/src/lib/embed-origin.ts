// VidFast's embed needs WebCrypto (crypto.subtle), which only exists in a
// secure context. An https iframe only counts as secure when every ancestor
// page is secure too. So when TeleFlix is served over plain http from a LAN IP
// or .local name, the VidFast iframe dies with "(555) Oops! Something went
// wrong." localhost / 127.0.0.1 are secure even over http, and so is
// https://<lan-ip>:5175 (pnpm dev:https).
//
// When this returns true, the watch page skips the iframe and goes straight
// to ad-free HLS. That path is proxied through our backend, so it plays from
// any origin.
export function isIframeEmbedBlocked(): boolean {
  return !window.isSecureContext;
}
