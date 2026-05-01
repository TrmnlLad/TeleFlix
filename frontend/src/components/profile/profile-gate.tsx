// Profile gate state machine (Bigplans4 §5.3). Wraps every route's
// content. Cold-start lifecycle:
//
//   idle → loading → (error | ready)
//   ready → empty (DB empty) → <FirstRunWizard />
//          → unselected (storage empty) → <ProfilePicker />
//          → selected → <Outlet />
//
// The "MUST NOT render children until BOTH storage AND /profiles
// resolve" rule (§5.4) is enforced by the loading branch — no other
// route's content leaks through during cold-start.

import { useEffect, type ReactNode } from "react";
import { FirstRunWizard } from "@/components/profile/first-run-wizard";
import { GateError } from "@/components/profile/gate-error";
import { ProfilePicker } from "@/components/profile/profile-picker";
import { SplashSkeleton } from "@/components/profile/splash-skeleton";
import { useProfileStore } from "@/stores/profile-store";

export function ProfileGate({ children }: { children: ReactNode }): ReactNode {
  const status = useProfileStore((s) => s.status);
  const profiles = useProfileStore((s) => s.profiles);
  const selectedId = useProfileStore((s) => s.selectedId);
  const hydrate = useProfileStore((s) => s.hydrate);

  useEffect(() => {
    if (status === "idle") void hydrate();
  }, [status, hydrate]);

  if (status === "idle" || status === "loading") return <SplashSkeleton />;
  if (status === "error") return <GateError />;
  if (profiles.length === 0) return <FirstRunWizard />;
  if (selectedId === null) return <ProfilePicker />;
  return <>{children}</>;
}
