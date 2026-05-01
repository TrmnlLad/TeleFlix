// Gate-level error UI: shown when GET /profiles fails (backend
// unreachable, transient 5xx, etc.). Provides a "Try again" button that
// re-runs hydrate(); not a router error boundary because the gate
// never reached "ready" — there's no children to fall back to.

import type { ReactNode } from "react";
import { useProfileStore } from "@/stores/profile-store";

export function GateError(): ReactNode {
  const error = useProfileStore((s) => s.error);
  const hydrate = useProfileStore((s) => s.hydrate);

  return (
    <div className="grid min-h-[calc(100vh-3.5rem)] min-h-[calc(100dvh-3.5rem)] place-items-center bg-bg safe-px-6">
      <div className="max-w-md text-center">
        <div className="text-lg font-semibold text-text-1">
          Couldn't reach the backend
        </div>
        <div className="mt-2 text-sm text-text-3">
          We need the profile catalog before we can show you anything. Check that
          the backend is running and try again.
        </div>
        {error && (
          <pre className="mt-3 truncate rounded bg-bg-2 px-3 py-2 text-xs text-text-3">
            {error}
          </pre>
        )}
        <button
          type="button"
          onClick={() => void hydrate()}
          className="mt-6 rounded-md bg-accent px-4 py-2 text-sm font-medium text-white transition hover:bg-accent/90"
        >
          Try again
        </button>
      </div>
    </div>
  );
}
