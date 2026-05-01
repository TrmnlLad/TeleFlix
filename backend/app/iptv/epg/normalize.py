"""Bare-name normalization shared by parser + matcher (§5.6.2).

Strips provider prefix (`MXC|`, `LAT|`, `ES|`, etc.), trailing quality suffix
(`HD`, `FHD`, `UHD`, `SD`, `+1`, `HEVC`, `RAW`, `VIP`, `PPV`, ...), and invisible
glyph noise. Result is uppercase, single-spaced, suitable as a join key against
imported XMLTV `<display-name>` aliases.

Validated against epg42.xml in 2026-04-27 smoketest: 22.9% raw match on 2,004
LATAM/ES channels, 65-100% on per-country LATAM cores.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

PREFIX_RE = re.compile(r"^[A-Z]{1,5}[:|]\s*")
QUALITY_RE = re.compile(
    r"\s*(?:HD|FHD|UHD|4K|SD|\+\d|HEVC|H265|HQ|RAW|VIP|PPV)+\s*$",
    re.IGNORECASE,
)
WS_RE = re.compile(r"\s+")
INVISIBLE_RE = re.compile(r"[­​‌‍]")


def bare_normalize(name: str) -> str:
    """Strip provider prefix + quality suffix + zero-width chars; uppercase."""
    if not name:
        return ""
    s = INVISIBLE_RE.sub("", name).strip().upper()
    s = PREFIX_RE.sub("", s)
    s = QUALITY_RE.sub("", s).strip()
    s = WS_RE.sub(" ", s)
    return s


def parse_xmltv_time(s: str) -> int | None:
    """Parse 'YYYYMMDDHHmmss [+-]ZZZZ' or 'YYYYMMDDHHmmss' → unix epoch UTC.

    Returns None on malformed input (caller drops the row).
    """
    if not s:
        return None
    s = s.strip()
    try:
        if len(s) >= 20 and s[14] in (" ", "+", "-"):
            dt = datetime.strptime(s[:14], "%Y%m%d%H%M%S")
            offset_str = s[15:].replace(" ", "")
            sign = 1 if s[14] in (" ", "+") else -1
            offset_min = 0
            if len(offset_str) >= 4:
                hh = int(offset_str[:2])
                mm = int(offset_str[2:4])
                offset_min = sign * (hh * 60 + mm)
            ts = dt.replace(tzinfo=UTC).timestamp() - offset_min * 60
            return int(ts)
        # offset-less form — assume UTC
        dt = datetime.strptime(s[:14], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        return int(dt.timestamp())
    except (ValueError, IndexError):
        return None
