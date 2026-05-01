import { useEffect, useRef, useState } from "react";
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
  const iframeRef = useRef<HTMLIFrameElement | null>(null);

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

  const cacheBustedUrl = `${streamUrl}${streamUrl.includes("?") ? "&" : "?"}_cb=${nonce}`;

  return (
    <div className="relative w-full overflow-hidden bg-black" style={{ aspectRatio: "16 / 9" }}>
      {status === "loading" && <PlayerSkeleton />}
      {/*
        No `sandbox` attribute: VidFast.pro detects iframe sandboxing at runtime and refuses
        to play, displaying "Please disable sandbox." Cross-origin SOP still prevents the
        embedded page from reading our DOM/cookies/storage. `referrerPolicy="no-referrer"`
        avoids leaking our URLs to their access logs. This matches the pattern every
        comparable embed-based site (Cineby, Stremio web, Movie-Web) ships with.

        D-pad UX: see frontend/src/lib/cursor-mode.ts and the <VirtualCursor> component
        mounted by routes/watch-page.tsx — on native (Capacitor APK), the watch page
        switches to a virtual-cursor mode that lets the user move a dot with the D-pad
        and click anything visible on screen, including iframe-internal controls.
      */}
      <iframe
        key={nonce}
        ref={iframeRef}
        title={`Player — ${title}`}
        src={cacheBustedUrl}
        onLoad={() => setStatus("ready")}
        allow="autoplay; fullscreen; picture-in-picture; encrypted-media"
        referrerPolicy="no-referrer"
        className="absolute inset-0 h-full w-full border-0"
      />
    </div>
  );
}
