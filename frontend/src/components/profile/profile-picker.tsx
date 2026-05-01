// Profile picker (Bigplans4 §5.6). Card grid with one card per profile +
// a trailing "+ New profile" tile that mounts the wizard inline.
//
// Render conditions: gate state machine routes here when
// profiles.length > 0 AND selectedId === null. Either fresh device
// landing on a populated catalog, or post-delete-of-current-profile.

import { useState, type ReactNode } from "react";
import { PlusIcon } from "@heroicons/react/24/solid";

import { FirstRunWizard } from "@/components/profile/first-run-wizard";
import { ReassignAccountModal } from "@/components/profile/reassign-account-modal";
import { colorHex } from "@/components/profile/avatar-colors";
import type { ProfileResponse } from "@/stores/profile-store";
import { useProfileStore } from "@/stores/profile-store";

export function ProfilePicker(): ReactNode {
  const profiles = useProfileStore((s) => s.profiles);
  const select = useProfileStore((s) => s.select);
  const [wizardOpen, setWizardOpen] = useState(false);
  // When a user clicks an orphaned profile card, we mount the reassign
  // modal instead of select()-ing them — selecting an orphan would
  // immediately fail at slot.acquire with IPTVSlotBusy(reason=orphaned).
  const [reassignTarget, setReassignTarget] = useState<ProfileResponse | null>(null);

  const onCardSelect = (profile: ProfileResponse) => {
    if (profile.account_id === null) {
      setReassignTarget(profile);
      return;
    }
    void select(profile.id);
  };

  return (
    <div
      className="grid min-h-[calc(100vh-3.5rem)] min-h-[calc(100dvh-3.5rem)] place-items-center bg-bg py-12 safe-px-6"
      role="dialog"
      aria-modal="true"
      aria-labelledby="picker-title"
    >
      <div className="w-full max-w-3xl">
        <h2
          id="picker-title"
          className="text-center text-2xl font-bold text-text-1"
        >
          Who's watching?
        </h2>
        <p className="mt-2 text-center text-sm text-text-3">
          Pick the profile for this TV. We'll remember it next time.
        </p>

        <div className="mt-8 grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
          {profiles.map((p) => (
            <ProfileCard key={p.id} profile={p} onSelect={() => onCardSelect(p)} />
          ))}
          <button
            type="button"
            onClick={() => setWizardOpen(true)}
            className="group flex flex-col items-center gap-3 rounded-xl border-2 border-dashed border-bg-3 bg-bg-2/50 p-6 transition hover:border-accent hover:bg-bg-2 focus:border-accent focus:outline-none"
          >
            <div className="grid h-20 w-20 place-items-center rounded-full bg-bg-3 text-text-3 transition group-hover:bg-accent/20 group-hover:text-accent">
              <PlusIcon className="h-10 w-10" />
            </div>
            <div className="text-sm font-medium text-text-3 group-hover:text-text-1">
              New profile
            </div>
          </button>
        </div>
      </div>

      {wizardOpen && <FirstRunWizard onClose={() => setWizardOpen(false)} />}
      {reassignTarget && (
        <ReassignAccountModal
          profile={reassignTarget}
          onClose={() => setReassignTarget(null)}
        />
      )}
    </div>
  );
}

function ProfileCard({
  profile,
  onSelect,
}: {
  profile: ProfileResponse;
  onSelect: () => void;
}): ReactNode {
  const orphaned = profile.account_id === null;
  return (
    <button
      type="button"
      onClick={onSelect}
      className="flex flex-col items-center gap-3 rounded-xl border border-bg-3 bg-bg-2 p-6 transition hover:scale-[1.02] hover:border-accent focus:border-accent focus:outline-none"
    >
      <div
        className="grid h-20 w-20 place-items-center rounded-full text-3xl font-bold text-white shadow-lg"
        style={{ backgroundColor: colorHex(profile.avatar_color) }}
      >
        {initial(profile.name)}
      </div>
      <div className="w-full truncate text-center text-sm font-medium text-text-1">
        {profile.name}
      </div>
      {orphaned ? (
        <div className="rounded-full bg-red-950/60 px-2 py-0.5 text-xs font-medium text-red-300">
          Needs account
        </div>
      ) : (
        <div className="text-xs text-text-3">
          {relativeUsedAt(profile.last_used_at)}
        </div>
      )}
    </button>
  );
}

function initial(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) return "?";
  return trimmed.charAt(0).toUpperCase();
}

function relativeUsedAt(unix: number): string {
  const nowSec = Math.floor(Date.now() / 1000);
  const delta = nowSec - unix;
  if (delta < 60) return "Just now";
  if (delta < 3600) return `${Math.floor(delta / 60)}m ago`;
  if (delta < 86_400) return `${Math.floor(delta / 3600)}h ago`;
  if (delta < 86_400 * 30) return `${Math.floor(delta / 86_400)}d ago`;
  return `${Math.floor(delta / (86_400 * 30))}mo ago`;
}
