// Visible D-pad cursor for Android TV. Mounted by routes that opt in (movie
// + series watch pages). Pure presentation — all movement, click dispatch,
// and focus guarding lives in lib/cursor-mode.ts.
//
// Why a React Portal? Earlier versions imperatively `appendChild`'d the
// cursor between body ↔ fullscreen-wrapper to keep it visible during
// fullscreen. That broke React's reconciliation: when the watch page
// errored and the component unmounted, React tried to remove the cursor
// from the location it THOUGHT the cursor was in (its virtual DOM
// position) — but we had moved the actual element. React silently failed
// to clean up, and on the next render we got a duplicate cursor (one
// orphaned + one freshly mounted). createPortal lets React own the DOM
// position; we just tell it WHERE to render via a state variable, and
// React handles attach/detach correctly across all lifecycle paths
// including ErrorBoundary catches.

import { useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { isNative, pushBackHandler } from "@/lib/native";
import {
  disableCursorMode,
  enableCursorMode,
  registerCursorElement,
  wakeCursor,
} from "@/lib/cursor-mode";

interface VirtualCursorProps {
  /** Called when the user presses Back while cursor mode is active.
   * Crucial: cursor mode CLAIMS the Back press so it never falls through
   * to the default `window.history.back()`. On the watch page during ads,
   * the iframe pushes entries onto the composite browser history, so a
   * fall-through `history.back()` would back-navigate the AD iframe
   * instead of leaving the watch page — and the iframe ad would steal
   * focus on reload, killing cursor input. Pass an explicit React Router
   * navigation here. */
  onBack: () => void;
}

const HALO_PX = 44;
const DOT_PX = 22;
const ACCENT = "#e50914";

export function VirtualCursor({ onBack }: VirtualCursorProps): ReactNode {
  const rootRef = useRef<HTMLDivElement | null>(null);
  const dotRef = useRef<HTMLDivElement | null>(null);
  const haloRef = useRef<HTMLDivElement | null>(null);
  // The Portal target. Tracks fullscreen state so the cursor renders inside
  // the fullscreen ancestor when one exists (since the browser hides
  // siblings of the fullscreen element). When the fullscreen ancestor is
  // the cross-origin iframe itself, we can't portal into it — but
  // cursor-mode.ts will swap iframe-fullscreen for wrapper-fullscreen
  // (same-origin), and on that follow-up fullscreenchange we'll target
  // the wrapper.
  const [portalTarget, setPortalTarget] = useState<HTMLElement | null>(() =>
    typeof document === "undefined" ? null : document.body,
  );

  useEffect(() => {
    if (!isNative()) return;

    const updatePortalTarget = () => {
      const fs = document.fullscreenElement as HTMLElement | null;
      if (fs && fs.tagName !== "IFRAME") {
        setPortalTarget(fs);
      } else {
        setPortalTarget(document.body);
      }
    };
    document.addEventListener("fullscreenchange", updatePortalTarget);
    updatePortalTarget();

    registerCursorElement(rootRef.current, dotRef.current, haloRef.current);
    enableCursorMode();

    // Two-step Back semantics, matching standard TV-app expectation:
    //   1) If something is fullscreen (typically VidFast's iframe-promoted
    //      wrapper after our swap), exit fullscreen FIRST. The portal
    //      auto-relocates to body via the fullscreenchange listener above.
    //   2) Otherwise, leave the watch page via React Router (NOT
    //      window.history.back, which would back-navigate the iframe ad
    //      through composite history — see the long comment on the
    //      onBack prop above).
    const releaseBack = pushBackHandler(() => {
      if (document.fullscreenElement) {
        void document.exitFullscreen().catch(() => undefined);
        wakeCursor();
        return true;
      }
      onBack();
      return true;
    });

    return () => {
      document.removeEventListener("fullscreenchange", updatePortalTarget);
      releaseBack();
      registerCursorElement(null, null, null);
      disableCursorMode();
    };
  }, [onBack]);

  if (!isNative() || !portalTarget) return null;

  // Element is the SAME instance across portal target changes — React
  // moves it via reconciliation, preserving our refs and any imperative
  // state (style.transform from cursor-mode.ts's rAF loop).
  return createPortal(
    <div
      ref={rootRef}
      aria-hidden
      style={{
        position: "fixed",
        left: 0,
        top: 0,
        width: HALO_PX,
        height: HALO_PX,
        pointerEvents: "none",
        zIndex: 2147483647,
        // willChange:transform keeps the element on its own GPU layer for
        // the imperative per-frame transform updates from cursor-mode.ts.
        // opacity transition is for the 7s idle fade — explicitly NOT on
        // transform, which would visibly lag movement at 60fps.
        willChange: "transform, opacity",
        transform: "translate3d(-100px, -100px, 0)",
        opacity: 1,
        transition: "opacity 280ms ease",
      }}
    >
      {/* Soft outer halo */}
      <div
        ref={haloRef}
        style={{
          position: "absolute",
          inset: 0,
          borderRadius: "50%",
          background: `radial-gradient(circle at center, ${ACCENT}55 0%, ${ACCENT}22 40%, transparent 70%)`,
          opacity: 0.85,
          transform: "scale(1)",
          transition: "transform 180ms ease-out, opacity 180ms ease-out",
          willChange: "transform, opacity",
        }}
      />
      {/* Inner dot */}
      <div
        ref={dotRef}
        style={{
          position: "absolute",
          left: (HALO_PX - DOT_PX) / 2,
          top: (HALO_PX - DOT_PX) / 2,
          width: DOT_PX,
          height: DOT_PX,
          borderRadius: "50%",
          background: "rgba(255,255,255,0.95)",
          border: `2px solid ${ACCENT}`,
          boxShadow:
            "0 2px 8px rgba(0,0,0,0.5), 0 0 0 1px rgba(0,0,0,0.2) inset",
          transform: "scale(1)",
          transition: "transform 120ms ease-out",
          willChange: "transform",
        }}
      />
    </div>,
    portalTarget,
  );
}
