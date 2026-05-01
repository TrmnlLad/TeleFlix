// Navbar profile switcher (Bigplans4 §5.6). Replaces the dead
// <UserCircleIcon> placeholder in `routes/layout.tsx`.
//
// Click → popover lists all profiles + "Manage profiles" link.
// Click on a different profile → store.select(id) bumps last_used_at,
// switches the X-Teleflix-Profile header, re-keys the per-profile
// zustand stores (Bigplans4 §5.7 / Bigplans4 STOP E).
//
// Uses HeadlessUI Popover for click-outside + keyboard (already a dep).

import { Popover, PopoverButton, PopoverPanel } from "@headlessui/react";
import { type ReactNode } from "react";
import { CheckIcon } from "@heroicons/react/24/solid";

import { colorHex } from "@/components/profile/avatar-colors";
import { cn } from "@/lib/cn";
import { useProfileStore } from "@/stores/profile-store";

export function ProfileSwitcher(): ReactNode {
  const profiles = useProfileStore((s) => s.profiles);
  const selectedId = useProfileStore((s) => s.selectedId);
  const select = useProfileStore((s) => s.select);

  const current = profiles.find((p) => p.id === selectedId);

  return (
    <Popover className="relative">
      <PopoverButton
        aria-label={current ? `Profile: ${current.name}` : "Profile"}
        // 44px hit-target meets the iOS HIG floor for touch. The visible
        // avatar circle is 32px and is centered inside that hit area.
        className="inline-flex h-11 w-11 items-center justify-center rounded-full text-text-3 transition hover:bg-bg-2 hover:text-text-1 focus:outline-none data-[focus]:ring-2 data-[focus]:ring-accent"
      >
        <span
          className="grid h-8 w-8 place-items-center rounded-full text-sm font-bold text-white"
          style={{ backgroundColor: colorHex(current?.avatar_color) }}
        >
          {initial(current?.name)}
        </span>
      </PopoverButton>
      <PopoverPanel
        anchor={{ to: "bottom end", gap: 8 }}
        className="z-[70] w-64 rounded-xl border border-bg-3 bg-bg-2 p-2 shadow-2xl focus:outline-none"
      >
        {({ close }) => (
          <ul className="flex flex-col gap-1" role="menu">
            {profiles.map((p) => {
              const isCurrent = p.id === selectedId;
              return (
                <li key={p.id} role="none">
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => {
                      void select(p.id);
                      close();
                    }}
                    className={cn(
                      "flex w-full items-center gap-3 rounded-md px-2 py-2 text-left text-sm transition",
                      isCurrent ? "bg-bg-3 text-text-1" : "text-text-3 hover:bg-bg-3 hover:text-text-1",
                    )}
                  >
                    <span
                      className="grid h-7 w-7 place-items-center rounded-full text-xs font-bold text-white"
                      style={{ backgroundColor: colorHex(p.avatar_color) }}
                    >
                      {initial(p.name)}
                    </span>
                    <span className="flex-1 truncate">{p.name}</span>
                    {isCurrent && <CheckIcon className="h-4 w-4 text-accent" />}
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </PopoverPanel>
    </Popover>
  );
}

function initial(name: string | undefined): string {
  if (!name) return "?";
  return name.trim().charAt(0).toUpperCase() || "?";
}
