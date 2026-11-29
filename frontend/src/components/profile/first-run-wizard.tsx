// First-run profile wizard (Bigplans4 §5.5). One screen, three controls.
//
// On native (Capacitor APK): the name input opens the existing
// <VirtualKeyboard> instead of relying on Android TV's broken IME.
// Same pattern as `features/search/search-form.tsx`.
//
// ARIA: role="dialog" + aria-modal="true". The spatial-nav module
// (lib/spatial-nav.ts) reads these attributes and traps D-pad focus
// inside the modal automatically — no new code needed there.
//
// Submit flow: POST /profiles → on success, select(newId) +
// gate.refresh(). Gate transitions to <Outlet />.

import { useEffect, useRef, useState, type ReactNode } from "react";

import { apiClient, unwrapOrThrow } from "@/api/teleflix/client";
import type { components } from "@/api/teleflix/schema";
import { ApiError } from "@/api/teleflix/errors";
import { VirtualKeyboard } from "@/components/virtual-keyboard";
import { AVATAR_COLORS, type AvatarColorName } from "@/components/profile/avatar-colors";
import { cn } from "@/lib/cn";
import { isNative } from "@/lib/native";
import { useProfileStore } from "@/stores/profile-store";

type PublicAccount = components["schemas"]["PublicAccount"];

interface Props {
  /** When the wizard is rendered as the gate's first-run state, this is
   * undefined — submit just lets the store re-hydrate. When mounted
   * inline from the picker's "+ New profile" tile, the picker passes
   * an onClose to dismiss the inline modal after success. */
  onClose?: () => void;
}

export function FirstRunWizard({ onClose }: Props): ReactNode {
  const select = useProfileStore((s) => s.select);
  const refresh = useProfileStore((s) => s.refresh);

  const [name, setName] = useState("");
  const [color, setColor] = useState<AvatarColorName>("red");
  const [accountId, setAccountId] = useState<string>("");
  const [accounts, setAccounts] = useState<PublicAccount[]>([]);
  const [accountsLoaded, setAccountsLoaded] = useState(false);
  const [keyboardOpen, setKeyboardOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDivElement>(null);

  // Fetch the available account list once on mount.
  useEffect(() => {
    void (async () => {
      try {
        const resp = await apiClient.GET("/accounts/public", {});
        const list = await unwrapOrThrow(resp);
        setAccounts(list);
        if (list.length > 0) setAccountId(list[0].id);
        setAccountsLoaded(true);
      } catch (e) {
        setError(`Couldn't load accounts: ${e}`);
      }
    })();
  }, []);

  // Move initial focus to the dialog so the spatial-nav focus-trap kicks in.
  useEffect(() => {
    dialogRef.current?.focus();
  }, []);

  const trimmedName = name.trim();
  const validName = trimmedName.length >= 3 && trimmedName.length <= 30;
  // No accounts = Live TV is off on this install: the profile is created
  // without one (movies and series still work) and can be linked later.
  const needsAccount = accounts.length > 0;
  const canSubmit = validName && accountsLoaded && (!needsAccount || !!accountId) && !submitting;
  const firstRun = !onClose;

  const submit = async () => {
    if (!canSubmit) return;
    setSubmitting(true);
    setError(null);
    try {
      const resp = await apiClient.POST("/profiles", {
        body: {
          name: trimmedName,
          account_id: needsAccount ? accountId : null,
          avatar_color: color,
        },
      });
      const profile = await unwrapOrThrow(resp);
      await refresh();
      await select(profile.id);
      onClose?.();
    } catch (e) {
      const msg =
        e instanceof ApiError
          ? e.body?.message ?? e.message
          : `Couldn't create profile: ${e}`;
      setError(msg);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-bg/95 px-4 backdrop-blur"
      role="dialog"
      aria-modal="true"
      aria-labelledby="wizard-title"
    >
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="w-full max-w-lg rounded-2xl border border-bg-3 bg-bg-2 p-6 shadow-2xl outline-none"
      >
        {firstRun && (
          <div className="mb-3 text-xs font-semibold uppercase tracking-[0.2em] text-accent">
            Welcome to TeleFlix
          </div>
        )}
        <h2 id="wizard-title" className="text-xl font-bold text-text-1">
          {firstRun ? "Create your first profile" : "Create a profile"}
        </h2>
        <p className="mt-1 text-sm text-text-3">
          {firstRun
            ? "Name it after a person or a room. Everyone in the household can have their own, each with its own continue-watching and picks."
            : "Each person or TV in the household can have its own. Pick a name and a color."}
          {needsAccount && " Then choose which Live TV account it uses."}
        </p>

        {/* Name input */}
        <div className="mt-5">
          <label className="text-xs font-medium uppercase tracking-wider text-text-3">
            Name
          </label>
          {isNative() ? (
            <button
              type="button"
              onClick={() => setKeyboardOpen(true)}
              className={cn(
                "mt-1 flex w-full items-center justify-between rounded-md border border-bg-3 bg-bg px-3 py-2.5 text-left text-sm transition focus:border-accent focus:outline-none",
                trimmedName ? "text-text-1" : "text-text-3",
              )}
            >
              <span className="truncate">{trimmedName || "Tap to type a name"}</span>
              <span className="text-xs text-text-3">
                {trimmedName.length}/30
              </span>
            </button>
          ) : (
            <input
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value.slice(0, 30))}
              onKeyDown={(e) => {
                if (e.key === "Enter") void submit();
              }}
              autoFocus
              placeholder="e.g. Hector, or Living Room"
              maxLength={30}
              className="mt-1 w-full rounded-md border border-bg-3 bg-bg px-3 py-2.5 text-sm text-text-1 placeholder:text-text-3 focus:border-accent focus:outline-none"
            />
          )}
          <div className="mt-1 text-xs text-text-3">
            {trimmedName.length < 3
              ? `${3 - trimmedName.length} more character${trimmedName.length === 2 ? "" : "s"} needed`
              : `${trimmedName.length}/30 characters`}
          </div>
        </div>

        {/* Color swatches */}
        <div className="mt-5">
          <label className="text-xs font-medium uppercase tracking-wider text-text-3">
            Color
          </label>
          <div className="mt-2 flex flex-wrap gap-3">
            {AVATAR_COLORS.map((c) => (
              <button
                key={c.name}
                type="button"
                onClick={() => setColor(c.name)}
                aria-label={c.label}
                aria-pressed={color === c.name}
                className={cn(
                  "h-10 w-10 rounded-full border-2 transition",
                  color === c.name
                    ? "border-text-1 ring-2 ring-accent ring-offset-2 ring-offset-bg-2"
                    : "border-bg-3 hover:border-text-3",
                )}
                style={{ backgroundColor: c.hex }}
              />
            ))}
          </div>
        </div>

        {/* Account dropdown: only when Live TV is configured */}
        {accountsLoaded && !needsAccount && (
          <p className="mt-5 rounded-md border border-bg-3 bg-bg px-3 py-2.5 text-xs text-text-3">
            Live TV isn't set up on this server. Movies and series work right away; a Live
            TV account can be linked to this profile later.
          </p>
        )}
        {needsAccount && (
        <div className="mt-5">
          <label className="text-xs font-medium uppercase tracking-wider text-text-3">
            Live TV account
          </label>
          {(
            <select
              value={accountId}
              onChange={(e) => setAccountId(e.target.value)}
              disabled={accounts.length === 1}
              className="mt-1 w-full rounded-md border border-bg-3 bg-bg px-3 py-2.5 text-sm text-text-1 focus:border-accent focus:outline-none disabled:opacity-60"
            >
              {accounts.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.label}
                </option>
              ))}
            </select>
          )}
        </div>
        )}

        {/* Error */}
        {error && (
          <div className="mt-4 rounded-md border border-red-900/50 bg-red-950/40 px-3 py-2 text-sm text-red-300">
            {error}
          </div>
        )}

        {/* Actions */}
        <div className="mt-6 flex items-center justify-end gap-3">
          {onClose && (
            <button
              type="button"
              onClick={onClose}
              className="rounded-md px-4 py-2 text-sm text-text-3 transition hover:text-text-1"
            >
              Cancel
            </button>
          )}
          <button
            type="button"
            onClick={() => void submit()}
            disabled={!canSubmit}
            className={cn(
              "rounded-md px-4 py-2 text-sm font-medium transition",
              canSubmit
                ? "bg-accent text-white hover:bg-accent/90"
                : "cursor-not-allowed bg-bg-3 text-text-3",
            )}
          >
            {submitting ? "Creating…" : "Create profile"}
          </button>
        </div>
      </div>

      {keyboardOpen && (
        <VirtualKeyboard
          value={name}
          onChange={(next) => setName(next.slice(0, 30))}
          onSubmit={() => setKeyboardOpen(false)}
          onClose={() => setKeyboardOpen(false)}
          previewLabel={name || "Profile name"}
        />
      )}
    </div>
  );
}
