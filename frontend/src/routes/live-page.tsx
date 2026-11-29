// /live and /live/watch/:streamId — single rail-driven IPTV page.
//
// The acquire-stream useQuery is preserved byte-for-byte from the deleted
// live-watch-page.tsx (queryKey ["iptv","acquire",streamId], retry:false,
// staleTime:0, gcTime:0). Slot release on unmount lives inside <IptvPlayer>.

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { ApiError } from "@/api/teleflix/errors";
import type { LiveChannel } from "@/api/iptv/hooks";
import { ErrorState } from "@/components/error-state";
import { LoadingSpinner } from "@/components/loading-spinner";
import { ChannelRail } from "@/features/iptv/channel-rail";
import { NowPlayingStrip } from "@/features/iptv/now-playing-strip";
import { SlotBusyBanner } from "@/features/iptv/slot-busy-banner";
import { UpNextRow } from "@/features/iptv/up-next-row";
import { IptvPlayer } from "@/features/player/iptv-player";
import { apiUrl } from "@/lib/api-base";
import { markOffline } from "@/lib/channel-status-cache";
import { apiFetch } from "@/lib/api-fetch";
import { stripCategoryPrefix } from "@/lib/category-prefix";
import { isNative } from "@/lib/native";
import { stopNativeIptv } from "@/plugins/iptv-native";
import { useIptvRecents } from "@/stores/iptv-recents";
import { useProfileStore } from "@/stores/profile-store";

interface AcquireResult {
  sessionId: string;
  src: string;
}

// Auto-retry policy when the acquire query lands in an error state. The
// player itself fires acquire.refetch() once via onFatalError on a hard
// playback error — this kicks in only when THAT first refetch also fails,
// so the user doesn't have to keep mashing a Retry button while upstream
// or backend recovers from a transient blip.
//
// Backoff: 1s, 2s, 4s. Total worst-case auto wait ~7s before we surface
// the manual retry banner. Tightened from the previous 2s/4s/8s (~14s
// total) — the backend's stale-serve now absorbs the first 12s of
// upstream trouble silently, so by the time the player has surrendered
// and we're in LivePage's auto-retry, the upstream has already had
// well over a target-duration to begin recovering. Aggressive backoff
// gets the user back to picture faster on the common case (provider
// 458 decay window is ~30-60s; first retry at 1s might catch it on
// the tail of the previous decay, and we get three shots at the
// recovery before surfacing the manual banner).
//
// Non-retryable errors short-circuit straight to the manual error UI —
// auto-retrying them just thrashes and leaves the user staring at a
// "Reconnecting…" spinner that will never resolve. The set:
//   • IPTV_CHANNEL_MISSING — channel offline / not in the catalogue;
//     won't come back without picking a different channel.
//   • IPTV_ALL_HOSTS_DOWN — every configured provider host failed DNS
//     or refused the connection (the grey-market reseller rotated its
//     domains, or the box has no internet). Retrying the same dead
//     hosts is pointless — the operator must update IPTV_HOSTS in the
//     backend .env. Surface the error immediately so they know.
const RETRY_DELAYS_MS = [1_000, 2_000, 4_000];
const MAX_AUTO_RETRIES = RETRY_DELAYS_MS.length;
// Hard ceiling on a single acquire fetch. Sits above the backend's ~8s
// per-request deadline (so a slow-but-working acquire still lands) but
// well under "user gives up" — a stuck acquire becomes a fast retry
// instead of an indefinite "Acquiring stream slot…" spinner.
const ACQUIRE_TIMEOUT_MS = 12_000;
// Escalate transient playback recovery to a full reacquire if the native
// player hasn't come back within this window.
// Escalation to full re-acquire removed — circuit-gated auto-retry handles it.
// Minimum gap between GET /stream/live re-acquires from auto-recovery.
// Without this, hls.js fatal → hard-reset → refetch loops hammer the
// acquire bucket and re-auth against the provider during cooldown.
const ACQUIRE_REFETCH_MIN_INTERVAL_MS = 5_000;
// Hard floor for circuit-open acquire retries — must beat provider decay.
const CIRCUIT_ACQUIRE_MIN_INTERVAL_MS = 5_000;
// Number of FAST circuit-open retries (at the backend's retry_after_s
// cadence) before downshifting to the slow persistent cadence below.
// This is NOT a give-up threshold — circuit-open auto-retry never stops,
// it just slows down so an all-day-down channel stops hammering the
// provider while still self-recovering the moment it returns.
const CIRCUIT_MAX_AUTO_RETRIES = 6;
// Slow persistent circuit-open retry cadence after the fast budget is
// spent. Keeps the "syncing your session" state alive and the native
// player mounted so recovery auto-resumes fullscreen when the provider
// brings the channel back — the core of "bulletproof multi-hour" UX.
const CIRCUIT_SLOW_RETRY_INTERVAL_MS = 60_000;
const NON_RETRYABLE_ACQUIRE_CODES = new Set<string>([
  "IPTV_CHANNEL_MISSING",
  "IPTV_ALL_HOSTS_DOWN",
]);

function isRetryableAcquireError(err: ApiError | null | undefined): boolean {
  if (!err) return false;
  if (err.code && NON_RETRYABLE_ACQUIRE_CODES.has(err.code)) return false;
  const details = err.body?.details as { code?: string } | undefined;
  if (details?.code === "iptv_profile_active_on_other_device") return false;
  return true;
}

async function acquireStream(
  streamId: number,
  signal?: AbortSignal,
): Promise<AcquireResult> {
  // hls.js refreshes the live m3u8 on its own internal HTTP loader every
  // ~targetduration seconds (~6s for typical IPTV). That loader does NOT
  // carry our X-Teleflix-Profile header, so the backend's require_profile
  // dep would fall back to "default" on every refresh — which silently
  // preempted the OTHER tab's session whenever it shared the same profile
  // pinning. Encode the profile in the URL itself so every refresh
  // round-trip carries it. Backend reads from header OR ?profile= query.
  const profileId = useProfileStore.getState().selectedId ?? "default";
  const src =
    apiUrl(`/iptv/stream/live/${streamId}.m3u8`) +
    `?profile=${encodeURIComponent(profileId)}`;
  // Client-side acquire timeout (2026-06-10 freeze fix). The backend
  // now caps every acquire at ~8s, but this is the defense-in-depth
  // floor: without it, any future backend stall would leave the UI
  // pinned on "Acquiring stream slot…" forever (the exact symptom the
  // user hit). We abort our own controller on timeout AND chain the
  // incoming React Query signal (which fires on channel switch /
  // navigate-away) so both causes cancel the fetch. On timeout we
  // surface a retryable transient so LivePage's auto-retry kicks in
  // rather than a dead spinner.
  const ctrl = new AbortController();
  const onOuterAbort = () => ctrl.abort();
  if (signal) {
    if (signal.aborted) ctrl.abort();
    else signal.addEventListener("abort", onOuterAbort, { once: true });
  }
  const timer = setTimeout(() => ctrl.abort(), ACQUIRE_TIMEOUT_MS);
  let r: Response;
  try {
    r = await apiFetch(src, { signal: ctrl.signal });
  } catch (err) {
    // Distinguish OUR timeout (surface as a retryable transient) from a
    // React-Query-driven cancel (propagate so the query stays cancelled).
    if (ctrl.signal.aborted && !(signal?.aborted ?? false)) {
      const msg = "Acquiring the stream timed out — retrying.";
      throw new ApiError(
        503,
        "IPTV_SLOT_BUSY_UPSTREAM",
        {
          code: "IPTV_SLOT_BUSY_UPSTREAM",
          message: msg,
          details: { circuit_open: true, retry_after_s: 3, reason: "acquire_timeout" },
          request_id: "client-acquire-timeout",
        },
        msg,
      );
    }
    throw err;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", onOuterAbort);
  }
  if (!r.ok) {
    const data = (await r.json().catch(() => null)) as
      | { error?: { code?: string; message?: string; details?: Record<string, unknown> } }
      | null;
    throw ApiError.fromResponse(r, data ?? undefined);
  }
  const sessionId = r.headers.get("x-iptv-session") ?? "";
  // Player manifest refreshes (ExoPlayer ~6-10s, hls.js ~targetduration)
  // must NOT re-enter GET /stream/live — that path acquires + re-auths
  // on every poll and was the primary driver of provider 403 storms.
  // One cold acquire via /stream/live above; ongoing refreshes use the
  // session-scoped playlist endpoint (CDN cache fast-path, stale-serve
  // on cooldown, no slot churn).
  const playbackSrc =
    apiUrl(`/iptv/stream/hls/${sessionId}.m3u8`) +
    `?profile=${encodeURIComponent(profileId)}`;
  return { sessionId, src: playbackSrc };
}

export function LivePage(): ReactNode {
  const params = useParams<{ streamId?: string }>();
  const streamId = params.streamId ? Number(params.streamId) : null;
  const navigate = useNavigate();
  const location = useLocation();
  const pushRecent = useIptvRecents((s) => s.push);
  const channelFromState =
    (location.state as { channel?: LiveChannel } | null)?.channel ?? null;

  const acquire = useQuery<AcquireResult, ApiError>({
    queryKey: ["iptv", "acquire", streamId],
    queryFn: ({ signal }) => acquireStream(streamId!, signal),
    enabled: !!streamId && Number.isFinite(streamId),
    retry: false,
    staleTime: 0,
    gcTime: 0,
  });

  // Stable refs to acquire + navigate. The downstream callbacks
  // (onFatalError, onNativeExit, onManualRetry) read these instead of
  // closing over `acquire` / `navigate` directly, so their identity
  // never changes — critical because <NativeIptvPlayer>'s main
  // useEffect lists them in its deps and would otherwise tear down +
  // relaunch the live Activity on every React Query state churn
  // (isFetching toggling, dataUpdatedAt bumps). That was the actual
  // driver of the APK loop: tap channel → fullscreen → exit →
  // relaunch, with no real player error involved. hls.js on web is
  // idempotent so the same bug was invisible there.
  const acquireRef = useRef(acquire);
  acquireRef.current = acquire;
  const navigateRef = useRef(navigate);
  navigateRef.current = navigate;
  const lastAcquireRefetchAtRef = useRef(0);
  const nextAcquireAllowedAtRef = useRef(0);
  const nextEpochAllowedAtRef = useRef(0);

  const scheduleAcquireBackoff = useCallback((retryAfterS: number) => {
    const waitMs = Math.max(
      CIRCUIT_ACQUIRE_MIN_INTERVAL_MS,
      (retryAfterS + 2) * 1_000,
    );
    nextAcquireAllowedAtRef.current = Date.now() + waitMs;
  }, []);

  const debouncedAcquireRefetch = useCallback(() => {
    const now = Date.now();
    if (now < nextAcquireAllowedAtRef.current) return;
    if (acquireRef.current.isFetching) return;
    if (now - lastAcquireRefetchAtRef.current < ACQUIRE_REFETCH_MIN_INTERVAL_MS) {
      return;
    }
    lastAcquireRefetchAtRef.current = now;
    void acquireRef.current.refetch();
  }, []);

  // Auto-retry counter. Reset on channel switch or successful acquire.
  // Bumped each time the backoff timer fires a refetch.
  const [retryAttempt, setRetryAttempt] = useState(0);
  const [circuitRetryAttempt, setCircuitRetryAttempt] = useState(0);
  useEffect(() => {
    setRetryAttempt(0);
    setCircuitRetryAttempt(0);
  }, [streamId]);
  useEffect(() => {
    if (acquire.isSuccess) {
      setRetryAttempt(0);
      setCircuitRetryAttempt(0);
    }
  }, [acquire.isSuccess]);

  // Player-remount epoch. Incremented every time the player surfaces a
  // fatal error, used as the React `key` on <IptvPlayer> below so the
  // component fully unmounts + remounts on each error — guaranteeing
  // its main useEffect re-runs and re-initializes the playback engine
  // (hls.js / native Activity).
  //
  // Why this matters: `slot.acquire` is idempotent for the same
  // (profile, stream, IP). When the player fires onFatalError and
  // LivePage refetches, the backend hands back the SAME session_id +
  // SAME src URL string. Without a key bump, IptvPlayer's props are
  // referentially identical → its useEffect deps don't change → the
  // Activity (or hls.js) is never re-launched. The user is left
  // staring at the black 16:9 placeholder because the previous
  // Activity finished on the original error but no replacement was
  // ever spawned. This was the root cause of the "exited fullscreen,
  // shows black empty player, no reconnecting" bug.
  //
  // Reset on channel switch so the key starts fresh each channel.
  const [playerEpoch, setPlayerEpoch] = useState(0);
  const [playbackRecovering, setPlaybackRecovering] = useState(false);
  const prevAcquireSidRef = useRef<string | null>(null);
  // After syncing-session / circuit-open recovery on Android TV, bump
  // playerEpoch so NativeIptvPlayer relaunches fullscreen ExoPlayer.
  const pendingNativeFullscreenRef = useRef(false);
  useEffect(() => {
    const oldSid = prevAcquireSidRef.current;
    setPlayerEpoch(0);
    setPlaybackRecovering(false);
    prevAcquireSidRef.current = null;
    // Kill native ExoPlayer polls for the previous channel before the
    // new acquire lands — prevents two session_ids racing on one slot.
    if (isNative() && oldSid) {
      void stopNativeIptv(oldSid);
    }
  }, [streamId]);

  // (Removed 2026-06-02): the `recovering` short-lived state that set
  // isAutoRetrying=true on every fatal error so ReconnectingState
  // would render INSTEAD of <IptvPlayer> while the refetch was in
  // flight. Reverted because it caused a release/re-acquire storm
  // (5+ POSTs in 500ms) during placeholder cascades — every fatal →
  // unmount IptvPlayer → cleanup releases the slot → React Query
  // refetches → re-resolves to ReconnectingState → IptvPlayer mounted
  // again briefly → another error → another release. The brief black
  // 16:9 placeholder the state was meant to mask is the lesser evil;
  // letting acquire.isError naturally drive isAutoRetrying (~200-
  // 2000ms later) keeps the slot acquired across the recovery and
  // matches the proven-stable behavior of `TeleFlix copy_bestcopysheeesh`.

  useEffect(() => {
    if (!streamId) return;
    if (!acquire.isError) return;
    const details = acquire.error.body?.details as
      | { circuit_open?: boolean; retry_after_s?: number }
      | undefined;
    if (details?.circuit_open === true) {
      scheduleAcquireBackoff(Number(details.retry_after_s ?? 30));
    }
  }, [acquire.isError, acquire.error, streamId, scheduleAcquireBackoff]);

  // Schedule the next auto-refetch when the query is in an error state
  // AND the error is something that might self-resolve (slot busy,
  // upstream cooldown, generic network) AND we haven't burned the
  // retry budget. isFetching gate prevents stacking timers on top of
  // an in-flight refetch. acquire is read through acquireRef inside
  // the timer body (not a dep) so the effect doesn't re-arm the timer
  // on every query state churn.
  //
  // Circuit-breaker carve-out: when the backend returns
  // `details.circuit_open: true`, it's explicitly telling us "the
  // provider's session counter is decaying for N more seconds, then
  // try again." That's not the same kind of ambiguous failure the
  // 3-attempt budget is designed for — it's a precise, time-bounded
  // signal. We honor it directly: schedule the retry at
  // `retry_after_s + 2s` (buffer for clock drift / provider
  // overshoot) and DON'T count it against MAX_AUTO_RETRIES. Without
  // this carve-out the budget would burn through in ~7s, the
  // SlotBusyBanner would show, and the user would think the app
  // gave up — exactly the bug we just chased.
  useEffect(() => {
    if (!streamId) return;
    if (!acquire.isError) return;
    if (acquire.isFetching) return;
    if (!isRetryableAcquireError(acquire.error)) return;
    const details = acquire.error.body?.details as
      | { circuit_open?: boolean; retry_after_s?: number }
      | undefined;
    const circuitOpen = details?.circuit_open === true;
    const circuitRetryAfterS = Number(details?.retry_after_s ?? 0);
    // Only the NON-circuit (ambiguous transient) path has a hard budget.
    // Circuit-open is an explicit "wait N seconds and try again" signal —
    // we honor it persistently, downshifting to a slow cadence once the
    // fast budget is spent so a long provider outage self-recovers when
    // the channel returns instead of stranding the user on a manual Retry.
    if (!circuitOpen && retryAttempt >= MAX_AUTO_RETRIES) return;
    const circuitExhausted =
      circuitOpen && circuitRetryAttempt >= CIRCUIT_MAX_AUTO_RETRIES;
    const delay = circuitOpen
      ? Math.max(
          circuitExhausted
            ? CIRCUIT_SLOW_RETRY_INTERVAL_MS
            : CIRCUIT_ACQUIRE_MIN_INTERVAL_MS,
          (circuitRetryAfterS + 2) * 1_000,
        )
      : RETRY_DELAYS_MS[retryAttempt] ?? RETRY_DELAYS_MS[RETRY_DELAYS_MS.length - 1];
    const t = setTimeout(() => {
      // Pin the circuit counter at the cap once exhausted so the slow
      // cadence stays stable (and state doesn't grow unbounded over hours).
      if (circuitOpen)
        setCircuitRetryAttempt((n) => Math.min(n + 1, CIRCUIT_MAX_AUTO_RETRIES));
      else setRetryAttempt((n) => n + 1);
      debouncedAcquireRefetch();
    }, delay);
    return () => clearTimeout(t);
  }, [acquire.isError, acquire.error, acquire.isFetching, retryAttempt, circuitRetryAttempt, streamId, debouncedAcquireRefetch]);

  // Manual retry from the banner: reset counter so the auto-retry
  // budget refills (user explicitly asked for another go).
  const onManualRetry = useCallback(() => {
    setRetryAttempt(0);
    setCircuitRetryAttempt(0);
    lastAcquireRefetchAtRef.current = 0;
    nextAcquireAllowedAtRef.current = 0;
    nextEpochAllowedAtRef.current = 0;
    void acquireRef.current.refetch();
  }, []);

  // While we're auto-retrying, render a "Reconnecting…" placeholder
  // instead of the busy banner. The banner only shows once auto-
  // retries are exhausted (or for non-retryable errors).
  //
  // Circuit-breaker carve-out: when the backend has explicitly
  // signalled a timed retry window (provider rate-limit cooldown),
  // we stay in the auto-retrying UI no matter how many times the
  // budget would have ticked over. The timed retry loop above will
  // eventually succeed (when the provider's session counter has
  // decayed) and this branch transitions back to <IptvPlayer>.
  // Without this, the SlotBusyBanner would render between circuit
  // cycles even though the app IS still trying.
  const circuitOpenError =
    acquire.isError &&
    (acquire.error.body?.details as { circuit_open?: boolean } | undefined)
      ?.circuit_open === true;
  // Hold last GOOD data for THIS streamId only while a re-acquire is
  // in flight / errored. Do NOT use keepPreviousData — that leaks the
  // previous channel's session across query-key changes and mounts
  // IptvPlayer twice (old session fullscreen → new session fullscreen).
  const lastGoodByStreamRef = useRef<{
    streamId: number;
    data: AcquireResult;
  } | null>(null);
  if (streamId == null) {
    lastGoodByStreamRef.current = null;
  } else if (acquire.isSuccess && acquire.data) {
    lastGoodByStreamRef.current = { streamId, data: acquire.data };
  } else if (
    lastGoodByStreamRef.current &&
    lastGoodByStreamRef.current.streamId !== streamId
  ) {
    lastGoodByStreamRef.current = null;
  }
  const heldPlayback =
    streamId != null &&
    lastGoodByStreamRef.current?.streamId === streamId
      ? lastGoodByStreamRef.current.data
      : null;
  // Prefer live success data; fall back to same-stream held data during
  // native recovery so we don't unmount the player mid-circuit-open.
  const playback =
    acquire.data ??
    (isNative() && (acquire.isError || acquire.isFetching) ? heldPlayback : null);
  const hasActiveSession = Boolean(playback?.sessionId);
  // Circuit-open stays in the auto-retrying state PERSISTENTLY (the
  // retry effect above downshifts to a slow cadence rather than giving
  // up). This keeps the native player mounted and the "syncing" UI up so
  // playback auto-resumes fullscreen whenever the provider restores the
  // channel — even after a multi-minute/hour outage. Only the ambiguous
  // non-circuit transient path falls through to the manual banner.
  const isAutoRetrying =
    acquire.isError &&
    isRetryableAcquireError(acquire.error) &&
    (circuitOpenError || retryAttempt < MAX_AUTO_RETRIES);
  // Keep IptvPlayer mounted during any in-flight recovery refetch.
  // v62 only covered isAutoRetrying on native — playbackRecovering from
  // onFatalError(reacquire) during a SUCCESSFUL acquire refetch left
  // playerReady=false → unmount → POST /release at ~6s → black screen.
  const keepPlayerMountedDuringRetry =
    (isAutoRetrying || playbackRecovering) &&
    (isNative() || hasActiveSession);
  // Overlay when LivePage escalated to re-acquire, or acquire is in a
  // retryable error state. On native, show during any recovery so the TV
  // user sees "returning to fullscreen" when ExoPlayer has finished.
  const showRecoveringOverlay =
    playbackRecovering ||
    (isNative() && (isAutoRetrying || playbackRecovering)) ||
    (acquire.isError && hasActiveSession && isAutoRetrying);
  const circuitRetryAfterS = circuitOpenError
    ? Number(
        (acquire.error?.body?.details as { retry_after_s?: number } | undefined)
          ?.retry_after_s ?? 0,
      )
    : null;
  // Mount player only when we have a session for THIS channel. Native
  // keeps it mounted across same-stream recovery refetches.
  const playerReady =
    Boolean(playback?.sessionId) &&
    (isNative()
      ? hasActiveSession
      : !acquire.isFetching || keepPlayerMountedDuringRetry);

  useEffect(() => {
    if (!acquire.data || !channelFromState || !streamId) return;
    pushRecent({
      streamId,
      name: channelFromState.name,
      streamIcon: channelFromState.stream_icon ?? null,
      categoryId: channelFromState.category_id ?? null,
    });
  }, [acquire.data, channelFromState, streamId, pushRecent]);

  // Remember offline-placeholder failures so the rail can surface them as red
  // before the user re-clicks. 5-min TTL via channel-status-cache.
  useEffect(() => {
    if (!acquire.error || !streamId) return;
    if (acquire.error.code === "IPTV_CHANNEL_MISSING") {
      const reason = acquire.error.body?.details?.reason;
      if (reason === "offline_placeholder") markOffline(streamId);
    }
  }, [acquire.error, streamId]);

  const onSelect = useCallback(
    (channel: LiveChannel) => {
      navigate(`/live/watch/${channel.stream_id}`, { state: { channel } });
    },
    [navigate],
  );

  const onFatalError = useCallback(
    (
      kind: "manifest" | "media" | "network",
      options?: { reacquire?: boolean; remount?: boolean },
    ) => {
      const shouldReacquire =
        options?.reacquire === true &&
        (kind === "manifest" || kind === "network") &&
        Date.now() >= nextAcquireAllowedAtRef.current;
      if (!shouldReacquire) {
        // Native ExoPlayer handles transient errors in-Activity. Do NOT
        // set playbackRecovering or bump playerEpoch — that was the
        // "stuck on Reconnecting" + fullscreen flicker death spiral.
        return;
      }
      const now = Date.now();
      if (options?.remount !== false && now >= nextEpochAllowedAtRef.current) {
        nextEpochAllowedAtRef.current = now + 12_000;
        setPlayerEpoch((n) => n + 1);
      }
      setPlaybackRecovering(true);
      debouncedAcquireRefetch();
    },
    [debouncedAcquireRefetch],
  );

  // Only relaunch fullscreen after circuit-open / acquire-error recovery.
  // playbackRecovering alone is handled in-Activity (tier-1 refresh).
  useEffect(() => {
    if (isAutoRetrying) {
      pendingNativeFullscreenRef.current = true;
    }
  }, [isAutoRetrying]);

  useEffect(() => {
    if (acquire.isSuccess && !acquire.isFetching) {
      setPlaybackRecovering(false);
    }
  }, [acquire.isSuccess, acquire.isFetching]);

  // After circuit-open recovery succeeds: one epoch bump so native
  // relaunches fullscreen IF the Activity died. Do NOT also bump on
  // every session_id change — that was the double-fullscreen launch
  // (mount start + epoch start).
  useEffect(() => {
    if (!isNative()) return;
    if (!acquire.isSuccess || acquire.isFetching || !acquire.data?.sessionId) {
      return;
    }
    if (!pendingNativeFullscreenRef.current) return;
    pendingNativeFullscreenRef.current = false;
    setPlaybackRecovering(false);
    setPlayerEpoch((n) => n + 1);
  }, [acquire.isSuccess, acquire.isFetching, acquire.data?.sessionId]);

  // Track session id for channel-switch cleanup only — do NOT bump
  // playerEpoch here. NativeIptvPlayer's sessionId effect handles
  // stop+start for true channel switches; epoch bumps on first acquire
  // caused a second fullscreen before picture.
  useEffect(() => {
    const sid = acquire.data?.sessionId ?? null;
    if (!sid) return;
    if (prevAcquireSidRef.current && prevAcquireSidRef.current !== sid) {
      setPlaybackRecovering(false);
    }
    prevAcquireSidRef.current = sid;
  }, [acquire.data?.sessionId]);

  useEffect(() => {
    if (!playbackRecovering || !acquire.isFetching) return;
    const clearOverlay = setTimeout(() => setPlaybackRecovering(false), 60_000);
    return () => clearTimeout(clearOverlay);
  }, [playbackRecovering, acquire.isFetching]);

  const onNativeExit = useCallback(() => {
    navigateRef.current("/live");
  }, []);

  return (
    // Split-pane (rail-left + player-right) from `md` (768px) up — the
    // user prefers this layout on iPhone landscape (~932px) over a
    // stacked column. Below `md` (iPhone portrait), the page stacks
    // vertically and the rail caps its own scrollable height so the
    // player below stays reachable with a short scroll.
    //
    // `min-w-0` on both the flex container AND the flex-1 child is
    // load-bearing: in flex-row, `flex-1` defaults to `min-width: auto`
    // (= content's intrinsic width), so a long channel title or a wide
    // UpNextRow card can push <main> past its allocated cell, which
    // then expands the parent flex past the viewport. On iPhone Safari
    // that surfaces as a horizontal scroll affordance, which in turn
    // breaks the sticky <header> position after pinch-zoom (header's
    // `left` doesn't track the user's horizontal scroll position →
    // pinned off-axis → looks broken until the next React render).
    // `min-w-0` lets <main> shrink to its allocated width and any
    // overflow lives inside its own scroll context (e.g. .row-scroller).
    <div className="flex min-w-0 flex-col md:flex-row">
      <ChannelRail selectedStreamId={streamId} onSelect={onSelect} />
      <main className="min-w-0 flex-1">
        {!streamId ? (
          // Empty state shows alongside the rail on the split-pane
          // layouts; on mobile portrait (stacked) the rail itself
          // serves as the prompt so we hide the redundant card.
          <EmptyMainDesktopOnly />
        ) : isNative() && isAutoRetrying && !hasActiveSession ? (
          // First-load or post-reap: no session yet but we're auto-retrying
          // (provider syncing). Full-screen TV message — not the web banner.
          <ReconnectingState
            variant="tv"
            channelName={
              channelFromState ? stripCategoryPrefix(channelFromState.name) : null
            }
            retryAfterS={circuitRetryAfterS}
          />
        ) : isAutoRetrying && !keepPlayerMountedDuringRetry ? (
          // Browser-only: soft reconnect while backoff winds up.
          <ReconnectingState
            channelName={
              channelFromState ? stripCategoryPrefix(channelFromState.name) : null
            }
            retryAfterS={circuitRetryAfterS}
          />
        ) : acquire.isError &&
          !hasActiveSession &&
          !isAutoRetrying &&
          (acquire.error.code === "IPTV_SLOT_BUSY" ||
            acquire.error.code === "IPTV_SLOT_BUSY_UPSTREAM") ? (
          <div className="py-6 safe-px-6">
            <SlotBusyBanner error={acquire.error} onRetry={onManualRetry} />
          </div>
        ) : acquire.isError && !hasActiveSession ? (
          <div className="py-6 safe-px-6">
            <ErrorState error={acquire.error} onRetry={onManualRetry} />
          </div>
        ) : !playerReady ? (
          <div className="grid h-[calc(100vh-3.5rem)] h-[calc(100dvh-3.5rem)] place-items-center">
            <div className="text-center">
              <LoadingSpinner />
              <div className="mt-3 text-xs text-text-4">Acquiring stream slot…</div>
            </div>
          </div>
        ) : playback ? (
          // Center + cap the player so it doesn't dominate a 1280×720 TV
          // screen (rail + 1000px main = 562px-tall video at full main width,
          // pushing the now-playing strip mostly off-screen). 4xl (896px)
          // gives a 504px-tall player that leaves comfortable room for chrome
          // on TV viewports while still being plenty large on phones.
          <div className="relative mx-auto w-full max-w-4xl space-y-4 pt-3 pb-12 safe-px-3 md:safe-px-4 md:pt-4">
            {showRecoveringOverlay &&
              (isNative() ? (
                <div className="fixed inset-0 z-[100] grid place-items-center bg-black/92">
                  <ReconnectingState
                    variant="tv"
                    channelName={
                      channelFromState
                        ? stripCategoryPrefix(channelFromState.name)
                        : null
                    }
                    retryAfterS={circuitRetryAfterS}
                  />
                </div>
              ) : (
                <div className="absolute inset-x-0 top-3 z-10 grid h-[min(56.25vw,504px)] max-h-[calc(100dvh-8rem)] place-items-center rounded-lg bg-black/80 md:top-4">
                  <ReconnectingState
                    variant="overlay"
                    channelName={
                      channelFromState
                        ? stripCategoryPrefix(channelFromState.name)
                        : null
                    }
                    retryAfterS={circuitRetryAfterS}
                  />
                </div>
              ))}
            {acquire.isError &&
              hasActiveSession &&
              (acquire.error.code === "IPTV_SLOT_BUSY" ||
                acquire.error.code === "IPTV_SLOT_BUSY_UPSTREAM") && (
                <div className="absolute inset-x-3 top-3 z-20 md:inset-x-4 md:top-4">
                  <SlotBusyBanner error={acquire.error} onRetry={onManualRetry} />
                </div>
              )}
            <IptvPlayer
              // Pass playerEpoch as a regular prop — the IptvPlayer
              // dispatcher in features/player/iptv-player.tsx applies
              // it as the React key ONLY for the browser path (full
              // hls.js remount). On native, the dispatcher keeps the
              // Activity mounted and the NativeIptvPlayer's epoch
              // effect dispatches ACTION_REFRESH in place — keeping
              // the Surface alive avoids the Pi 4 Mesa GBM allocator
              // SIGABRT on rapid Surface destroy+recreate.
              playerEpoch={playerEpoch}
              src={playback.src}
              sessionId={playback.sessionId}
              // Strip the "MXC|" / "LAT|" / etc. category prefix from
              // the on-player title — those tags are useful in the rail
              // for filtering but on the player they look like garbage.
              title={
                channelFromState
                  ? stripCategoryPrefix(channelFromState.name)
                  : `Channel ${streamId}`
              }
              onFatalError={onFatalError}
              // Native-only: dropping :streamId from the URL causes
              // <LivePage> to re-render with streamId=null, unmounting
              // <IptvPlayer> and finishing the cleanup chain. Stable
              // identity (see acquireRef/navigateRef comment above) so
              // the player's useEffect doesn't re-run on every render.
              onNativeExit={onNativeExit}
              recoveryActive={showRecoveringOverlay}
            />
            <NowPlayingStrip streamId={streamId} channel={channelFromState} />
            <UpNextRow streamId={streamId} />
          </div>
        ) : null}
      </main>
    </div>
  );
}

function EmptyMainDesktopOnly(): ReactNode {
  return (
    <div className="hidden h-[calc(100vh-3.5rem)] h-[calc(100dvh-3.5rem)] place-items-center px-6 md:grid">
      <div className="text-center text-text-3">
        <div className="text-lg font-semibold text-text-1">Pick a channel</div>
        <div className="mt-2 text-sm">Use the rail on the left to start watching.</div>
      </div>
    </div>
  );
}

function ReconnectingState({
  channelName,
  retryAfterS,
  variant = "default",
}: {
  channelName: string | null;
  retryAfterS: number | null;
  variant?: "default" | "tv" | "overlay";
}): ReactNode {
  // Per-second countdown so the user sees the retry window is bounded
  // and progressing. retryAfterS is set when the backend has signalled
  // `circuit_open: true` — that's a precise, known-good wait duration
  // (the provider's session-counter decay window). Without showing it,
  // "Reconnecting…" feels indistinguishable from "stuck forever" and
  // users start mashing the back button. When null we fall back to the
  // plain spinner — that path is for unbounded retry budgets where we
  // genuinely don't know how long it'll take.
  const [secondsLeft, setSecondsLeft] = useState<number | null>(
    retryAfterS != null ? Math.ceil(retryAfterS) : null,
  );
  useEffect(() => {
    if (retryAfterS == null) {
      setSecondsLeft(null);
      return;
    }
    setSecondsLeft(Math.ceil(retryAfterS));
    const t = setInterval(() => {
      setSecondsLeft((s) => (s != null && s > 1 ? s - 1 : 0));
    }, 1_000);
    return () => clearInterval(t);
  }, [retryAfterS]);

  const statusLine =
    variant === "tv"
      ? secondsLeft != null && secondsLeft > 0
        ? `Syncing your session — resuming fullscreen in ${secondsLeft}s`
        : "Syncing your session — resuming fullscreen…"
      : secondsLeft != null && secondsLeft > 0
        ? `Provider is rate-limiting — retrying in ${secondsLeft}s`
        : "Reconnecting…";

  const shellClass =
    variant === "overlay"
      ? "grid place-items-center safe-px-6"
      : "grid h-[calc(100vh-3.5rem)] h-[calc(100dvh-3.5rem)] place-items-center safe-px-6";

  return (
    <div className={shellClass}>
      <div className="text-center">
        <LoadingSpinner />
        <div
          className={
            variant === "tv" ? "mt-4 text-base text-text-1" : "mt-4 text-sm text-text-2"
          }
        >
          {statusLine}
        </div>
        {channelName && (
          <div className="mt-1 truncate text-xs text-text-4">{channelName}</div>
        )}
      </div>
    </div>
  );
}
