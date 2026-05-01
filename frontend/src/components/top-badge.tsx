import type { ReactNode } from "react";

import { cn } from "@/lib/cn";

interface TopBadgeProps {
  label: "TOP" | "TRENDING" | "NEW";
  className?: string;
}

export function TopBadge({ label, className }: TopBadgeProps): ReactNode {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded bg-accent px-1.5 py-0.5 text-[10px] font-bold uppercase tracking-wider text-white",
        className,
      )}
    >
      {label}
    </span>
  );
}
