// Custom 2D spatial navigation for D-pad / arrow-key focus movement.
//
// Defers to cursor mode when active: on the watch pages we switch to a
// virtual-mouse model (lib/cursor-mode.ts) because cross-origin iframes
// don't expose their inner focusables and a TV remote has no Tab key.
// When cursor mode is on, this handler bails so arrow keys move the dot.
//
// Why this exists: Chromium ships an experimental spatial-navigation
// implementation but it's DISABLED by default in Android System WebView
// (where Capacitor renders our app). Without it, arrow keys on focused
// elements either move text cursors, scroll containers, or do nothing —
// they DON'T move focus between siblings. Symptom on the Pi: D-pad-down
// from the search button can't reach channel rows below it. Confirmed
// upstream issue at ionic-team/capacitor#7580.
//
// Industry-standard fixes for TV web apps are libraries like
// @noriginmedia/norigin-spatial-navigation. Rolling our own here because:
//   1) zero new deps, ~150 lines of code
//   2) doesn't require wrapping every focusable with a hook
//   3) we control the exact scoring algorithm (axis-aligned bias)
//
// Algorithm: on arrow keydown, find every visible focusable in the
// document, score each by (distance in arrow direction) + 2 * (perpendicular
// misalignment), focus the lowest scorer. Bias toward axis-aligned
// neighbors matches Netflix-style grid expectations.
//
// Edge cases handled:
//   - Cold start (focus on body): jump to first focusable on page
//   - Editable text inputs: pass arrows through for cursor movement
//   - <select> elements: pass arrows through for option navigation
//   - readOnly inputs / search "buttons": treat as regular focusables

import { isCursorActive } from "@/lib/cursor-mode";

const ARROW_KEYS = new Set(["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]);

const FOCUSABLE_SELECTOR = [
  "button:not([disabled])",
  "a[href]",
  '[tabindex]:not([tabindex="-1"])',
  "input:not([disabled])",
  "select:not([disabled])",
  "textarea:not([disabled])",
].join(",");

type Dir = "up" | "down" | "left" | "right";

function arrowKeyToDir(key: string): Dir | null {
  switch (key) {
    case "ArrowUp":
      return "up";
    case "ArrowDown":
      return "down";
    case "ArrowLeft":
      return "left";
    case "ArrowRight":
      return "right";
    default:
      return null;
  }
}

function isVisible(el: HTMLElement): boolean {
  if (el.hidden) return false;
  if ("disabled" in el && (el as HTMLInputElement).disabled) return false;
  let rect: DOMRect;
  try {
    rect = el.getBoundingClientRect();
  } catch {
    return false;
  }
  if (rect.width === 0 || rect.height === 0) return false;
  // Off-screen above/below entire document is fine (we'll scrollIntoView),
  // but elements with display:none / visibility:hidden / 0 opacity should
  // not receive focus.
  let style: CSSStyleDeclaration;
  try {
    style = window.getComputedStyle(el);
  } catch {
    return false;
  }
  if (style.visibility === "hidden" || style.display === "none") return false;
  if (parseFloat(style.opacity || "1") === 0) return false;
  // Disqualify focusables nested inside an aria-hidden="true" ancestor.
  // The hero carousel on /home renders all 5 slides as overlapping
  // absolute-positioned siblings, marking inactive ones aria-hidden=true
  // (and opacity-0 on the wrapper). The CTAs inside those inactive slides
  // pass every per-element check above (their own opacity is 1, their bbox
  // has size). Without this filter they pollute the candidate set —
  // spatial-nav picks one of them as the geometric "down" winner from a
  // navbar link, focus burns on an invisible button, the user sees
  // nothing happen, and the search field two screens further down is
  // never reachable.
  try {
    if (el.closest('[aria-hidden="true"]')) return false;
  } catch {
    return false;
  }
  return true;
}

function findInDirection(
  current: HTMLElement,
  candidates: HTMLElement[],
  dir: Dir,
): HTMLElement | null {
  const cur = current.getBoundingClientRect();
  const cx = cur.left + cur.width / 2;
  const cy = cur.top + cur.height / 2;

  let best: HTMLElement | null = null;
  let bestScore = Infinity;

  for (const el of candidates) {
    if (el === current) continue;
    const rect = el.getBoundingClientRect();
    const ex = rect.left + rect.width / 2;
    const ey = rect.top + rect.height / 2;
    const dx = ex - cx;
    const dy = ey - cy;

    let inDir: boolean;
    let primary: number;
    let perp: number;
    switch (dir) {
      case "up":
        inDir = dy < -2;
        primary = -dy;
        perp = Math.abs(dx);
        break;
      case "down":
        inDir = dy > 2;
        primary = dy;
        perp = Math.abs(dx);
        break;
      case "left":
        inDir = dx < -2;
        primary = -dx;
        perp = Math.abs(dy);
        break;
      case "right":
        inDir = dx > 2;
        primary = dx;
        perp = Math.abs(dy);
        break;
    }
    if (!inDir) continue;

    // Score: primary distance + heavy penalty for misalignment in the
    // perpendicular axis. Multiplier of 2 keeps us from jumping diagonally
    // when there's a rougly-aligned neighbor in the right direction.
    const score = primary + perp * 2;
    if (score < bestScore) {
      bestScore = score;
      best = el;
    }
  }
  return best;
}

/**
 * Should the spatial-nav handler intercept this arrow key for the given
 * focused element? Returns false when the element handles arrow keys
 * natively in a way the user expects (text-cursor movement, select-option
 * change). Returns true otherwise.
 */
function shouldIntercept(active: HTMLElement): boolean {
  const tag = active.tagName;

  if (tag === "INPUT") {
    const input = active as HTMLInputElement;
    if (input.readOnly) return true;
    const editableTextTypes = new Set([
      "text",
      "search",
      "email",
      "url",
      "tel",
      "password",
      "number",
    ]);
    if (editableTextTypes.has(input.type)) return false;
    return true;
  }

  if (tag === "TEXTAREA") {
    return (active as HTMLTextAreaElement).readOnly;
  }

  if (tag === "SELECT") {
    // Native <select> uses up/down to change options. Don't override.
    return false;
  }

  return true;
}

// Active modal lookup. Returns the topmost (last-in-document-order, since
// later-rendered modals stack on top) visible element with
// `aria-modal="true"`. While such a modal exists, spatial-nav restricts
// candidate focusables to ones INSIDE the modal — without this, D-pad can
// escape past the dialog edge to focusables behind a backdrop (e.g. the
// virtual keyboard's leftmost key → channel row behind the dim layer →
// accidental channel selection on the next OK press). This is the standard
// ARIA modal focus-trap pattern, lifted to the spatial-nav layer because
// our nav engine — not the dialog — is the input source on TV remotes.
function findActiveModal(): HTMLElement | null {
  const modals = Array.from(
    document.querySelectorAll<HTMLElement>('[aria-modal="true"]'),
  ).filter(isVisible);
  return modals.length > 0 ? modals[modals.length - 1] : null;
}

let installed = false;

export function installSpatialNav(): void {
  if (installed || typeof window === "undefined") return;
  installed = true;

  window.addEventListener(
    "keydown",
    (e: KeyboardEvent) => {
      if (!ARROW_KEYS.has(e.key)) return;
      // Cursor mode owns arrow keys on watch pages — bail so its handler
      // (registered earlier in capture phase) wins uncontested.
      if (isCursorActive()) return;
      const dir = arrowKeyToDir(e.key);
      if (!dir) return;

      const active = document.activeElement as HTMLElement | null;
      const modal = findActiveModal();

      // Cold start — body has focus, no element selected. Pick the first
      // focusable on the page (or in the active modal if one is open) so
      // D-pad immediately "wakes up."
      if (!active || active === document.body || active === document.documentElement) {
        const root: ParentNode = modal ?? document;
        const first = Array.from(
          root.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
        ).find(isVisible);
        if (first) {
          e.preventDefault();
          first.focus();
          first.scrollIntoView({ block: "nearest", inline: "nearest" });
        }
        return;
      }

      if (!shouldIntercept(active)) return;

      // If a modal is open and focus somehow escaped to outside it,
      // pull focus back inside on the next D-pad press. Otherwise the
      // user is stuck navigating elements behind the backdrop.
      if (modal && !modal.contains(active)) {
        const reentry = Array.from(
          modal.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
        ).find(isVisible);
        if (reentry) {
          e.preventDefault();
          reentry.focus();
          reentry.scrollIntoView({ block: "nearest", inline: "nearest" });
        }
        return;
      }

      const root: ParentNode = modal ?? document;
      const candidates = Array.from(
        root.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
      ).filter(isVisible);

      const next = findInDirection(active, candidates, dir);
      if (!next) return;

      e.preventDefault();
      next.focus();
      // Use scrollIntoView with `nearest` so we don't yank the page when
      // the target is already partially visible. Combined with the global
      // *:focus-visible scroll-margin (set in index.css), focused elements
      // get a clean ~100px of breathing room from row masks / sticky chrome.
      next.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });
    },
    // Capture-phase so our handler runs BEFORE any element-level handlers
    // that might want to consume the event (e.g. <select>'s native arrow
    // handling — we already short-circuit those above via shouldIntercept).
    true,
  );
}
