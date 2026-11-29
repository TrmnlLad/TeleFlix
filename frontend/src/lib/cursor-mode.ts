// Virtual-cursor mode for D-pad-only Android TV remotes.
//
// Why: VidFast.pro is a cross-origin iframe; SOP makes its internal controls
// (settings, server picker, fullscreen) unreachable from any DOM-level
// keyboard navigation. On a TV remote without a Tab key, that means whole
// sections of the player are functionally broken. The fix is a movable dot
// the user can drive with the D-pad and click anything on screen — see
// plugins/remote-cursor.ts for the native touch-injection that makes
// iframe-internal clicks actually work.
//
// Implementation notes:
//
// 1) Position is mutated directly on the DOM element via style.transform
//    inside a requestAnimationFrame loop. We DO NOT round-trip through React
//    state per frame — at 60fps on a Pi 4 that means 60 reconciliations a
//    second, which is why the v1 of this module felt sluggish. The cursor
//    component registers its element via registerCursorElement() and the
//    rAF loop pokes it directly.
//
// 2) Movement is delta-time normalized so apparent speed stays consistent
//    even if the device drops below 60fps. Speed ramps cubic-ease-in-out
//    over RAMP_MS for fine-control on short presses + fast traversal on
//    long holds.
//
// 3) Focus guard: while cursor mode is active, anything that grabs focus
//    gets blurred immediately. Without this, clicking into the VidFast
//    iframe causes Chrome to focus the iframe ELEMENT, after which arrow
//    keydowns fire INSIDE the cross-origin document and never reach our
//    window listener — the cursor visually persists but stops responding.
//    See onFocusIn below.

import { App } from "@capacitor/app";
import { Capacitor } from "@capacitor/core";

import { nativeTapAt } from "@/plugins/remote-cursor";

const ARROW_KEYS = new Set(["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]);

// Tunables — sized for 1080p TVs at typical viewing distance with a
// directional remote (no key-repeat fast enough for sub-frame nudges).
const BASE_SPEED = 3;        // px per 60fps-frame at first press
const MAX_SPEED = 14;        // px per 60fps-frame at full ramp
const RAMP_MS = 1200;        // ramp duration before reaching MAX_SPEED
const HALO_PX = 44;
const TAP_FLASH_MS = 220;
const FRAME_MS = 1000 / 60;
const IDLE_HIDE_MS = 7_000;  // fade cursor after this many ms with no D-pad activity

interface CursorState {
  enabled: boolean;
  x: number;
  y: number;
}

const state: CursorState = {
  enabled: false,
  x: 0,
  y: 0,
};

let cursorEl: HTMLElement | null = null;
let dotEl: HTMLElement | null = null;
let haloEl: HTMLElement | null = null;

export function registerCursorElement(
  el: HTMLElement | null,
  dot: HTMLElement | null,
  halo: HTMLElement | null,
): void {
  cursorEl = el;
  dotEl = dot;
  haloEl = halo;
  applyTransform();
}

export function isCursorActive(): boolean {
  return state.enabled;
}

function applyTransform(): void {
  if (!cursorEl) return;
  // Center the halo on (x, y). We use translate3d for GPU compositing —
  // animating .transform avoids layout/paint and is the only thing that
  // hits 60fps on the Pi 4 reliably.
  cursorEl.style.transform = `translate3d(${state.x - HALO_PX / 2}px, ${state.y - HALO_PX / 2}px, 0)`;
}

const heldKeys = new Map<string, number>();
let rafId = 0;
let lastStepMs = 0;

function step(now: number): void {
  if (!state.enabled || heldKeys.size === 0) {
    rafId = 0;
    lastStepMs = 0;
    return;
  }
  // dt = how many 60fps-frames worth of time elapsed since last step.
  // First call has lastStepMs=0 → dt=1 to avoid a giant first-step jump.
  const dt = lastStepMs ? Math.min(4, (now - lastStepMs) / FRAME_MS) : 1;
  lastStepMs = now;

  let dx = 0;
  let dy = 0;
  for (const [key, since] of heldKeys) {
    const t = Math.min(1, (now - since) / RAMP_MS);
    // Cubic ease-in-out: slow start (precision), fast finish (traversal).
    const eased = t * t * (3 - 2 * t);
    const speed = BASE_SPEED + (MAX_SPEED - BASE_SPEED) * eased;
    if (key === "ArrowLeft") dx -= speed;
    else if (key === "ArrowRight") dx += speed;
    else if (key === "ArrowUp") dy -= speed;
    else if (key === "ArrowDown") dy += speed;
  }

  // Edge-scroll: if the cursor would cross the top or bottom edge of the
  // viewport, transfer the excess movement to the page itself. The cursor
  // appears to "push" the page when held against an edge, letting the user
  // reach content below/above the fold (e.g. the ad-free toggle that
  // renders under the player). Horizontal pages never need this on our
  // layouts, so x just clamps.
  const minY = 4;
  const maxY = window.innerHeight - 4;
  const scrollEl = document.scrollingElement ?? document.documentElement;
  let nextY = state.y + dy * dt;
  if (nextY < minY && dy < 0) {
    const excess = minY - nextY; // positive
    if (scrollEl.scrollTop > 0) scrollEl.scrollTop = Math.max(0, scrollEl.scrollTop - excess);
    nextY = minY;
  } else if (nextY > maxY && dy > 0) {
    const excess = nextY - maxY;
    const maxScroll = scrollEl.scrollHeight - window.innerHeight;
    if (scrollEl.scrollTop < maxScroll) {
      scrollEl.scrollTop = Math.min(maxScroll, scrollEl.scrollTop + excess);
    }
    nextY = maxY;
  }
  state.x = clamp(state.x + dx * dt, 4, window.innerWidth - 4);
  state.y = nextY;
  applyTransform();
  rafId = requestAnimationFrame(step);
}

function ensureLoop(): void {
  if (!rafId && state.enabled && heldKeys.size > 0) {
    rafId = requestAnimationFrame(step);
  }
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

// Tap visual: dot shrinks, halo expands+brightens for TAP_FLASH_MS, then
// snaps back. Driven imperatively to avoid React renders for what should
// be a tight 220ms animation. CSS transitions on transform/opacity carry
// the easing.
let flashTimer = 0;
function flashTap(): void {
  if (!dotEl || !haloEl) return;
  dotEl.style.transform = "scale(0.7)";
  haloEl.style.transform = "scale(1.5)";
  haloEl.style.opacity = "1";
  if (flashTimer) window.clearTimeout(flashTimer);
  flashTimer = window.setTimeout(() => {
    if (dotEl) dotEl.style.transform = "scale(1)";
    if (haloEl) {
      haloEl.style.transform = "scale(1)";
      haloEl.style.opacity = "0.85";
    }
    flashTimer = 0;
  }, TAP_FLASH_MS);
}

async function tapAtCursor(): Promise<void> {
  const { x, y } = state;
  flashTap();

  // JS-level click for parent-page targets. We dispatch ONLY the click
  // event — mousedown causes Chrome to shift focus to the target, which
  // is what was breaking the cursor when the target was the VidFast
  // iframe (focus moves into iframe, arrow keys go into iframe, cursor
  // stops responding). The native MotionEvent path below covers anything
  // that requires a real pointer (iframe internals).
  const target = document.elementFromPoint(x, y) as HTMLElement | null;
  const targetIsIframe = target?.tagName === "IFRAME";
  if (target) {
    target.dispatchEvent(
      new MouseEvent("click", {
        bubbles: true,
        cancelable: true,
        composed: true,
        view: window,
        clientX: x,
        clientY: y,
        button: 0,
      }),
    );
  }
  // Native MotionEvent dispatch is ONLY useful for cross-origin iframe
  // contents (synthetic JS clicks on the iframe element don't propagate
  // across the SOP boundary, but a real touch on the WebView surface
  // does). Firing it for parent-page targets like our cog/server-picker
  // buttons re-triggers the same handler ~50ms later, which closes any
  // dropdown the JS click just opened. Discriminate by tag and only
  // pierce SOP when the target actually demands it.
  if (targetIsIframe) {
    await nativeTapAt(x, y);
  }
}

// Idle auto-hide. After IDLE_HIDE_MS with no D-pad activity, the cursor
// fades to opacity 0. The first arrow OR Enter/Space press while hidden
// only WAKES the cursor — it doesn't move or tap. That avoids two failure
// modes the user shouldn't have to think about:
//   • An accidental jump to wherever the held key would carry it (which
//     might be "off the part of the page they're looking at").
//   • A blind tap on whatever happens to be under the last cursor
//     position (which could be a play/pause toggle, a navigation link,
//     or something destructive).
let idleTimerId = 0;
let cursorVisible = true;

function setCursorVisible(v: boolean): void {
  if (cursorVisible === v) return;
  cursorVisible = v;
  if (cursorEl) cursorEl.style.opacity = v ? "1" : "0";
}

// Exported for VirtualCursor to call from the back-button handler. After
// Back exits fullscreen, the cursor is restored to body via onFullscreenChange,
// but if it was idle-hidden the user wouldn't see it without first pressing
// an arrow key. This makes Back a "show me where I am" gesture too.
export function wakeCursor(): void {
  if (!state.enabled) return;
  markActivity();
}

function markActivity(): void {
  setCursorVisible(true);
  if (idleTimerId) window.clearTimeout(idleTimerId);
  idleTimerId = window.setTimeout(() => {
    if (state.enabled) setCursorVisible(false);
    idleTimerId = 0;
  }, IDLE_HIDE_MS);
}

function onKeyDown(e: KeyboardEvent): void {
  if (!state.enabled) return;
  if (ARROW_KEYS.has(e.key)) {
    e.preventDefault();
    e.stopImmediatePropagation();
    if (!cursorVisible) {
      // Wake-only press — show cursor, reset idle timer, but DON'T register
      // the key as held (would carry the cursor while user re-orients).
      markActivity();
      return;
    }
    if (!heldKeys.has(e.key)) heldKeys.set(e.key, performance.now());
    markActivity();
    ensureLoop();
    return;
  }
  if (e.key === "Enter" || e.key === " " || e.key === "Spacebar") {
    e.preventDefault();
    e.stopImmediatePropagation();
    if (!cursorVisible) {
      // Don't tap on a position the user can't see — wake first.
      markActivity();
      return;
    }
    markActivity();
    void tapAtCursor();
    return;
  }
}

function onKeyUp(e: KeyboardEvent): void {
  if (!state.enabled) return;
  if (ARROW_KEYS.has(e.key)) {
    heldKeys.delete(e.key);
  }
}

// Focus guard. While cursor mode is active, no element is allowed to hold
// focus — body keeps it. Without this, a click landing on the iframe (or
// a stray Tab keypress, etc.) hands focus to a child element and arrow
// keydowns start firing on that element instead of bubbling to our window
// listener. queueMicrotask defers the blur so we don't break Chromium's
// focus state machine mid-event.
function onFocusIn(e: FocusEvent): void {
  if (!state.enabled) return;
  const target = e.target as HTMLElement | null;
  if (!target || target === document.body || target === document.documentElement) return;
  // Never blur the iframe element — VidFast lives inside it and stealing
  // focus on every click/tap was swallowing button presses (fullscreen,
  // server picker, play) on WebView and desktop web alike.
  if (target.tagName === "IFRAME") return;
  queueMicrotask(() => {
    if (state.enabled) target.blur?.();
  });
}

// Belt-and-suspenders heartbeat. Some embedded ad SDKs aggressively
// re-focus their iframe (especially after navigation back/forward via
// history). The focusin listener catches the first focus event, but if
// the SDK re-focuses on a timer or after our microtask blur, we need to
// keep reclaiming. 100ms cadence — low overhead, fast enough that the
// user doesn't perceive the steal-and-reclaim cycle. Stops as soon as
// cursor mode disables.
let focusHeartbeatId = 0;
function startFocusHeartbeat(): void {
  if (focusHeartbeatId) return;
  focusHeartbeatId = window.setInterval(() => {
    if (!state.enabled) {
      stopFocusHeartbeat();
      return;
    }
    const ae = document.activeElement as HTMLElement | null;
    if (
      ae &&
      ae !== document.body &&
      ae !== document.documentElement &&
      ae.tagName !== "IFRAME"
    ) {
      ae.blur?.();
    }
  }, 100);
}
function stopFocusHeartbeat(): void {
  if (focusHeartbeatId) {
    window.clearInterval(focusHeartbeatId);
    focusHeartbeatId = 0;
  }
}

// Resume wake. When the app comes back from background — typically because
// an ad redirected to an external browser (Firefox Focus per the logcat we
// saw) and the user pressed Back to return — the cursor would otherwise
// stay in whatever state it was in: usually idle-hidden, sometimes with
// its parent still pointing at a now-detached fullscreen wrapper, sometimes
// with iframe holding focus. Without this hook the user lands back on the
// watch page and finds a blank cursor that doesn't respond to D-pad until
// the focus heartbeat eventually catches up.
//
// Capacitor's App.appStateChange is the authoritative resume signal on
// Android — document.visibilitychange in WebView is unreliable per the
// upstream Electron/Chromium issue and the Capacitor docs. We listen to
// both: App for native, visibilitychange as the browser-dev fallback.
function onAppResume(): void {
  if (!state.enabled) return;
  // The portal target is owned by VirtualCursor's fullscreenchange
  // listener — no manual re-parenting here. We just reclaim focus from
  // anything the iframe might have stolen during background and wake
  // the cursor from idle.
  const ae = document.activeElement as HTMLElement | null;
  if (
    ae &&
    ae !== document.body &&
    ae !== document.documentElement &&
    ae.tagName !== "IFRAME"
  ) {
    ae.blur?.();
  }
  markActivity();
}

// Fullscreen handler. The Fullscreen API hides everything except the
// fullscreen element + its descendants. If VidFast's iframe enters
// fullscreen on itself, our body-level cursor disappears and the user
// can't click ANYTHING — they're trapped in the player with no way to
// drive it. Two-step fix:
//
//   1) When we detect iframe-fullscreen, exit and immediately request
//      fullscreen on the iframe's parent wrapper instead. The wrapper
//      contains the iframe AND can hold our cursor as a child sibling.
//      The cross-origin iframe still renders fullscreen visually because
//      its CSS still says position:absolute h-full w-full of the wrapper.
//
//   2) On every fullscreenchange where some element IS fullscreen, move
//      the cursor element to be a child of that fullscreen ancestor (so
//      it renders inside the top-layer rather than being hidden). On
//      exit, restore the cursor to document.body.
//
// `fullscreenSwapInProgress` blocks our own swap from triggering recursive
// handling — the exit + re-request fires fullscreenchange twice in quick
// succession.
let fullscreenSwapInProgress = false;

function onFullscreenChange(): void {
  if (!state.enabled) return;
  if (!Capacitor.isNativePlatform()) return;
  const fs = document.fullscreenElement as HTMLElement | null;

  // While the iframe→wrapper swap is in flight, the intermediate
  // fullscreenchange events (one for the exit, one for the wrapper enter)
  // are noise we don't want to react to.
  if (fullscreenSwapInProgress) return;

  // VidFast iframe wants fullscreen on itself — but cross-origin SOP
  // means we can't render anything inside it, including our cursor. Swap
  // to fullscreening the iframe's parent wrapper (same-origin) so the
  // cursor's React Portal can target it and render the cursor inside.
  // VirtualCursor is subscribed to fullscreenchange and will re-portal
  // automatically once we finish the swap.
  if (fs && fs.tagName === "IFRAME") {
    const wrapper = fs.parentElement;
    if (!wrapper) return;
    fullscreenSwapInProgress = true;
    document
      .exitFullscreen()
      .then(() => wrapper.requestFullscreen())
      .then(() => markActivity())
      .catch(() => undefined)
      .finally(() => {
        fullscreenSwapInProgress = false;
      });
    return;
  }

  // Any fullscreen state change is a UX touchpoint — wake the cursor.
  markActivity();
}

let installed = false;

export function enableCursorMode(): void {
  if (state.enabled) return;
  if (!installed) {
    window.addEventListener("keydown", onKeyDown, { capture: true });
    window.addEventListener("keyup", onKeyUp, { capture: true });
    document.addEventListener("focusin", onFocusIn, true);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") onAppResume();
    });
    if (Capacitor.isNativePlatform()) {
      document.addEventListener("fullscreenchange", onFullscreenChange);
      void App.addListener("appStateChange", (s) => {
        if (s.isActive) onAppResume();
      });
    }
    installed = true;
  }
  // Initial position: ~25% from left, ~35% from top — over the VidFast
  // cloud / server icon on the typical 16:9 watch layout, so the user is
  // already close to the most likely first action.
  state.x = window.innerWidth * 0.25;
  state.y = window.innerHeight * 0.35;
  state.enabled = true;
  cursorVisible = true;
  if (cursorEl) cursorEl.style.opacity = "1";
  applyTransform();
  // Boot any current activeElement out so the first arrow keydown lands
  // on our window listener, not on a leftover focused button.
  const ae = document.activeElement as HTMLElement | null;
  if (
    ae &&
    ae !== document.body &&
    ae !== document.documentElement &&
    ae.tagName !== "IFRAME"
  ) {
    ae.blur?.();
  }
  startFocusHeartbeat();
  markActivity();
}

export function disableCursorMode(): void {
  if (!state.enabled) return;
  state.enabled = false;
  heldKeys.clear();
  if (rafId) {
    cancelAnimationFrame(rafId);
    rafId = 0;
    lastStepMs = 0;
  }
  if (idleTimerId) {
    window.clearTimeout(idleTimerId);
    idleTimerId = 0;
  }
  cursorVisible = true;
  stopFocusHeartbeat();
  // No manual re-parenting needed — React Portal owns the cursor's DOM
  // position; on VirtualCursor's unmount React removes the element from
  // wherever the portal currently targets it. This module just clears
  // its refs.
}
