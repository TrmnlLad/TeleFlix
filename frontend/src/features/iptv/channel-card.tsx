// Per-channel card — logo (proxied) + name + status dot. Click navigates to
// /live/watch/{stream_id}. "Now: Title" overlay is conditional on the EPG hook
// returning data, which only happens post-v3.

import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { cn } from "@/lib/cn";
import { logoUrl } from "@/lib/logo-url";
import {
  type ChannelStatus,
  getCachedStatus,
  probeIfStale,
  subscribe,
} from "@/lib/channel-status-cache";
import { useEpgNow, type LiveChannel } from "@/api/iptv/hooks";
import { stripCategoryPrefix } from "@/lib/category-prefix";

interface ChannelCardProps {
  channel: LiveChannel;
  /** When false, the EPG "Now:" lookup is skipped — useful in tight rows where
   * we don't want N extra fetches per render. Defaults to true. */
  showEpg?: boolean;
}

export function ChannelCard({ channel, showEpg = true }: ChannelCardProps): ReactNode {
  const [status, setStatus] = useState<ChannelStatus>(() => getCachedStatus(channel.stream_id));

  useEffect(() => {
    const unsub = subscribe(channel.stream_id, setStatus);
    probeIfStale(channel.stream_id);
    return unsub;
  }, [channel.stream_id]);

  // EPG "Now: Title" overlay. Hook is gated on showEpg via streamId=null pattern
  // so we don't N+1 fetch on every grid mount where the caller opts out.
  const epg = useEpgNow(showEpg ? channel.stream_id : null);
  const nowTitle = epg.data?.data?.title;

  const logo = logoUrl(channel.stream_icon);
  const name = stripCategoryPrefix(channel.name);

  return (
    <Link
      to={`/live/watch/${channel.stream_id}`}
      // Pass the channel through navigation state so the watch page can write
      // a real recents entry (name + icon + category) instead of placeholders.
      state={{ channel }}
      className="group card-zoom block w-36 shrink-0 rounded-lg sm:w-44 lg:w-52"
      data-testid="iptv-channel-card"
    >
      <div className="relative aspect-video overflow-hidden rounded-lg border border-gray-800 bg-gray-900 transition group-hover:border-gray-600 group-hover:shadow-lg">
        {logo ? (
          <img
            src={logo}
            alt=""
            loading="lazy"
            decoding="async"
            className="absolute inset-0 h-full w-full object-contain p-3"
          />
        ) : (
          <div className="absolute inset-0 flex items-center justify-center text-xs text-gray-500">
            {name}
          </div>
        )}
        {status !== "unknown" && (
          <div className="absolute right-2 top-2">
            <StatusDot status={status} />
          </div>
        )}
        {nowTitle && (
          <div className="absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/85 via-black/40 to-transparent px-2 py-1.5 text-[11px] text-white">
            <span className="font-semibold">Now:</span> {nowTitle}
          </div>
        )}
      </div>
      <div className="mt-1.5 truncate text-sm text-gray-300 group-hover:text-white">{name}</div>
    </Link>
  );
}

function StatusDot({ status }: { status: ChannelStatus }): ReactNode {
  const cls = cn(
    "h-2.5 w-2.5 rounded-full ring-2 ring-black/40",
    status === "live" && "bg-emerald-500",
    status === "down" && "bg-rose-500",
    status === "unknown" && "bg-gray-600",
  );
  const title =
    status === "live" ? "Channel reachable"
    : status === "down" ? "Channel unreachable"
    : "Checking…";
  return <span className={cls} title={title} aria-label={title} />;
}
