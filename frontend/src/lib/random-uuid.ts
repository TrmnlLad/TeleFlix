// crypto.randomUUID() requires a secure context (HTTPS or localhost). When this app is
// served over plain HTTP via a LAN hostname (e.g., the .local Bonjour name), iOS Safari
// treats it as non-secure and `crypto.randomUUID` is undefined. crypto.getRandomValues()
// is available in non-secure contexts, so we construct an RFC 4122 v4 UUID from it.

export function randomUuid(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") {
    return c.randomUUID();
  }
  if (c && typeof c.getRandomValues === "function") {
    const bytes = new Uint8Array(16);
    c.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
    bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant 10
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  // Last-ditch fallback. Not cryptographic, but request IDs only need to be unique-ish.
  const rand = () => Math.floor(Math.random() * 0x10000).toString(16).padStart(4, "0");
  return `${rand()}${rand()}-${rand()}-4${rand().slice(1)}-${rand()}-${rand()}${rand()}${rand()}`;
}
