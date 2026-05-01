// Category-name prefix parser (§6.5).
//
// Empirically, the provider names categories like:
//   "LAT| MEXICO" / "ES| TDT ESPAÑA VIP" / "US| ENTERTAINMENT" / "MXC| ADULT SWIM"
// First token before the pipe (or colon) is the country/region code.
// Used by the sidebar to bucket 796 categories into manageable filters.

export interface CategoryPrefix {
  raw: string;          // original prefix (e.g. "LAT", "MXC", "ES")
  country: string;      // ISO-like 2-letter where possible ("MX", "AR", "ES")
  region: "LATAM" | "EU" | "EN" | "OTHER";
  label: string;        // human-friendly ("Mexico", "Spain", "United States")
}

const PREFIX_TABLE: Record<string, Omit<CategoryPrefix, "raw">> = {
  // LATAM bucket — LATAM-focused provider, dominant set.
  LAT: { country: "—", region: "LATAM", label: "Latin America" },
  MXC: { country: "MX", region: "LATAM", label: "Mexico" },
  MEX: { country: "MX", region: "LATAM", label: "Mexico" },
  ARG: { country: "AR", region: "LATAM", label: "Argentina" },
  CHL: { country: "CL", region: "LATAM", label: "Chile" },
  COL: { country: "CO", region: "LATAM", label: "Colombia" },
  CO: { country: "CO", region: "LATAM", label: "Colombia" },
  PR: { country: "PE", region: "LATAM", label: "Peru" },
  RC: { country: "EC", region: "LATAM", label: "Ecuador" },
  VE: { country: "VE", region: "LATAM", label: "Venezuela" },
  HN: { country: "HN", region: "LATAM", label: "Honduras" },
  CR: { country: "CR", region: "LATAM", label: "Costa Rica" },
  UY: { country: "UY", region: "LATAM", label: "Uruguay" },
  RD: { country: "DO", region: "LATAM", label: "Dominican Republic" },
  NIC: { country: "NI", region: "LATAM", label: "Nicaragua" },
  LSV: { country: "SV", region: "LATAM", label: "El Salvador" },
  PLY: { country: "—", region: "LATAM", label: "Pluto" },
  PLAY: { country: "—", region: "LATAM", label: "Pluto" },
  // Spain
  ES: { country: "ES", region: "EU", label: "Spain" },
  // English-language buckets (smaller share for our LATAM focus).
  US: { country: "US", region: "EN", label: "United States" },
  UK: { country: "GB", region: "EN", label: "United Kingdom" },
  EN: { country: "—", region: "EN", label: "English" },
  CA: { country: "CA", region: "EN", label: "Canada" },
  // EU misc — only a few categories per provider.
  FR: { country: "FR", region: "EU", label: "France" },
  IT: { country: "IT", region: "EU", label: "Italy" },
  DE: { country: "DE", region: "EU", label: "Germany" },
  PT: { country: "PT", region: "EU", label: "Portugal" },
  NL: { country: "NL", region: "EU", label: "Netherlands" },
  BR: { country: "BR", region: "LATAM", label: "Brazil" },
};

const PREFIX_RE = /^([A-Z]{1,5})\s*[:|]\s*/;

export function parseCategoryPrefix(name: string): CategoryPrefix | null {
  const m = PREFIX_RE.exec(name.trim().toUpperCase());
  if (!m) return null;
  const raw = m[1];
  const entry = PREFIX_TABLE[raw];
  if (!entry) return { raw, country: "—", region: "OTHER", label: raw };
  return { raw, ...entry };
}

export function stripCategoryPrefix(name: string): string {
  return name.replace(PREFIX_RE, "").trim() || name.trim();
}
