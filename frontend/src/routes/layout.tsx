import { useEffect, useState, type ReactNode } from "react";
import { Link, Outlet, useLocation, type Location } from "react-router-dom";
import {
  Bars3Icon,
  MagnifyingGlassIcon,
  XMarkIcon,
} from "@heroicons/react/24/outline";

import { ProfileGate } from "@/components/profile/profile-gate";
import { ProfileSwitcher } from "@/components/profile/profile-switcher";
import { cn } from "@/lib/cn";
import { pushBackHandler } from "@/lib/native";
import { installSpatialNav } from "@/lib/spatial-nav";

// Install once at module load so it's ready before the first render. Idempotent.
installSpatialNav();

interface NavItem {
  to: string;
  label: string;
  isActive: (loc: Location) => boolean;
}

// NavLink's auto-`isActive` only compares pathnames, which collapses Home /
// Movies / TV Shows together (all three resolve to pathname `/`). Each item
// carries its own predicate so the active underline lands on exactly one.
const NAV_ITEMS: NavItem[] = [
  {
    to: "/",
    label: "Home",
    isActive: (loc) => loc.pathname === "/" && !loc.search,
  },
  {
    to: "/movies",
    label: "Movies",
    isActive: (loc) => loc.pathname === "/movies",
  },
  {
    to: "/tv",
    label: "TV Shows",
    isActive: (loc) => loc.pathname === "/tv",
  },
  {
    to: "/live",
    label: "Live",
    isActive: (loc) => loc.pathname.startsWith("/live"),
  },
];

export function Layout(): ReactNode {
  const [mobileOpen, setMobileOpen] = useState(false);
  const location = useLocation();

  // Close the mobile drawer on route change so navigation taps don't
  // leave the menu open over the new page.
  useEffect(() => {
    setMobileOpen(false);
  }, [location.pathname]);

  // Mobile-menu close-on-back. Capacitor's backButton listener (installed
  // once in lib/native.ts) walks our LIFO handler stack; this one claims
  // the press while the menu is open and closes it instead of letting the
  // router navigate back. No-op in browser dev (isNative() is false there).
  useEffect(() => {
    if (!mobileOpen) return;
    return pushBackHandler(() => {
      setMobileOpen(false);
      return true;
    });
  }, [mobileOpen]);

  // min-h-dvh tracks the dynamic visual viewport — adjusts when
  // Safari's URL bar shows/hides AND scales correctly under pinch-
  // zoom. The min-h-screen fallback (= 100vh) is for browsers
  // without dvh support (older Android WebView, very old iOS).
  return (
    <div className="min-h-screen min-h-[100dvh] bg-bg">
      {/* Header. Inline nav (HOME / MOVIES / TV SHOWS / LIVE with the
          accent underline on the active route) shows from `md` (768px)
          up — covers iPhone landscape (~932px), iPad, desktop, and the
          Pi 4 / Android TV chrome at 1280×720. Below `md` (iPhone
          portrait, narrow phones) the hamburger drawer takes over.
          Critically, the drawer's button uses `md:hidden` rather than
          `lg:hidden`: it stays out of the focusable chain on Android
          TV's spatial-nav scoring (TV always renders ≥md+) so D-pad
          left/right between brand and nav doesn't get hijacked by an
          invisible-but-focusable hamburger. */}
      {/* Header bar fills edge-to-edge of the viewport — sticky 100%-
          width so the dark backdrop reaches the device edges on
          landscape iPhone. The INNER container is what absorbs the
          notch via .safe-px-3 / .safe-px-6 (max() between the design
          padding and env(safe-area-inset-*)). On non-notched devices
          (TV, desktop, iPad portrait) env() resolves to 0 and the
          padding stays at the design value. */}
      {/* transform-gpu (translateZ(0)) forces a dedicated compositing
          layer on the sticky header. Without it, iOS Safari's sticky
          tracking can desync from the visual viewport after a pinch-
          zoom — the header pins to the layout viewport top, which is
          off-screen visually until the user scrolls. The GPU layer
          escape-hatches that bug.
          Solid bg-bg replaces the previous bg-bg/90 + backdrop-blur:
          backdrop-filter is the canonical iOS Safari composite-pass
          offender during pinch-zoom — it can fail to repaint the
          blurred surface and leaves the header looking corrupted
          until a scroll event re-triggers paint. Solid bg is visually
          ~identical against our dark page bg, costs nothing, and
          eliminates the entire class of zoom-paint bugs on iOS. */}
      {/* safe-pt pushes the inner h-14 row down by env(safe-area-inset-top)
          so the iPhone status bar (time, signal, battery) doesn't overlap
          the nav content in iOS standalone PWA mode. The header's bg-bg
          extends edge-to-edge AND under the translucent status bar (per
          `apple-mobile-web-app-status-bar-style: black-translucent` in
          index.html). On non-notched devices and desktop browsers,
          env(safe-area-inset-top) resolves to 0 — no visual change. */}
      <header className="sticky top-0 z-[60] border-b border-bg-3 bg-bg transform-gpu safe-pt">
        <div className="mx-auto flex h-14 max-w-7xl items-center justify-between gap-4 safe-px-3 sm:safe-px-4 md:gap-8 md:safe-px-6">
          <div className="flex min-w-0 items-center gap-2 sm:gap-3">
            <button
              type="button"
              aria-label={mobileOpen ? "Close menu" : "Open menu"}
              aria-expanded={mobileOpen}
              onClick={() => setMobileOpen((v) => !v)}
              className="-ml-1 inline-flex h-10 w-10 items-center justify-center rounded-full text-text-3 transition hover:bg-bg-2 hover:text-text-1 md:hidden"
            >
              {mobileOpen ? (
                <XMarkIcon className="h-6 w-6" />
              ) : (
                <Bars3Icon className="h-6 w-6" />
              )}
            </button>
            <Link to="/" className="flex min-w-0 items-center gap-2">
              <StarLogo />
              <span className="truncate text-base font-bold tracking-tight text-text-1 sm:text-lg">
                TeleFlix
              </span>
            </Link>
          </div>
          <nav className="hidden flex-1 items-center gap-5 md:flex md:gap-7 md:pl-4 lg:pl-8">
            {NAV_ITEMS.map((item) => {
              const active = item.isActive(location);
              return (
                <Link
                  key={item.to}
                  to={item.to}
                  className={cn(
                    "relative py-1 text-sm font-medium uppercase tracking-wider transition",
                    active
                      ? "text-text-1 after:absolute after:-bottom-2 after:left-0 after:right-0 after:h-[3px] after:rounded-full after:bg-accent"
                      : "text-text-3 hover:text-text-1",
                  )}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>
          <div className="flex items-center gap-1 sm:gap-2">
            <button
              type="button"
              aria-label="Search"
              // The page's search field used to be a real <input>, but search-form.tsx
              // was refactored to a <button data-search-form> because Android TV's IME
              // intercepts D-pad arrow keys on a focused <input> (cursor-move semantics
              // override our spatial nav). The selector here MUST match that button —
              // the prior `input[type=search][data-search-form]` was a stale selector
              // that returned null, which is why this icon felt dead. Once focused we
              // also .click() so the search keyboard opens in a single OK press instead
              // of requiring the user to press OK twice (focus, then activate).
              onClick={() => {
                const el = document.querySelector<HTMLButtonElement>(
                  "[data-search-form]",
                );
                if (!el) return;
                el.scrollIntoView({ behavior: "smooth", block: "center" });
                el.focus();
                el.click();
              }}
              className="inline-flex h-10 w-10 items-center justify-center rounded-full text-text-3 transition hover:bg-bg-2 hover:text-text-1"
            >
              <MagnifyingGlassIcon className="h-5 w-5" />
            </button>
            <ProfileSwitcher />
          </div>
        </div>
        {mobileOpen && (
          <nav
            id="mobile-nav-drawer"
            className="border-t border-bg-3 bg-bg/95 pb-3 pt-2 safe-px-3 sm:safe-px-4 md:hidden"
          >
            {NAV_ITEMS.map((item) => {
              const active = item.isActive(location);
              return (
                <Link
                  key={item.to}
                  to={item.to}
                  onClick={() => setMobileOpen(false)}
                  className={cn(
                    "block rounded-md px-3 py-3 text-base font-medium uppercase tracking-wider transition",
                    active
                      ? "bg-accent/15 text-text-1"
                      : "text-text-3 hover:bg-bg-2 hover:text-text-1",
                  )}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>
        )}
      </header>
      <main>
        <ProfileGate>
          <Outlet />
        </ProfileGate>
      </main>
    </div>
  );
}

function StarLogo(): ReactNode {
  return (
    <svg viewBox="0 0 24 24" className="h-6 w-6 shrink-0 text-accent" fill="currentColor" aria-hidden>
      <path d="M12 2l2.4 7.4H22l-6 4.4 2.3 7.2L12 16.7l-6.3 4.3L8 13.8 2 9.4h7.6z" />
    </svg>
  );
}
