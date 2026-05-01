import type { ReactNode } from "react";

import { cn } from "@/lib/cn";

interface QualityBadgeProps {
  label: "1080p" | "4K" | "HD";
  className?: string;
}

export function QualityBadge({ label, className }: QualityBadgeProps): ReactNode {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded bg-black/70 px-1.5 py-0.5 text-[10px] font-medium text-white backdrop-blur-sm",
        className,
      )}
    >
      {label}
    </span>
  );
}
