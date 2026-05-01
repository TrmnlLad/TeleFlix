// Profile avatar palette (Bigplans4 §3.3). Single source of truth for the
// hex values is this module on the frontend; the backend mirrors the
// names in `app/profiles/schemas.py::AvatarColor` (Literal type) and
// validates user input against that enum. Any time you add a swatch
// here, add the matching name to the backend Literal in the SAME PR.
//
// Hex values are tuned for the dark-bg TV viewing distance — saturated
// enough to be unambiguous on a 720p couch screen, but not eye-searing.

import type { components } from "@/api/teleflix/schema";

// Pydantic Literal types are inlined by openapi-typescript rather than
// emitted as named schemas, so we read the union off the ProfileResponse
// shape (single source of truth — backend Literal stays authoritative).
export type AvatarColorName = NonNullable<
  components["schemas"]["ProfileResponse"]["avatar_color"]
>;

export const AVATAR_COLORS: { name: AvatarColorName; hex: string; label: string }[] = [
  { name: "red", hex: "#e50914", label: "Red" },
  { name: "orange", hex: "#f97316", label: "Orange" },
  { name: "amber", hex: "#f59e0b", label: "Amber" },
  { name: "emerald", hex: "#10b981", label: "Green" },
  { name: "cyan", hex: "#06b6d4", label: "Cyan" },
  { name: "blue", hex: "#3b82f6", label: "Blue" },
  { name: "violet", hex: "#8b5cf6", label: "Violet" },
  { name: "rose", hex: "#f43f5e", label: "Pink" },
];

export function colorHex(name: AvatarColorName | null | undefined): string {
  if (!name) return "#6b7280"; // gray-500 fallback (orphaned profile sentinel)
  return AVATAR_COLORS.find((c) => c.name === name)?.hex ?? "#6b7280";
}
