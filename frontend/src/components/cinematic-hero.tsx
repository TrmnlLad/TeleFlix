import type { ReactNode } from "react";
import { Link } from "react-router-dom";

import { cn } from "@/lib/cn";

interface CinematicCta {
  label: string;
  to: string;
  icon?: ReactNode;
}

interface CinematicHeroProps {
  eyebrow?: string;
  title: string;
  description?: string;
  backdropUrl?: string;
  primaryCta: CinematicCta;
  secondaryCta?: CinematicCta;
  variant?: "tall" | "compact";
  /** When true, drop the size classes — parent is expected to control height
   * (used by the home-page carousel which stacks multiple heroes). */
  fillParent?: boolean;
}

export function CinematicHero({
  eyebrow,
  title,
  description,
  backdropUrl,
  primaryCta,
  secondaryCta,
  variant = "tall",
  fillParent = false,
}: CinematicHeroProps): ReactNode {
  return (
    <section
      className={cn(
        "relative isolate overflow-hidden bg-bg-1",
        fillParent
          ? "h-full"
          : variant === "tall"
            ? "h-[75vh] min-h-[520px] max-h-[860px]"
            : "h-[48vh] min-h-[360px] max-h-[640px]",
      )}
    >
      {backdropUrl && (
        <img
          src={backdropUrl}
          alt=""
          aria-hidden
          className="absolute inset-0 h-full w-full object-cover object-[center_25%]"
        />
      )}
      <div className="absolute inset-0 bg-gradient-to-t from-bg via-bg/80 to-bg/30" />
      <div className="absolute inset-0 bg-gradient-to-r from-bg/95 via-bg/60 to-transparent" />
      <div className="relative z-10 mx-auto flex h-full max-w-7xl flex-col justify-end pb-[6vh] safe-px-4 md:safe-px-6">
        {eyebrow && (
          <div className="mb-2 text-xs font-semibold uppercase tracking-[0.2em] text-accent">
            {eyebrow}
          </div>
        )}
        <h1 className="font-display text-4xl leading-[0.9] text-white drop-shadow-2xl sm:text-6xl md:text-8xl lg:text-[7rem]">
          {title}
        </h1>
        {description && (
          <p className="mt-3 line-clamp-2 max-w-xl text-sm text-text-3 sm:line-clamp-3 md:text-base">
            {description}
          </p>
        )}
        <div className="mt-4 flex flex-wrap gap-2 sm:mt-6 sm:gap-3">
          <Link
            to={primaryCta.to}
            className="inline-flex items-center gap-2 rounded-md bg-accent px-6 py-2.5 text-sm font-semibold text-white transition hover:bg-accent-hover"
          >
            {primaryCta.icon}
            {primaryCta.label}
          </Link>
          {secondaryCta && (
            <Link
              to={secondaryCta.to}
              className="inline-flex items-center gap-2 rounded-md border border-white/30 bg-white/10 px-6 py-2.5 text-sm font-semibold text-white transition hover:bg-white/20"
            >
              {secondaryCta.icon}
              {secondaryCta.label}
            </Link>
          )}
        </div>
      </div>
    </section>
  );
}
