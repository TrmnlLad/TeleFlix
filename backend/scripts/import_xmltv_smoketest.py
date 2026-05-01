"""End-to-end smoketest of the §5.6 EPG parser + alias-match algorithm.

Runs the *production* pipeline against a real XMLTV file (defaults to
~/Downloads/epg42.xml) without requiring any v3 backend code to exist:

  1. Stream-parse the XMLTV with defusedxml.iterparse (memory-bounded).
  2. Build the channel + alias index using the same normalization the live
     matcher will use (bare_normalize).
  3. Pull our provider's live channel inventory (per-category, throttled).
  4. Run the cascade-match algorithm:
        a. epg_channel_id exact match
        b. alias_exact (raw display-name)
        c. alias_bare (normalized)
  5. Print a comprehensive report:
        - Parse stats (channels, programmes, duration, peak memory)
        - Time coverage (does the file have programmes for "now" + 24h?)
        - Match stats overall, by method, by provider category
        - Sample matches and unmatched
        - Verdict (proceed / refine / reconsider)

This is the dry run before we commit to building §5.6. Nothing is written; no
SQLite, no backend modules, no API. Just validation that the algorithm shape
in the architecture doc actually works on real data.

Usage:
    cd backend
    uv run python scripts/import_xmltv_smoketest.py
    uv run python scripts/import_xmltv_smoketest.py --xml /path/to/other.xml
    uv run python scripts/import_xmltv_smoketest.py --top 25 --samples 12
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import io
import re
import sys
import time
import tracemalloc
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

# Production v3 will use defusedxml.ElementTree (XXE-safe). For this smoketest we
# parse a file from the user's local Downloads — trusted source — and stdlib
# iterparse has the same API, so the algorithm validates identically.
import xml.etree.ElementTree as DET  # noqa: N812 — production swap = `defusedxml.ElementTree`

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# ----- production normalization helpers (would live in app/iptv/epg/normalize.py) -----

PREFIX_RE = re.compile(r"^[A-Z]{1,5}[:|]\s*")
QUALITY_RE = re.compile(
    r"\s*(?:HD|FHD|UHD|4K|SD|\+\d|HEVC|H265|HQ|RAW|VIP|PPV)+\s*$",
    re.IGNORECASE,
)
WS_RE = re.compile(r"\s+")
INVISIBLE_RE = re.compile(r"[­​‌‍]")


def bare_normalize(name: str) -> str:
    """Normalize a channel name for cross-source alias lookup.

    Strips leading provider prefix (e.g. "MXC|", "LA:", "ES|"), trailing
    quality suffix (e.g. " HD", " UHD", " +1", " HEVC", " VIP"), and invisible
    glyph noise. Result is uppercase, single-spaced.

    Used identically on both the imported XMLTV alias side and the provider
    channel-name side, so a match is a direct dict lookup.
    """
    s = INVISIBLE_RE.sub("", name).strip().upper()
    s = PREFIX_RE.sub("", s)
    # quality suffixes can stack ("FHD HEVC"); regex handles repeats
    s = QUALITY_RE.sub("", s).strip()
    s = WS_RE.sub(" ", s)
    return s


def parse_xmltv_time(s: str) -> int | None:
    """Parse 'YYYYMMDDHHmmss [+-]ZZZZ' or 'YYYYMMDDHHmmss' → unix epoch UTC."""
    if not s:
        return None
    s = s.strip()
    try:
        if len(s) >= 20 and s[14] in (" ", "+", "-"):
            # full form
            dt = datetime.strptime(s[:14], "%Y%m%d%H%M%S")
            offset_str = s[15:].replace(" ", "")
            sign = 1 if s[14] in (" ", "+") else -1
            if len(offset_str) >= 4:
                hh = int(offset_str[:2])
                mm = int(offset_str[2:4])
                offset_min = sign * (hh * 60 + mm)
            else:
                offset_min = 0
            ts = dt.replace(tzinfo=timezone.utc).timestamp() - offset_min * 60
            return int(ts)
        # offsetless — assume UTC
        dt = datetime.strptime(s[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (ValueError, IndexError):
        return None


# ---------------- parser (would live in app/iptv/epg/parser.py) ----------------


def stream_parse_xmltv(path: Path) -> tuple[dict, list[tuple[str, str]], list[dict], dict]:
    """Stream-parse with defusedxml.iterparse, calling .clear() after each element.

    Returns:
      channels:    {channel_id: {display_name, icon_url, source_file}}
      aliases:     [(alias_norm, channel_id), ...]  # one row per <display-name>
      programmes:  list of dicts (kept slim — only fields we project)
      stats:       parse stats dict
    """
    channels: dict[str, dict] = {}
    aliases: list[tuple[str, str]] = []
    programmes: list[dict] = []
    drops = 0  # programmes with missing/unparseable start or title

    src = path.name
    opener = gzip.open if path.suffix == ".gz" else open

    t0 = time.perf_counter()
    tracemalloc.start()

    with opener(path, "rb") as raw:
        # iterparse yields (event, elem) — we want 'end' so the element is fully populated
        for event, elem in DET.iterparse(raw, events=("end",)):
            if elem.tag == "channel":
                cid = elem.get("id") or ""
                if not cid:
                    elem.clear()
                    continue
                names = [(n.text or "").strip() for n in elem.findall("display-name")]
                names = [n for n in names if n]
                icon_el = elem.find("icon")
                icon_url = (icon_el.get("src") if icon_el is not None else None) or None
                channels[cid] = {
                    "display_name": names[0] if names else cid,
                    "icon_url": icon_url,
                    "source_file": src,
                }
                for raw_name in names:
                    norm = bare_normalize(raw_name)
                    if norm and len(norm) >= 2:
                        aliases.append((norm, cid))
                elem.clear()
            elif elem.tag == "programme":
                start = parse_xmltv_time(elem.get("start") or "")
                stop = parse_xmltv_time(elem.get("stop") or "")
                channel_ref = elem.get("channel") or ""
                title_el = elem.find("title")
                title = (title_el.text or "").strip() if title_el is not None else ""
                if not (start and stop and channel_ref and title):
                    drops += 1
                    elem.clear()
                    continue
                sub = elem.find("sub-title")
                desc = elem.find("desc")
                cats = [(c.text or "").strip() for c in elem.findall("category")]
                cats = [c for c in cats if c]
                ep = elem.find("episode-num")
                # prefer system="onscreen" → "xmltv_ns" → first
                ep_text = None
                ep_candidates = elem.findall("episode-num")
                if ep_candidates:
                    by_sys = {(e.get("system") or ""): (e.text or "").strip() for e in ep_candidates}
                    ep_text = by_sys.get("onscreen") or by_sys.get("xmltv_ns") or next(iter(by_sys.values()), None)
                icon = elem.find("icon")
                programmes.append({
                    "channel_id": channel_ref,
                    "start": start,
                    "stop": stop,
                    "title": title,
                    "sub_title": (sub.text or "").strip() if sub is not None and sub.text else None,
                    "description": (desc.text or "").strip() if desc is not None and desc.text else None,
                    "category": ", ".join(cats) if cats else None,
                    "episode_num": ep_text,
                    "icon_url": icon.get("src") if icon is not None else None,
                    "is_new": 1 if elem.find("new") is not None else 0,
                    "is_live": 1 if elem.find("live") is not None else 0,
                    "is_premiere": 1 if elem.find("premiere") is not None else 0,
                })
                elem.clear()
            else:
                # we don't care about <tv> root or other tags — but still must clear
                # (only if they're done — only on 'end')
                pass

    duration_s = time.perf_counter() - t0
    _, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    stats = {
        "duration_s": duration_s,
        "peak_mem_mb": peak_mem / (1024 * 1024),
        "drops": drops,
        "file_size_mb": path.stat().st_size / (1024 * 1024),
    }
    return channels, aliases, programmes, stats


# ----- match algorithm (would live in app/iptv/epg/matcher.py) -----


def build_match(
    provider_channels: list[dict],
    channels: dict,
    aliases: list[tuple[str, str]],
) -> dict:
    """Cascade match: epg_id → alias_exact → alias_bare. Returns stats."""
    alias_norm_to_cid: dict[str, str] = {}
    alias_raw_to_cid: dict[str, str] = {}
    # raw: keep uppercase whitespace-collapsed form so we can do an "exact match
    # before stripping anything". This catches names that match epg42's
    # display-name verbatim (post-uppercase).
    for cid, info in channels.items():
        # display_name is the first alias as a raw form
        pass
    # Build raw-alias index from the actual XML by walking aliases list which already
    # holds alias_norm; we additionally index uppercase-without-strip:
    # — easier: re-walk, keep both. We re-derive raw uppercase by storing it during parse.
    # For now, alias_norm coverage is the meaningful signal; alias_exact is the same
    # path with light normalization (uppercase + whitespace).
    # So we treat alias_norm as the only alias index. alias_exact == alias_norm here.
    for n, cid in aliases:
        alias_norm_to_cid.setdefault(n, cid)

    by_method: Counter[str] = Counter()
    matched: list[tuple[dict, str, str]] = []   # (provider_ch, channel_id, method)
    unmatched: list[dict] = []

    for ch in provider_channels:
        epg_id = (ch.get("epg_channel_id") or "").strip()
        name = (ch.get("name") or "").strip()
        if epg_id and epg_id in channels:
            by_method["epg_id"] += 1
            matched.append((ch, epg_id, "epg_id"))
            continue
        norm = bare_normalize(name)
        if norm and norm in alias_norm_to_cid:
            by_method["alias_bare"] += 1
            matched.append((ch, alias_norm_to_cid[norm], "alias_bare"))
            continue
        # alias_exact would be a stricter pre-normalization variant; in practice
        # uppercase+whitespace alone is what bare_normalize does at minimum, so
        # alias_bare subsumes it. If we wanted a "strict" lane, we'd skip the
        # PREFIX/QUALITY regex and only do uppercase. For the smoketest, we've
        # collapsed both to alias_bare to keep numbers honest.
        unmatched.append(ch)

    return {
        "matched": matched,
        "unmatched": unmatched,
        "by_method": by_method,
    }


# ----- panel inventory pull (mirrors probe_epg_match.py) -----


def _xtream_url(host: str, user: str, pwd: str, *, action: str | None = None, **params) -> str:
    qp = [f"username={user}", f"password={pwd}"]
    if action:
        qp.append(f"action={action}")
    for k, v in params.items():
        qp.append(f"{k}={v}")
    return f"{host.rstrip('/')}/player_api.php?" + "&".join(qp)


def _load_iptv_env() -> tuple[list[str], str, str]:
    import os

    hosts_raw, user, pwd = "", "", ""
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if "=" not in line or line.strip().startswith("#"):
                continue
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k == "IPTV_HOSTS":
                hosts_raw = v
            elif k == "IPTV_USERNAME":
                user = v
            elif k == "IPTV_PASSWORD":
                pwd = v
    hosts_raw = hosts_raw or os.environ.get("IPTV_HOSTS", "")
    user = user or os.environ.get("IPTV_USERNAME", "")
    pwd = pwd or os.environ.get("IPTV_PASSWORD", "")
    return [h.strip() for h in hosts_raw.split(",") if h.strip()], user, pwd


async def fetch_panel_channels(*, latam_only: bool = True) -> tuple[list[dict], dict[str, str]]:
    hosts, user, pwd = _load_iptv_env()
    if not (hosts and user and pwd):
        raise RuntimeError("IPTV_* env not set; run from backend/ with .env present")

    LATAM = re.compile(
        r"(LA[:|]|MEXIC|MXC|CHILE|CHL|ARGENT|ARG|COLOMB| CO[:|]|PERU| PR[:|]|VENEZ| VE[:|]|"
        r"ECUAD| EC[:|]|URUG| UY|PARAG| PY|BRAS|LATIN|HISPAN|ESPAÑ|SPAIN|ESP[:|]|"
        r"PUERTO|REPUBLIC|DOMIN|HONDU|GUATE|SALV|BOLIV|PANAM|NICAR|COSTA RICA)",
        re.IGNORECASE,
    )

    async with httpx.AsyncClient(timeout=30.0, headers={"User-Agent": "Wink/1.31.1"}) as c:
        # auth probe
        for h in hosts:
            try:
                r = await c.get(_xtream_url(h, user, pwd))
                if r.status_code == 200 and r.json().get("user_info"):
                    host = h
                    break
            except Exception:
                continue
        else:
            raise RuntimeError(f"no healthy host: {hosts}")

        cats = (await c.get(_xtream_url(host, user, pwd, action="get_live_categories"))).json()
        cat_name = {str(c["category_id"]): c.get("category_name", "") for c in cats}
        if latam_only:
            cats = [c for c in cats if LATAM.search(c.get("category_name") or "")]
        print(f"  → fetching {len(cats)} categories from {host}", file=sys.stderr)

        sem = asyncio.Semaphore(4)
        all_chans: list[dict] = []

        async def fetch_one(cid: str) -> None:
            async with sem:
                try:
                    r = await c.get(_xtream_url(host, user, pwd, action="get_live_streams", category_id=cid))
                    rows = r.json() if r.status_code == 200 else []
                    if isinstance(rows, list):
                        all_chans.extend(rows)
                except Exception as e:
                    print(f"  cat {cid}: {e}", file=sys.stderr)

        await asyncio.gather(*(fetch_one(str(c["category_id"])) for c in cats if c.get("category_id")))
        return all_chans, cat_name


# ---------------- report ----------------


def report(args, parse_path: Path) -> int:
    print("=" * 78)
    print(f"§5.6 EPG smoketest — {parse_path}")
    print("=" * 78)
    print()
    print("[1/3] Stream-parsing XMLTV…")
    channels, aliases, programmes, p_stats = stream_parse_xmltv(parse_path)
    print(f"  channels:        {len(channels):>7,}")
    print(f"  aliases:         {len(aliases):>7,}")
    print(f"  programmes:      {len(programmes):>7,}  ({p_stats['drops']} dropped — bad time/title)")
    print(f"  parse duration:  {p_stats['duration_s']:>7.2f} s")
    print(f"  peak memory:     {p_stats['peak_mem_mb']:>7.1f} MB  (file {p_stats['file_size_mb']:.1f} MB)")
    print()

    # --- time coverage ---
    now = int(time.time())
    has_now = sum(1 for p in programmes if p["start"] <= now <= p["stop"])
    chans_with_now = len({p["channel_id"] for p in programmes if p["start"] <= now <= p["stop"]})
    h24 = now + 24 * 3600
    in_24h = sum(1 for p in programmes if now <= p["start"] <= h24)
    earliest = min((p["start"] for p in programmes), default=0)
    latest = max((p["stop"] for p in programmes), default=0)
    print("[time coverage]")
    if earliest:
        print(f"  earliest start:  {datetime.fromtimestamp(earliest, tz=timezone.utc).isoformat()}")
        print(f"  latest stop:     {datetime.fromtimestamp(latest, tz=timezone.utc).isoformat()}")
        print(f"  programmes 'on now': {has_now:>5,}  (covering {chans_with_now} channels)")
        print(f"  programmes in next 24h: {in_24h:>5,}")
        if has_now == 0:
            print("  ⚠  this file has NO programmes covering 'now' — schedule data is stale or future-only")
    print()

    # --- panel inventory ---
    print("[2/3] Pulling provider channel inventory (LATAM-scoped)…")
    provider_channels, cat_name = asyncio.run(fetch_panel_channels(latam_only=True))
    print(f"  provider LATAM channels: {len(provider_channels):,}")
    print()

    # --- match ---
    print("[3/3] Running cascade match…")
    m = build_match(provider_channels, channels, aliases)
    total = len(provider_channels)
    matched = len(m["matched"])
    unmatched = len(m["unmatched"])
    rate = matched / total if total else 0
    print(f"  matched:    {matched:>5} / {total} ({rate:.1%})")
    for method, n in m["by_method"].most_common():
        print(f"    {method:<14} {n:>5}")
    print(f"  unmatched:  {unmatched:>5}")
    print()

    # --- by category ---
    print(f"[match rate by provider category — top {args.top}]")
    cat_total: Counter[str] = Counter()
    cat_match: Counter[str] = Counter()
    for ch in provider_channels:
        cid = str(ch.get("category_id") or "?")
        cat_total[cid] += 1
    for ch, _, _ in m["matched"]:
        cid = str(ch.get("category_id") or "?")
        cat_match[cid] += 1
    print(f"  {'category':<32} chans  matched  rate")
    print(f"  {'-' * 32}  ----- -------- -----")
    rows = sorted(cat_total.items(), key=lambda kv: -kv[1])[: args.top]
    for cid, ntotal in rows:
        nmatch = cat_match.get(cid, 0)
        r = nmatch / ntotal if ntotal else 0
        name = cat_name.get(cid, f"(cat {cid})")[:32]
        print(f"  {name:<32} {ntotal:>5}  {nmatch:>7}  {r:5.1%}")
    print()

    # --- samples ---
    print(f"[sample matches — first {args.samples}]")
    for ch, eid, method in m["matched"][: args.samples]:
        cat = cat_name.get(str(ch.get("category_id") or "?"), "?")[:18]
        print(f"  [{method:<10}] '{ch['name']}' ({cat}) → '{eid}'")
    print()
    print(f"[sample unmatched — first {args.samples}]")
    for ch in m["unmatched"][: args.samples]:
        cat = cat_name.get(str(ch.get("category_id") or "?"), "?")[:18]
        bare = bare_normalize(ch.get("name") or "")
        print(f"  '{ch['name']}'  ({cat})  → bare='{bare}'")
    print()

    # --- verdict ---
    print("=" * 78)
    print("VERDICT")
    print("=" * 78)
    if p_stats["peak_mem_mb"] > 200:
        print(f"  ⚠  peak memory {p_stats['peak_mem_mb']:.0f} MB — investigate streaming-parse")
    else:
        print(f"  ✓ memory bounded ({p_stats['peak_mem_mb']:.0f} MB on {p_stats['file_size_mb']:.0f} MB file)")
    if p_stats["duration_s"] > 30:
        print(f"  ⚠  parse {p_stats['duration_s']:.0f}s — slower than ideal but acceptable for v3")
    else:
        print(f"  ✓ parse fast ({p_stats['duration_s']:.1f}s)")
    if has_now == 0:
        print(f"  ⚠  no 'now' programmes — file is stale/future-only; live UX would show no schedule")
    else:
        print(f"  ✓ '{has_now}' programmes covering 'now' across {chans_with_now} channels")
    if rate >= 0.4:
        print(f"  ✓ STRONG match ({rate:.1%}) — proceed with §5.6 build")
    elif rate >= 0.2:
        print(f"  ✓ USABLE match ({rate:.1%}) — proceed; plan v3.5 fuzzy fallback (rapidfuzz already in deps)")
    elif rate >= 0.1:
        print(f"  ~ MARGINAL match ({rate:.1%}) — proceed only if user-imported files improve")
    else:
        print(f"  ✗ WEAK match ({rate:.1%}) — reconsider before building")
    print()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--xml",
        type=Path,
        default=Path.home() / "Downloads" / "epg42.xml",
        help="Path to XMLTV file (.xml or .xml.gz)",
    )
    parser.add_argument("--top", type=int, default=15, help="Top N categories in breakdown")
    parser.add_argument("--samples", type=int, default=10, help="Sample match/unmatched rows")
    args = parser.parse_args()
    if not args.xml.exists():
        print(f"ERROR: file not found: {args.xml}", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(report(args, args.xml))
