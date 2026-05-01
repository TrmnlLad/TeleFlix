import { Link } from "react-router-dom";
import { useRecentSearches } from "@/stores/recent-searches";

export function RecentSearches() {
  const recent = useRecentSearches((s) => s.recent);
  const clear = useRecentSearches((s) => s.clear);

  if (recent.length === 0) return null;

  return (
    <div className="mt-8 flex flex-col items-center gap-2">
      <div className="text-xs uppercase tracking-wider text-text-4">Recent</div>
      <div className="flex flex-wrap items-center justify-center gap-2">
        {recent.map((q) => (
          <Link
            key={q}
            to={`/?q=${encodeURIComponent(q)}`}
            className="rounded-full border border-bg-3 bg-bg-1 px-3 py-1 text-sm text-text-1 transition hover:border-accent"
          >
            {q}
          </Link>
        ))}
        <button
          onClick={clear}
          className="text-xs text-text-4 underline hover:text-text-2"
        >
          clear
        </button>
      </div>
    </div>
  );
}
