// localStorage TTL cache for channel up/down status.
//
// **Auto-probing is DISABLED** — the backend /iptv/probe/{stream_id} endpoint
// is a real upstream Range request that drives the provider's active_cons
// counter 0→1 and holds it 30-60s. With max_connections=1 a single probe
// locks the slot for everyone. Confirmed empirically 2026-04-27.
//
// What we CAN do cheaply (no upstream cost):
//   1. Use EPG-now presence as a "very likely live" signal — handled inline
//      in <ChannelRailRow> via useEpgNow().
//   2. Remember channels that just failed with reason=offline_placeholder so
//      the user doesn't re-click them. That's what `markOffline` does.
//
// `probeIfStale` and `subscribe` remain as a no-op + unused-listener
// scaffold respectively. They're kept because rail code calls them and
// the maintenance cost is zero; if/when we revisit auto-probing the
// public surface stays the same.

const CACHE_KEY = "teleflix-iptv-channel-status-v1";
const TTL_MS = 10 * 60 * 1000;
const OFFLINE_TTL_MS = 5 * 60 * 1000;

export type ChannelStatus = "live" | "down" | "unknown";

interface CachedStatus {
  status: "live" | "down";
  checkedAt: number;
}

type CacheShape = Record<number, CachedStatus>;

function loadCache(): CacheShape {
  try {
    const raw = localStorage.getItem(CACHE_KEY);
    return raw ? (JSON.parse(raw) as CacheShape) : {};
  } catch {
    return {};
  }
}

function saveCache(cache: CacheShape): void {
  try {
    localStorage.setItem(CACHE_KEY, JSON.stringify(cache));
  } catch {
    // localStorage quota or disabled — silently ignore; status reverts to "unknown".
  }
}

const _subscribers = new Map<number, Set<(s: ChannelStatus) => void>>();

function notify(streamId: number, status: ChannelStatus): void {
  _subscribers.get(streamId)?.forEach((fn) => fn(status));
}

export function getCachedStatus(streamId: number): ChannelStatus {
  const cache = loadCache();
  const row = cache[streamId];
  if (!row) return "unknown";
  // "down" entries have a shorter TTL than the generic 10-min so a transiently
  // offline channel doesn't stay red after the upstream comes back.
  const ttl = row.status === "down" ? OFFLINE_TTL_MS : TTL_MS;
  if (Date.now() - row.checkedAt > ttl) return "unknown";
  return row.status;
}

/** Remember a stream as offline (writes through localStorage + notifies subscribers).
 * Called when an acquire attempt returns reason=offline_placeholder so the rail can
 * surface the failure to anyone else looking at the same channel. */
export function markOffline(streamId: number): void {
  const cache = loadCache();
  cache[streamId] = { status: "down", checkedAt: Date.now() };
  saveCache(cache);
  notify(streamId, "down");
}

export function probeIfStale(_streamId: number): void {
  // No-op. See file header for why auto-probing is disabled.
}

export function subscribe(streamId: number, cb: (s: ChannelStatus) => void): () => void {
  let set = _subscribers.get(streamId);
  if (!set) {
    set = new Set();
    _subscribers.set(streamId, set);
  }
  set.add(cb);
  return () => {
    set?.delete(cb);
    if (set?.size === 0) _subscribers.delete(streamId);
  };
}
