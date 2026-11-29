// "Your subscription is in use elsewhere" banner (§7).

import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { ApiError } from "@/api/teleflix/errors";

interface SlotBusyBannerProps {
  error: ApiError;
  onRetry?: () => void;
  backHref?: string;
}

export function SlotBusyBanner({
  error,
  onRetry,
  backHref = "/live",
}: SlotBusyBannerProps): ReactNode {
  const code = error.code ?? "";
  const isLocal = code === "IPTV_SLOT_BUSY";
  const isUpstream = code === "IPTV_SLOT_BUSY_UPSTREAM";
  const details = error.body?.details as
    | {
        reason?: string;
        circuit_open?: boolean;
        retry_after_s?: number;
        holder_profile_id?: string;
        profile_id?: string;
      }
    | undefined;
  const isCrossProfile =
    isLocal &&
    !!details?.holder_profile_id &&
    !!details?.profile_id &&
    details.holder_profile_id !== details.profile_id;
  const isProviderRateLimit =
    details?.circuit_open === true ||
    details?.reason === "provider_session_limit" ||
    details?.reason === "provider_session_decay" ||
    details?.reason === "all_hosts_cooling" ||
    details?.reason === "all_hosts_transient";
  const retryHint =
    typeof details?.retry_after_s === "number" && details.retry_after_s > 0
      ? ` (~${Math.ceil(details.retry_after_s)}s)`
      : " (~30s)";

  const title = isCrossProfile
    ? "Taking over the stream slot"
    : isLocal
      ? "You're already watching another channel"
      : isUpstream && isProviderRateLimit
        ? "Provider is syncing your session"
        : isUpstream
          ? "Your subscription is in use elsewhere"
          : "Couldn't start the stream";
  const message = isCrossProfile
    ? "Another profile was using the only account. Tap Retry — we'll take over and start this channel."
    : isLocal
      ? "Stop the other tab/channel to switch here, or wait a few seconds."
      : isUpstream && isProviderRateLimit
        ? `The IPTV provider limits how fast streams can start. We're pausing requests so the session counter can reset${retryHint}, then auto-retry will pick up.`
        : isUpstream
          ? "The provider permits only one concurrent stream. Stop your other player (phone, TV, etc.) and try again — it can take ~30s for the provider to register the release."
          : (error.message ?? "");

  return (
    <div className="rounded-md border border-amber-700/40 bg-amber-900/20 px-4 py-4 text-sm text-amber-100">
      <div className="font-semibold">{title}</div>
      <p className="mt-1 text-amber-200/90">{message}</p>
      <div className="mt-3 flex flex-wrap gap-2">
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="rounded-md bg-amber-600 px-3 py-1 text-xs font-medium text-white hover:bg-amber-500"
          >
            Retry
          </button>
        )}
        <Link
          to={backHref}
          className="rounded-md border border-amber-700/60 bg-amber-900/40 px-3 py-1 text-xs font-medium text-amber-200 hover:bg-amber-900/60"
        >
          ← Back to channels
        </Link>
      </div>
    </div>
  );
}
