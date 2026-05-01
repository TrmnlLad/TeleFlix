// Home-page Featured Live row (§6.6.2.B).
// Backend curates a small set; frontend merges with localStorage recents.
// If there's no IPTV feature mount or both sources are empty → renders null.

import { useMemo, type ReactNode } from "react";
import { useFeaturedLive, type LiveChannel } from "@/api/iptv/hooks";
import { useIptvRecents, type IptvRecentEntry } from "@/stores/iptv-recents";
import { RowCarousel } from "@/components/row-carousel";
import { ChannelCard } from "./channel-card";

const ROW_LIMIT = 12;

interface FeaturedLiveRowProps {
  onSeeAllHref?: string;
}

export function FeaturedLiveRow({
  onSeeAllHref = "/live",
}: FeaturedLiveRowProps): ReactNode {
  const { data: curated, error } = useFeaturedLive(ROW_LIMIT);
  const recents = useIptvRecents((s) => s.recent);

  const items = useMemo<LiveChannel[]>(() => {
    const recentChannels: LiveChannel[] = recents.map(recentToChannel);
    const seen = new Set(recentChannels.map((c) => c.stream_id));
    const remaining = (curated ?? []).filter((c) => !seen.has(c.stream_id));
    return [...recentChannels, ...remaining].slice(0, ROW_LIMIT);
  }, [recents, curated]);

  // No IPTV feature reachable + no recents → silently hide.
  if (error && recents.length === 0) return null;
  if (items.length === 0) return null;

  return (
    <RowCarousel<LiveChannel>
      title="Live TV"
      items={items}
      keyOf={(c) => c.stream_id}
      onSeeAllHref={onSeeAllHref}
      renderCard={(c) => <ChannelCard channel={c} />}
    />
  );
}

function recentToChannel(r: IptvRecentEntry): LiveChannel {
  return {
    stream_id: r.streamId,
    num: 0,
    name: r.name,
    stream_type: "live",
    stream_icon: r.streamIcon,
    epg_channel_id: null,
    category_id: r.categoryId,
    category_ids: [],
    is_adult: 0,
    tv_archive: 0,
    tv_archive_duration: 0,
    custom_sid: null,
    added: null,
    direct_source: "",
  };
}
