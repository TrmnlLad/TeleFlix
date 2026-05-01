import type { ReactNode } from "react";

import { useEpgNowNext, type EpgProgram } from "@/api/iptv/hooks";
import { RowCarousel } from "@/components/row-carousel";

interface UpNextRowProps {
  streamId: number;
}

export function UpNextRow({ streamId }: UpNextRowProps): ReactNode {
  const epg = useEpgNowNext(streamId, 8);
  const programs = epg.data?.data ?? [];
  if (programs.length === 0) return null;
  return (
    <RowCarousel<EpgProgram>
      title="Up next on this channel"
      items={programs.slice(1)}
      keyOf={(p) => `${p.channel_id}-${p.start}`}
      renderCard={(p) => <ScheduleCard p={p} />}
    />
  );
}

function ScheduleCard({ p }: { p: EpgProgram }) {
  const start = new Date(p.start * 1000).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
  return (
    <div className="w-56 shrink-0 rounded-lg border border-bg-3 bg-bg-1 p-3">
      <div className="text-[11px] font-semibold uppercase tracking-wider text-accent">
        {start}
      </div>
      <div className="mt-1 line-clamp-2 text-sm font-semibold text-text-1">{p.title}</div>
      {p.category && (
        <div className="mt-1 line-clamp-1 text-xs text-text-3">{p.category}</div>
      )}
    </div>
  );
}
