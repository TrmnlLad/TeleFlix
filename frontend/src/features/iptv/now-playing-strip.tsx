import type { ReactNode } from "react";

import { useEpgNow, type LiveChannel } from "@/api/iptv/hooks";
import { stripCategoryPrefix } from "@/lib/category-prefix";
import { logoUrl } from "@/lib/logo-url";

interface NowPlayingStripProps {
  streamId: number;
  channel: LiveChannel | null;
}

export function NowPlayingStrip({ streamId, channel }: NowPlayingStripProps): ReactNode {
  const epg = useEpgNow(streamId);
  const now = epg.data?.data;
  const logo = channel?.stream_icon ? logoUrl(channel.stream_icon) : undefined;
  const channelName = channel ? stripCategoryPrefix(channel.name) : `Channel ${streamId}`;

  let progress = 0;
  let remaining = "";
  if (now) {
    const total = now.stop - now.start;
    const elapsed = Math.max(0, Math.min(total, Math.floor(Date.now() / 1000) - now.start));
    progress = total > 0 ? elapsed / total : 0;
    const minsLeft = Math.max(0, Math.floor((now.stop - Date.now() / 1000) / 60));
    remaining = `${minsLeft}m left`;
  }

  return (
    <div className="flex items-center gap-4 rounded-lg border border-bg-3 bg-bg-1 px-4 py-3">
      {logo ? (
        <img
          src={logo}
          alt=""
          className="h-12 w-12 shrink-0 rounded bg-bg-2 object-contain p-1.5"
        />
      ) : (
        <div className="h-12 w-12 shrink-0 rounded bg-bg-2" />
      )}
      <div className="min-w-0 flex-1">
        <div className="text-xs uppercase tracking-wider text-text-3">{channelName}</div>
        <div className="truncate text-base font-semibold text-text-1">
          {now?.title ?? "No schedule available"}
        </div>
        {now?.description && (
          <div className="truncate text-xs text-text-3">{now.description}</div>
        )}
        {now && (
          <div className="mt-2 flex items-center gap-2">
            <div className="h-1 flex-1 overflow-hidden rounded-full bg-bg-3">
              <div
                className="h-full bg-accent"
                style={{ width: `${progress * 100}%` }}
              />
            </div>
            <div className="text-[11px] tabular-nums text-text-4">{remaining}</div>
          </div>
        )}
      </div>
    </div>
  );
}
