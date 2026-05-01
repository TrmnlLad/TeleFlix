import { useState, type FormEvent } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { MagnifyingGlassIcon, XMarkIcon } from "@heroicons/react/24/outline";

import { VirtualKeyboard } from "@/components/virtual-keyboard";
import { cn } from "@/lib/cn";
import { useRecentSearches } from "@/stores/recent-searches";

interface SearchFormProps {
  initialQuery?: string;
  /** Placeholder + a11y label. Defaults to the cross-type wording used on home. */
  placeholder?: string;
  /** Where to navigate on submit. Defaults to the current pathname so each
   * page (/, /movies, /tv) keeps the user on its own results screen. */
  submitTo?: string;
}

// Notes on the input shape:
//
// On Android TV the system IME is broken (its submit doesn't fire form events),
// so we don't render a real text <input>. The "search field" is a <button>
// that opens our <VirtualKeyboard>. This avoids the WebView intercepting D-pad
// arrow keys as text-cursor moves on a focused <input>, which left users
// stuck on the search field unable to D-pad-down to results / channels.
//
// `data-search-form` stays as an attribute for the navbar's search-icon
// button to pick up via document.querySelector — the focus() call there
// will land on this trigger and pressing OK opens the keyboard.

export function SearchForm({
  initialQuery = "",
  placeholder = "Search a movie or TV show…",
  submitTo,
}: SearchFormProps) {
  const [query, setQuery] = useState(initialQuery);
  const [keyboardOpen, setKeyboardOpen] = useState(false);
  const push = useRecentSearches((s) => s.push);
  const navigate = useNavigate();
  const location = useLocation();

  const submit = (e?: FormEvent) => {
    e?.preventDefault();
    const q = query.trim();
    if (!q) return;
    push(q);
    const target = submitTo ?? location.pathname;
    navigate(`${target}?q=${encodeURIComponent(q)}`);
  };

  return (
    <>
      <form
        onSubmit={submit}
        className="flex w-full max-w-2xl items-stretch gap-2"
      >
        <button
          type="button"
          data-search-form
          onClick={() => setKeyboardOpen(true)}
          aria-label={placeholder}
          className="flex w-full items-center gap-3 rounded-full border border-bg-3 bg-bg-1 px-4 py-3 text-left text-base shadow-md transition hover:border-accent focus-visible:border-accent"
        >
          <MagnifyingGlassIcon
            className="h-5 w-5 shrink-0 text-text-4"
            aria-hidden
          />
          <span className={cn("truncate", query ? "text-text-1" : "text-text-4")}>
            {query || placeholder}
          </span>
        </button>
        {query.length > 0 && (
          <button
            type="button"
            onClick={() => setQuery("")}
            aria-label="Clear search"
            title="Clear"
            className="inline-flex h-12 w-12 shrink-0 items-center justify-center rounded-full border border-bg-3 bg-bg-1 text-text-3 transition hover:border-accent hover:text-text-1"
          >
            <XMarkIcon className="h-5 w-5" aria-hidden />
          </button>
        )}
      </form>
      {keyboardOpen && (
        <VirtualKeyboard
          value={query}
          onChange={setQuery}
          onSubmit={() => {
            setKeyboardOpen(false);
            // Defer the actual submit by one frame so the keyboard's focus
            // restore (which fires on unmount) doesn't race with the
            // navigation. Without this, on slower devices the navigate()
            // can fire while the keyboard's cleanup hasn't run, leaving
            // focus orphaned.
            requestAnimationFrame(() => submit());
          }}
          onClose={() => setKeyboardOpen(false)}
          previewLabel={placeholder}
        />
      )}
    </>
  );
}
