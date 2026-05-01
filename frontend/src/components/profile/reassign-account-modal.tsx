// Reassign-account modal (Bigplans4 §6.7).
//
// Mounted from <ProfilePicker> when a user clicks an orphaned card
// (`account_id === null`). The orphan state happens when the operator
// removed an account from `IPTV_ACCOUNTS` env between deploys —
// reconciliation nulls the binding and the picker shows a "Needs
// account" badge. This modal lets the user reassign without leaving
// the picker.
//
// Flow: load /accounts/public → user picks one → PATCH /profiles/{id}
// → store.refresh() picks up the new binding → store.select(id) →
// gate falls through to <Outlet />. On error, the modal stays open
// and shows the message; user can retry or cancel.

import { useEffect, useRef, useState, type ReactNode } from "react";

import { apiClient, unwrapOrThrow } from "@/api/teleflix/client";
import type { components } from "@/api/teleflix/schema";
import { ApiError } from "@/api/teleflix/errors";
import { colorHex } from "@/components/profile/avatar-colors";
import { cn } from "@/lib/cn";
import { useProfileStore } from "@/stores/profile-store";
import type { ProfileResponse } from "@/stores/profile-store";

type PublicAccount = components["schemas"]["PublicAccount"];

interface Props {
  profile: ProfileResponse;
  onClose: () => void;
}

export function ReassignAccountModal({ profile, onClose }: Props): ReactNode {
  const refresh = useProfileStore((s) => s.refresh);
  const select = useProfileStore((s) => s.select);

  const [accounts, setAccounts] = useState<PublicAccount[]>([]);
  const [accountId, setAccountId] = useState<string>("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    void (async () => {
      try {
        const resp = await apiClient.GET("/accounts/public", {});
        const list = await unwrapOrThrow(resp);
        setAccounts(list);
        if (list.length > 0) setAccountId(list[0].id);
      } catch (e) {
        setError(`Couldn't load accounts: ${e}`);
      }
    })();
  }, []);

  useEffect(() => {
    dialogRef.current?.focus();
  }, []);

  const canSubmit = !!accountId && !submitting;

  const submit = async () => {
    if (!canSubmit) return;
    setSubmitting(true);
    setError(null);
    try {
      await unwrapOrThrow(
        await apiClient.PATCH("/profiles/{profile_id}", {
          params: { path: { profile_id: profile.id } },
          body: { account_id: accountId },
        }),
      );
      // Refresh picks up the new account_id; select transitions the
      // gate to <Outlet />. Don't close before select — the gate
      // reads selectedId at the next render and we want it to land
      // on home, not the picker.
      await refresh();
      await select(profile.id);
      onClose();
    } catch (e) {
      const msg =
        e instanceof ApiError
          ? e.body?.message ?? e.message
          : `Couldn't reassign: ${e}`;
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
      aria-labelledby="reassign-title"
    >
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="w-full max-w-md rounded-2xl border border-bg-3 bg-bg-2 p-6 shadow-2xl outline-none"
      >
        <div className="flex items-center gap-3">
          <span
            className="grid h-12 w-12 place-items-center rounded-full text-lg font-bold text-white"
            style={{ backgroundColor: colorHex(profile.avatar_color) }}
          >
            {profile.name.trim().charAt(0).toUpperCase() || "?"}
          </span>
          <div>
            <h2 id="reassign-title" className="text-lg font-bold text-text-1">
              Reassign account
            </h2>
            <p className="text-xs text-text-3">{profile.name}</p>
          </div>
        </div>

        <p className="mt-4 text-sm text-text-3">
          The account this profile was using is no longer configured in the
          backend. Pick a new one to keep using <strong>{profile.name}</strong>{" "}
          on this TV.
        </p>

        <div className="mt-5">
          <label className="text-xs font-medium uppercase tracking-wider text-text-3">
            Account
          </label>
          {accounts.length === 0 ? (
            <div className="mt-1 rounded-md border border-bg-3 bg-bg px-3 py-2.5 text-sm text-text-3">
              No accounts configured. Set IPTV_ACCOUNTS in the backend env.
            </div>
          ) : (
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

        {error && (
          <div className="mt-4 rounded-md border border-red-900/50 bg-red-950/40 px-3 py-2 text-sm text-red-300">
            {error}
          </div>
        )}

        <div className="mt-6 flex items-center justify-end gap-3">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md px-4 py-2 text-sm text-text-3 transition hover:text-text-1"
          >
            Cancel
          </button>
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
            {submitting ? "Reassigning…" : "Reassign"}
          </button>
        </div>
      </div>
    </div>
  );
}
