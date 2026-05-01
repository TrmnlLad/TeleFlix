"""Probe how well our Xtream provider's channels align with iptv-org's EPG catalogue.

Why this exists
---------------
Our provider doesn't expose any EPG endpoint (xmltv.php, get_short_epg, etc. all 404).
The plan in `iptv technical architecture.md` §5.6 is to consume `iptv-org/epg` XMLTV
bundles and join via `epg_channel_id`. Before we commit a few days to the v3 EPG build,
this script answers the empirical question: **what fraction of our 52,945 channels are
actually matchable?**

Output is a single report with:
  - Our channel inventory size
  - Channels with epg_channel_id populated
  - Intersection with iptv-org's canonical channel catalogue
  - Country-level breakdown so we know which iptv-org bundles to default to in §5.6

Usage
-----
    cd backend
    uv run python scripts/probe_epg_match.py                # uses .env credentials
    uv run python scripts/probe_epg_match.py --top 20       # top-20 country bucket detail

Reads IPTV_HOSTS / IPTV_USERNAME / IPTV_PASSWORD from `backend/.env`.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path

import httpx

# Allow running directly: `python scripts/probe_epg_match.py`
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings  # noqa: E402


IPTV_ORG_CHANNELS_URL = "https://iptv-org.github.io/api/channels.json"
USER_AGENT = "Wink/1.31.1"
HTTP_TIMEOUT_S = 30.0
CATEGORY_FETCH_CONCURRENCY = 4  # respect upstream; provider is single-slot in spirit


def _xtream_url(host: str, user: str, pwd: str, *, action: str | None = None, **params: str | int) -> str:
    qp = [f"username={user}", f"password={pwd}"]
    if action:
        qp.append(f"action={action}")
    for k, v in params.items():
        qp.append(f"{k}={v}")
    return f"{host.rstrip('/')}/player_api.php?" + "&".join(qp)


async def _get_json(client: httpx.AsyncClient, url: str) -> object:
    r = await client.get(url, headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    return r.json()


async def _pick_healthy_host(hosts: list[str], user: str, pwd: str) -> str:
    """First host that 200s on auth wins."""
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
        for host in hosts:
            try:
                d = await _get_json(client, _xtream_url(host, user, pwd))
                if isinstance(d, dict) and d.get("user_info"):
                    return host
            except Exception:
                continue
    raise RuntimeError(f"No healthy host among {hosts!r}")


async def _fetch_all_channels(host: str, user: str, pwd: str) -> list[dict]:
    """Pull the per-category channel lists (the unscoped call is 18MB and slow)."""
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
        cats_url = _xtream_url(host, user, pwd, action="get_live_categories")
        cats = await _get_json(client, cats_url)
        if not isinstance(cats, list):
            raise RuntimeError(f"Unexpected categories shape: {type(cats)!r}")
        print(f"  found {len(cats)} live categories", file=sys.stderr)

        sem = asyncio.Semaphore(CATEGORY_FETCH_CONCURRENCY)
        all_channels: list[dict] = []
        completed = 0

        async def fetch_one(cat_id: str) -> None:
            nonlocal completed
            async with sem:
                url = _xtream_url(host, user, pwd, action="get_live_streams", category_id=cat_id)
                try:
                    rows = await _get_json(client, url)
                except Exception as e:
                    print(f"  cat {cat_id}: error {e}", file=sys.stderr)
                    return
                if isinstance(rows, list):
                    all_channels.extend(rows)
                completed += 1
                if completed % 50 == 0:
                    print(f"  {completed}/{len(cats)} categories ({len(all_channels)} channels)",
                          file=sys.stderr)

        await asyncio.gather(*(fetch_one(str(c.get("category_id"))) for c in cats if c.get("category_id")))
        return all_channels


async def _fetch_iptv_org_catalogue() -> list[dict]:
    print("  fetching iptv-org channel catalogue…", file=sys.stderr)
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
        r = await client.get(IPTV_ORG_CHANNELS_URL)
        r.raise_for_status()
        return r.json()


def _country_from_channel_id(channel_id: str) -> str:
    """iptv-org IDs are typically 'NameOfChannel.cc' (lowercase country code)."""
    if not channel_id or "." not in channel_id:
        return "??"
    return channel_id.rsplit(".", 1)[-1].lower()


def _print_report(our_channels: list[dict], iptv_org: list[dict], top_n: int) -> None:
    total = len(our_channels)
    with_epg = [c for c in our_channels if c.get("epg_channel_id")]
    our_unique_ids = {c["epg_channel_id"].strip() for c in with_epg if c.get("epg_channel_id")}
    iptv_org_ids = {c["id"] for c in iptv_org if c.get("id")}
    intersect = our_unique_ids & iptv_org_ids
    only_ours = our_unique_ids - iptv_org_ids

    print()
    print("=" * 72)
    print("EPG MATCH REPORT")
    print("=" * 72)
    print(f"Our channels (total):              {total:>7,}")
    print(f"  with epg_channel_id populated:   {len(with_epg):>7,}  "
          f"({len(with_epg) / total:6.1%})")
    print(f"  unique epg_channel_id values:    {len(our_unique_ids):>7,}")
    print()
    print(f"iptv-org catalogue:                {len(iptv_org_ids):>7,}")
    print(f"  intersect with ours:             {len(intersect):>7,}  "
          f"({len(intersect) / max(len(our_unique_ids), 1):6.1%} of ours)")
    print(f"  ours but NOT in iptv-org:        {len(only_ours):>7,}")
    print()

    print(f"Match rate by country (top {top_n}):")
    print("  country  ours  matched  rate")
    print("  -------  ----  -------  ----")
    by_country_ours: Counter[str] = Counter(_country_from_channel_id(i) for i in our_unique_ids)
    by_country_match: Counter[str] = Counter(_country_from_channel_id(i) for i in intersect)
    for cc, n in by_country_ours.most_common(top_n):
        m = by_country_match.get(cc, 0)
        rate = m / n if n else 0
        print(f"  {cc:>7}  {n:>4}  {m:>7}  {rate:5.1%}")

    print()
    print("Sample of UNMATCHED epg_channel_ids (channels we'd lose EPG for):")
    for sample in sorted(only_ours)[:15]:
        print(f"  {sample}")
    if len(only_ours) > 15:
        print(f"  … and {len(only_ours) - 15:,} more")

    print()
    print("Verdict:")
    pct = len(intersect) / max(len(our_unique_ids), 1)
    if pct >= 0.7:
        print("  STRONG MATCH (≥70%) — proceed with §5.6 design as specified.")
    elif pct >= 0.4:
        print("  MODERATE MATCH (40-70%) — proceed, but plan a v3.5 fuzzy-name fallback")
        print("  (port more of Threadfin's channel-mapping logic) for the unmatched tail.")
    else:
        print("  WEAK MATCH (<40%) — reconsider before v3. Options: (1) a different EPG")
        print("  source, (2) a paid EPG service, (3) skip EPG entirely as not worth the build.")


def _load_iptv_env() -> tuple[list[str], str, str]:
    """Read IPTV_* from Settings if present, falling back to plain env / .env file.

    The backend's `Settings` class doesn't yet declare iptv_* fields (those land in §5
    of the architecture doc). This script wants to run *before* that work — so we read
    the .env file directly as a fallback so v3 EPG validation isn't gated on v1 backend.
    """
    import os

    # Try Settings first (in case iptv_* fields have already landed)
    settings = get_settings()
    hosts_raw = getattr(settings, "iptv_hosts", None) or ""
    user = getattr(settings, "iptv_username", "") or ""
    pwd = getattr(settings, "iptv_password", "") or ""

    # Fallback: parse backend/.env directly if Settings doesn't have them
    if not (hosts_raw and user and pwd):
        env_path = Path(__file__).resolve().parents[1] / ".env"
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                if "=" not in line or line.strip().startswith("#"):
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k == "IPTV_HOSTS" and not hosts_raw:
                    hosts_raw = v
                elif k == "IPTV_USERNAME" and not user:
                    user = v
                elif k == "IPTV_PASSWORD" and not pwd:
                    pwd = v

    # Last-resort: plain environment
    hosts_raw = hosts_raw or os.environ.get("IPTV_HOSTS", "")
    user = user or os.environ.get("IPTV_USERNAME", "")
    pwd = pwd or os.environ.get("IPTV_PASSWORD", "")

    hosts = [h.strip() for h in hosts_raw.split(",") if h.strip()]
    return hosts, user, pwd


async def _main(top_n: int) -> int:
    hosts, user, pwd = _load_iptv_env()

    if not (hosts and user and pwd):
        print("ERROR: IPTV_HOSTS / IPTV_USERNAME / IPTV_PASSWORD not found in", file=sys.stderr)
        print("       backend/.env or environment.", file=sys.stderr)
        return 2

    print("[1/3] picking healthy host…", file=sys.stderr)
    host = await _pick_healthy_host(hosts, user, pwd)
    print(f"      → {host}", file=sys.stderr)

    print("[2/3] pulling our live channel inventory (per-category)…", file=sys.stderr)
    our_channels = await _fetch_all_channels(host, user, pwd)
    print(f"      → {len(our_channels):,} channels collected", file=sys.stderr)

    print("[3/3] fetching iptv-org canonical channel catalogue…", file=sys.stderr)
    iptv_org = await _fetch_iptv_org_catalogue()
    print(f"      → {len(iptv_org):,} channels in iptv-org catalogue", file=sys.stderr)

    _print_report(our_channels, iptv_org, top_n=top_n)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--top", type=int, default=15,
                        help="Top N countries to show in the breakdown (default: 15)")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_main(args.top)))
