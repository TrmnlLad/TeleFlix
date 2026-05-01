import { useEffect, useState, type ReactNode } from "react";

import {
  useEpgNow,
  type ChannelProbeStatus,
  type LiveChannel,
} from "@/api/iptv/hooks";
import { stripCategoryPrefix } from "@/lib/category-prefix";
import {
  getCachedStatus,
  subscribe,
  type ChannelStatus,
} from "@/lib/channel-status-cache";
import { cn } from "@/lib/cn";
import { logoUrl } from "@/lib/logo-url";

interface ChannelRailRowProps {
  channel: LiveChannel;
  active?: boolean;
  /** From `useChannelStatuses` — slot-free 302-only probe of the upstream auth
   * host. ``"loading"`` while the batch is in flight. */
  proberStatus: ChannelProbeStatus | "loading";
  onSelect: (channel: LiveChannel) => void;
}

type RowStatus = "live" | "offline" | "unknown" | "loading";

export function ChannelRailRow({
  channel,
  active = false,
  proberStatus,
  onSelect,
}: ChannelRailRowProps): ReactNode {
  const epg = useEpgNow(channel.stream_id);
  const now = epg.data?.data?.title;
  const logo = logoUrl(channel.stream_icon);
  const name = stripCategoryPrefix(channel.name);
  const initials = nameInitials(name);
  const [imgFailed, setImgFailed] = useState(false);
  const showLogo = logo && !imgFailed;

  // Subscribe to "marked offline" events so a click-failure on this channel in
  // another row instance updates this one too without a refetch.
  const [cached, setCached] = useState<ChannelStatus>(() =>
    getCachedStatus(channel.stream_id),
  );
  useEffect(() => {
    setCached(getCachedStatus(channel.stream_id));
    return subscribe(channel.stream_id, setCached);
  }, [channel.stream_id]);

  // Priority:
  //   1. Click-failure memory ("down" — sticky 5 min) → offline
  //   2. Prober ("live" / "down" / "unknown")
  //   3. EPG presence as a tiebreaker when prober says "unknown"
  const status: RowStatus =
    cached === "down"
      ? "offline"
      : proberStatus === "loading"
        ? "loading"
        : proberStatus === "down"
          ? "offline"
          : proberStatus === "live"
            ? "live"
            : now
              ? "live"
              : "unknown";

  const disabled = status === "offline";

  return (
    <button
      type="button"
      disabled={disabled}
      onClick={() => onSelect(channel)}
      className={cn(
        "relative flex w-full items-center gap-3 py-2.5 text-left transition safe-px-3",
        active
          ? "bg-accent/10 text-text-1 before:absolute before:left-0 before:top-0 before:h-full before:w-[3px] before:bg-accent before:content-['']"
          : "text-text-2 hover:bg-bg-2 hover:text-text-1",
        disabled && "cursor-not-allowed opacity-50 hover:bg-transparent hover:text-text-2",
      )}
    >
      {showLogo ? (
        <img
          src={logo}
          alt=""
          onError={() => setImgFailed(true)}
          className="h-11 w-11 shrink-0 rounded bg-bg-2 object-contain p-1.5"
        />
      ) : (
        <div className="flex h-11 w-11 shrink-0 items-center justify-center rounded bg-accent/15 text-[11px] font-bold uppercase tracking-wider text-accent">
          {initials}
        </div>
      )}
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <div className="truncate text-sm font-medium">{name}</div>
          <StatusPill status={status} now={now} />
        </div>
        {now && <div className="truncate text-xs text-text-3">Now: {now}</div>}
      </div>
    </button>
  );
}

function StatusPill({
  status,
  now,
}: {
  status: RowStatus;
  now: string | undefined;
}): ReactNode {
  const config = {
    live: {
      cls: "bg-emerald-500/15 text-emerald-400",
      label: "LIVE",
      title: now ? `On now: ${now}` : "Channel is reachable.",
    },
    offline: {
      cls: "bg-rose-500/15 text-rose-400",
      label: "OFF",
      title:
        "Provider is serving the placeholder feed for this channel — won't stream right now.",
    },
    unknown: {
      cls: "bg-amber-500/15 text-amber-400",
      label: "?",
      title: "Couldn't reach the auth host for this channel — try anyway.",
    },
    loading: {
      cls: "bg-text-4/10 text-text-4 animate-pulse",
      label: "·",
      title: "Checking availability…",
    },
  }[status];
  return (
    <span
      title={config.title}
      className={cn(
        "shrink-0 rounded px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wider",
        config.cls,
      )}
    >
      {config.label}
    </span>
  );
}

function nameInitials(name: string): string {
  const cleaned = name.trim().replace(/[^A-Za-z0-9 ]+/g, "");
  if (!cleaned) return "?";
  const parts = cleaned.split(/\s+/).filter(Boolean);
  if (parts.length === 0) return "?";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return (parts[0][0] + parts[1][0]).toUpperCase();
}
