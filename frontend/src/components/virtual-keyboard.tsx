// TV-friendly virtual keyboard. Pops over the bottom 30-40% of the viewport
// when a search input is focused on a Capacitor/Android-TV build (where
// `inputMode="none"` on the input suppresses the system IME).
//
// Why we built this: Android TV's system IME doesn't reliably fire submit
// events on its keyboard, so users with a D-pad remote get stuck typing in
// search inputs with no way to confirm. This keyboard:
//   - Is composed entirely of real <button> elements that the WebView's
//     spatial navigation can D-pad through naturally
//   - Has explicit Space / Backspace / Search / Close keys
//   - Calls the parent's onSubmit on Search, which actually fires
//   - Closes on Esc / system back / Close key

import { useEffect, useRef, type ReactNode, type RefObject } from "react";
import { ArrowUturnLeftIcon, MagnifyingGlassIcon, XMarkIcon } from "@heroicons/react/24/solid";

import { cn } from "@/lib/cn";
import { pushBackHandler } from "@/lib/native";

interface VirtualKeyboardProps {
  /** Current text value. */
  value: string;
  /** Called with the new value after each key press / backspace / clear. */
  onChange: (next: string) => void;
  /** Called when the user presses the Search key. The keyboard does NOT
   * auto-close — let the parent decide. */
  onSubmit?: () => void;
  /** Called on Close key, Escape, or system Back. */
  onClose: () => void;
  /** Optional preview line above the keys; falls back to the current value. */
  previewLabel?: string;
}

const ROWS: readonly (readonly string[])[] = [
  ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"],
  ["q", "w", "e", "r", "t", "y", "u", "i", "o", "p"],
  ["a", "s", "d", "f", "g", "h", "j", "k", "l"],
  ["z", "x", "c", "v", "b", "n", "m"],
];

export function VirtualKeyboard({
  value,
  onChange,
  onSubmit,
  onClose,
  previewLabel,
}: VirtualKeyboardProps): ReactNode {
  const firstKeyRef = useRef<HTMLButtonElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);

  // Save the previously-focused element on mount, restore it on unmount.
  // Prevents the "stuck on search" bug — when the keyboard closes, focus
  // returns to the SearchTrigger <button>, and pressing D-pad-down from
  // there moves focus naturally to the next focusable below (the first
  // channel row in the rail, or first card on a search-results page).
  useEffect(() => {
    previousFocusRef.current = document.activeElement as HTMLElement | null;
    firstKeyRef.current?.focus();
    return () => {
      const el = previousFocusRef.current;
      // Defer to the next frame so any unmount-time DOM changes have settled
      // before we move focus — otherwise some WebViews drop the call.
      if (el && typeof el.focus === "function") {
        requestAnimationFrame(() => {
          try {
            el.focus({ preventScroll: true });
          } catch {
            /* element gone — ignore */
          }
        });
      }
    };
  }, []);

  // System Back / Capacitor backButton closes the keyboard before falling
  // through to router-back. No-op on non-native (browser handles Esc below).
  useEffect(() => {
    return pushBackHandler(() => {
      onClose();
      return true;
    });
  }, [onClose]);

  // Escape closes the keyboard in browser/dev.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const append = (c: string) => onChange(value + c);
  const backspace = () => onChange(value.slice(0, -1));
  const clear = () => onChange("");

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center"
      role="dialog"
      aria-modal="true"
      aria-label="On-screen keyboard"
    >
      {/* Backdrop. Click to close (mouse / touch); D-pad uses Close/Back.
          Solid translucent black — NO backdrop-blur. The Pi 4's GPU
          struggles with backdrop-filter (image_reader exhaustion under
          load), and bg-black/70 darkens the page just as legibly without
          the per-frame compositing cost. Full inset-0 — the navbar's
          z-[60] in routes/layout.tsx keeps it crisp above this layer. */}
      <button
        type="button"
        aria-hidden="true"
        tabIndex={-1}
        onClick={onClose}
        className="absolute inset-0 bg-black/70"
      />
      <div className="relative w-full max-w-3xl rounded-t-2xl border-t border-bg-3 bg-bg-1 px-2 pb-6 pt-5 shadow-2xl sm:px-6">
        <div className="mb-4 flex items-center gap-3">
          <div className="flex-1 truncate rounded-md border border-bg-3 bg-bg-2 px-4 py-2 text-base text-text-1">
            {value || (
              <span className="text-text-4">{previewLabel ?? "Type to search…"}</span>
            )}
            <span className="ml-0.5 inline-block h-5 w-0.5 animate-pulse bg-accent align-text-bottom" />
          </div>
          {value.length > 0 && (
            <button
              type="button"
              onClick={clear}
              className="rounded-md border border-bg-3 bg-bg-2 px-3 py-2 text-xs font-semibold uppercase tracking-wider text-text-3 transition hover:border-accent hover:text-text-1"
            >
              Clear
            </button>
          )}
        </div>

        <div className="space-y-1.5">
          {ROWS.map((row, ri) => (
            <div
              key={ri}
              // Stagger is sm-and-up only — phone-portrait can't spare the
              // horizontal real estate, the edge keys would clip.
              className={cn(
                "flex justify-center gap-1 sm:gap-1.5",
                ri === 1 && "sm:px-3",
                ri === 2 && "sm:px-6",
                ri === 3 && "sm:px-9",
              )}
            >
              {row.map((c, ci) => (
                <KeyButton
                  key={c}
                  onClick={() => append(c)}
                  fillRow
                  refCallback={ri === 0 && ci === 0 ? firstKeyRef : null}
                >
                  {c.toUpperCase()}
                </KeyButton>
              ))}
            </div>
          ))}
          <div className="flex justify-center gap-1 pt-2 sm:gap-1.5">
            <KeyButton onClick={() => append(" ")} className="w-24 sm:w-40">
              Space
            </KeyButton>
            <KeyButton onClick={backspace} ariaLabel="Backspace">
              <ArrowUturnLeftIcon className="h-4 w-4" aria-hidden />
            </KeyButton>
            {onSubmit && (
              <KeyButton
                onClick={onSubmit}
                ariaLabel="Search"
                variant="accent"
                className="px-5"
              >
                <MagnifyingGlassIcon className="h-4 w-4" aria-hidden />
                <span className="ml-2 text-sm">Search</span>
              </KeyButton>
            )}
            <KeyButton onClick={onClose} ariaLabel="Close keyboard" variant="muted">
              <XMarkIcon className="h-4 w-4" aria-hidden />
            </KeyButton>
          </div>
        </div>
      </div>
    </div>
  );
}

interface KeyButtonProps {
  onClick: () => void;
  children: ReactNode;
  className?: string;
  ariaLabel?: string;
  variant?: "default" | "accent" | "muted";
  refCallback?: RefObject<HTMLButtonElement> | null;
  /** Letter/number keys opt in: flex-share the row's width on phone-
   * portrait so 10 keys fit in ~390px, snap back to fixed 44px at sm+. */
  fillRow?: boolean;
}

function KeyButton({
  onClick,
  children,
  className,
  ariaLabel,
  variant = "default",
  refCallback,
  fillRow = false,
}: KeyButtonProps): ReactNode {
  return (
    <button
      ref={refCallback ?? null}
      type="button"
      onClick={onClick}
      aria-label={ariaLabel}
      className={cn(
        "inline-flex h-11 items-center justify-center rounded-md text-sm font-semibold uppercase transition",
        fillRow
          ? "min-w-0 flex-1 basis-0 sm:min-w-[2.75rem] sm:flex-none sm:basis-auto"
          : "min-w-[2.75rem]",
        variant === "default" &&
          "bg-bg-2 text-text-1 hover:bg-bg-3 focus-visible:scale-110 focus-visible:bg-accent focus-visible:text-white",
        variant === "accent" &&
          "bg-accent text-white hover:bg-accent-hover focus-visible:scale-110",
        variant === "muted" &&
          "bg-bg-2 text-text-3 hover:bg-bg-3 hover:text-text-1 focus-visible:scale-110 focus-visible:bg-bg-3 focus-visible:text-text-1",
        className,
      )}
    >
      {children}
    </button>
  );
}
