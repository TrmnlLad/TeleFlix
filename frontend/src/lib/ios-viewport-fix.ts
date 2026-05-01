// iOS Safari pinch-zoom recovery for position-sticky elements.
//
// THE BUG (long-standing iOS Safari, reproduced as recent as iOS 26):
//
//   1. User pinch-zooms a page that contains a `position: sticky;
//      top: 0` header.
//   2. The visual viewport scales but the layout viewport doesn't.
//   3. iOS Safari's sticky-tracking code keys off the LAYOUT viewport
//      scroll position, not the visual viewport. The header ends up
//      visually displaced — pinned to the layout-viewport top, which
//      is no longer where the user is looking.
//   4. Until the user manually scrolls the layout viewport even by a
//      pixel, the header stays mispositioned.
//
// THE WORKAROUND
//
//   • Listen to the Visual Viewport API for scale changes. The API
//     fires `resize` and `scroll` events that include the current
//     scale factor.
//   • When scale changes meaningfully (>5% delta), nudge the layout
//     viewport scroll position by 1px and back. This is the smallest
//     scroll iOS recognizes as a scroll event, and it forces the
//     sticky-tracking code to recompute every sticky element's
//     position relative to the visible top.
//   • The nudge is rAF-throttled so a sustained pinch-zoom (which
//     fires resize repeatedly) doesn't queue up dozens of scrollTos.
//
// This is purely a visual fix — no DOM mutations, no React state, no
// component re-renders. Safe to install once at app startup. No-op on
// browsers without Visual Viewport API (older iOS, very old Android).
//
// Confirmed needed for iOS Safari 17+ as of 2026-04-30. Not needed
// for desktop Chrome / Firefox / Safari (their sticky tracking uses
// the visual viewport correctly). The early-return on missing
// `window.visualViewport` keeps the cost zero on those platforms.

export function installIosViewportFix(): void {
  if (typeof window === "undefined") return;
  const vv = window.visualViewport;
  if (!vv) return;

  let lastScale = vv.scale;
  let nudgePending = false;

  const nudge = (): void => {
    if (nudgePending) return;
    nudgePending = true;
    requestAnimationFrame(() => {
      nudgePending = false;
      const y = window.scrollY;
      // Force horizontal scroll back to 0 on every nudge. The page
      // itself sets `overflow-x: clip` on body, so x-scroll *should*
      // be impossible — but during the pinch gesture iOS can still
      // briefly land at scrollX > 0 before the clip rule re-clamps
      // (we've seen this on iOS 17/18). A sticky header references
      // layout-viewport scrollLeft for its `left:` resolution, so a
      // non-zero x leaves the header pinned off-axis from the user's
      // visual viewport. Snapping to 0 here re-aligns it.
      // 1px down-then-back on Y: iOS treats this as a real scroll
      // event, which re-runs the sticky-position pass for every
      // sticky element on the page. Magnitude is too small to be
      // visible.
      window.scrollTo(0, Math.max(0, y - 1));
      window.scrollTo(0, y);
    });
  };

  const onScaleMaybeChanged = (): void => {
    if (Math.abs(vv.scale - lastScale) > 0.05) {
      lastScale = vv.scale;
      nudge();
    }
  };

  // resize fires repeatedly during the pinch gesture as the scale
  // factor changes. scroll also fires when the user releases at a
  // non-1.0 scale and the page settles. Both paths converge on the
  // same nudge call (rAF-throttled).
  vv.addEventListener("resize", onScaleMaybeChanged);
  vv.addEventListener("scroll", onScaleMaybeChanged);
}
