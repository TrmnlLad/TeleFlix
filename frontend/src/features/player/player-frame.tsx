import { useEffect, useRef, useState } from "react";
import { ArrowsPointingInIcon, ArrowsPointingOutIcon } from "@heroicons/react/24/solid";

import { PlayerFallback } from "./player-fallback";
import { PlayerSkeleton } from "./player-skeleton";

const LOAD_TIMEOUT_MS = 8_000;

interface Props {
  streamUrl: string;
  title: string;
}

type Status = "loading" | "ready" | "unavailable";

export function PlayerFrame({ streamUrl, title }: Props) {
  const [status, setStatus] = useState<Status>("loading");
  const [nonce, setNonce] = useState(0);
  const stageRef = useRef<HTMLDivElement>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);

  useEffect(() => {
    const sync = () => setIsFullscreen(document.fullscreenElement === stageRef.current);
    document.addEventListener("fullscreenchange", sync);
    return () => document.removeEventListener("fullscreenchange", sync);
  }, []);

  // Our own fullscreen control. VidFast's in-player button can no-op in some
  // desktop browsers, and we can't fix code inside a cross-origin frame — but
  // we CAN fullscreen our same-origin stage, and the iframe (h-full w-full)
  // fills it. Exits whatever is fullscreen, including VidFast's own mode.
  const toggleFullscreen = () => {
    const stage = stageRef.current as
      | (HTMLDivElement & { webkitRequestFullscreen?: () => void })
      | null;
    if (!stage) return;
    if (document.fullscreenElement) {
      void document.exitFullscreen().catch(() => undefined);
    } else if (stage.requestFullscreen) {
      void stage.requestFullscreen().catch(() => undefined);
    } else {
      stage.webkitRequestFullscreen?.();
    }
  };

  useEffect(() => {
    if (status !== "loading") return;
    const t = window.setTimeout(() => setStatus("unavailable"), LOAD_TIMEOUT_MS);
    return () => window.clearTimeout(t);
  }, [status, nonce]);

  if (status === "unavailable") {
    return (
      <PlayerFallback
        onRetry={() => {
          setNonce((n) => n + 1);
          setStatus("loading");
        }}
        streamUrl={streamUrl}
      />
    );
  }

  return (
    <div className="relative w-full overflow-hidden rounded-lg bg-black">
      <div ref={stageRef} className="relative aspect-video bg-black">
        {/*
          Loading veil sits UNDER the iframe (z-1) with pointer-events-none so
          it never steals clicks once the embed is visible. A prior version
          stacked an opaque absolute inset-0 layer above the iframe in some
          browsers — VidFast controls looked live but every tap was a no-op.
        */}
        {status === "loading" && (
          <div className="pointer-events-none absolute inset-0 z-[1]">
            <PlayerSkeleton />
          </div>
        )}
        {/*
          No `sandbox` attribute: VidFast.pro detects iframe sandboxing at
          runtime and refuses to play ("Please disable sandbox."). No
          `_cb=` query param — remount via React key only; extra query keys
          have broken provider routers before.

          Every feature in `allow` needs an explicit `*` allowlist. A bare
          feature name defaults to 'src' — the origin of the src ATTRIBUTE —
          and VidFast 301s across domains (vidfast.pro → vidfast.vc), so the
          loaded document stops matching 'src' and the browser revokes
          fullscreen inside the frame (the player's own button no-ops).
          `allowFullScreen` alone can't save it: the legacy attribute is
          ignored by spec whenever `allow` declares fullscreen. Keep both —
          the legacy attribute still covers older Safari.
        */}
        <iframe
          key={`${streamUrl}:${nonce}`}
          title={`Player — ${title}`}
          src={streamUrl}
          onLoad={() => setStatus("ready")}
          allow="autoplay *; fullscreen *; picture-in-picture *; encrypted-media *"
          allowFullScreen
          referrerPolicy="no-referrer"
          className="relative z-[2] h-full w-full border-0"
        />
        {/*
          Sits on top of VidFast's own fullscreen icon (bottom-right of their
          control bar) so the user hits ours instead. Lives inside the stage so
          it stays visible — and works as the exit button — while fullscreen.
        */}
        <button
          type="button"
          onClick={toggleFullscreen}
          aria-label={isFullscreen ? "Exit fullscreen" : "Fullscreen"}
          title={isFullscreen ? "Exit fullscreen" : "Fullscreen"}
          className="absolute bottom-[26px] right-[40px] z-[3] flex h-12 w-12 items-center justify-center rounded-full bg-black/70 text-white shadow-lg ring-1 ring-white/20 transition hover:scale-105 hover:bg-black/90 focus:outline-none focus-visible:ring-2 focus-visible:ring-white"
        >
          {isFullscreen ? (
            <ArrowsPointingInIcon className="h-6 w-6" />
          ) : (
            <ArrowsPointingOutIcon className="h-6 w-6" />
          )}
        </button>
      </div>
    </div>
  );
}
