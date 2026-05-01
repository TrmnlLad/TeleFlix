// Centered logo + fade-pulse while the gate hydrates (Bigplans4 §5.4).
// The hydration timing rule says: the gate MUST NOT render <Outlet />
// until BOTH deviceStorage.getSelectedProfile() AND GET /profiles
// resolve. This is the explicit "loading" state — no other route's
// content leaks through during cold-start.

import type { ReactNode } from "react";

export function SplashSkeleton(): ReactNode {
  return (
    <div className="grid min-h-[calc(100vh-3.5rem)] min-h-[calc(100dvh-3.5rem)] place-items-center bg-bg">
      <div className="flex flex-col items-center gap-3 text-text-3 animate-pulse">
        <svg
          viewBox="0 0 24 24"
          className="h-12 w-12 text-accent"
          fill="currentColor"
          aria-hidden
        >
          <path d="M12 2l2.4 7.4H22l-6 4.4 2.3 7.2L12 16.7l-6.3 4.3L8 13.8 2 9.4h7.6z" />
        </svg>
        <div className="text-sm uppercase tracking-widest">TeleFlix</div>
      </div>
    </div>
  );
}
