// Provider iframe (doodstream, streamwish, ...) with working fullscreen.
//
// `allow` uses `*` origin lists on purpose. A bare `allow="fullscreen"` means
// `fullscreen 'src'`: only the origin of the src URL. Providers redirect
// (doodstream.com/e/x lands on my3cloud.com), so the document that actually
// loads was denied fullscreen and the provider's own button showed greyed out.
// `allow` overrides `allowFullScreen` when both are present, which is why
// allowFullScreen alone did not help.
//
// The app-level button covers browsers where an iframe can't go fullscreen
// itself (iPhone Safari only fullscreens <video> elements): it fullscreens the
// wrapper when the Fullscreen API exists, else fills the viewport with CSS.
//
// No `sandbox`: providers (doodstream especially) refuse playback when they
// detect one. referrerpolicy=unsafe-url sends our app's URL as Referer;
// providers reject an empty Referer.

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

import { cn } from "@/lib/cn";

type FsElement = HTMLElement & { webkitRequestFullscreen?: () => Promise<void> | void };
type FsDocument = Document & {
  webkitFullscreenElement?: Element | null;
  webkitExitFullscreen?: () => Promise<void> | void;
};

function fullscreenElement(): Element | null {
  const d = document as FsDocument;
  return d.fullscreenElement ?? d.webkitFullscreenElement ?? null;
}

export function EmbedFrame({ src, title }: { src: string; title: string }): ReactNode {
  const wrapRef = useRef<HTMLDivElement>(null);
  const [nativeFs, setNativeFs] = useState(false);
  const [cssFs, setCssFs] = useState(false);

  useEffect(() => {
    const onChange = () => setNativeFs(fullscreenElement() === wrapRef.current);
    document.addEventListener("fullscreenchange", onChange);
    document.addEventListener("webkitfullscreenchange", onChange);
    return () => {
      document.removeEventListener("fullscreenchange", onChange);
      document.removeEventListener("webkitfullscreenchange", onChange);
    };
  }, []);

  useEffect(() => {
    if (!cssFs) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setCssFs(false);
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = prevOverflow;
      window.removeEventListener("keydown", onKey);
    };
  }, [cssFs]);

  const toggle = useCallback(async () => {
    const el = wrapRef.current as FsElement | null;
    if (!el) return;
    if (cssFs) return setCssFs(false);
    if (fullscreenElement()) {
      const d = document as FsDocument;
      await (d.exitFullscreen?.() ?? d.webkitExitFullscreen?.());
      return;
    }
    try {
      if (el.requestFullscreen) return await el.requestFullscreen();
      if (el.webkitRequestFullscreen) return await el.webkitRequestFullscreen();
    } catch {
      // Refused (e.g. iPhone): fall through to the CSS version.
    }
    setCssFs(true);
  }, [cssFs]);

  const full = nativeFs || cssFs;
  return (
    <div className="space-y-2">
      <div
        ref={wrapRef}
        className={cn(
          "relative w-full overflow-hidden bg-black",
          cssFs ? "fixed inset-0 z-50" : "rounded-lg",
          full ? "h-full" : "aspect-video",
        )}
      >
        <iframe
          key={src}
          src={src}
          title={title}
          className="h-full w-full"
          allow="autoplay *; fullscreen *; picture-in-picture *; encrypted-media *"
          allowFullScreen
          referrerPolicy="unsafe-url"
        />
        {full && (
          <button
            type="button"
            onClick={() => void toggle()}
            className="absolute right-3 top-3 rounded-md bg-black/70 px-3 py-1.5 text-xs font-medium text-white"
          >
            Salir de pantalla completa
          </button>
        )}
      </div>
      {!full && (
        <div className="flex justify-end">
          <button
            type="button"
            onClick={() => void toggle()}
            className="rounded-md bg-bg-2 px-3 py-1 text-xs font-medium text-text-3 transition hover:bg-bg-3 hover:text-text-1"
          >
            Pantalla completa
          </button>
        </div>
      )}
    </div>
  );
}
