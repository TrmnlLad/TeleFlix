"""Streaming XMLTV parser — port of Threadfin's parseXMLTVStream (§5.6.3).

Uses defusedxml.ElementTree.iterparse for memory-bounded parsing of multi-MB
XMLTV files (validated 2026-04-27 on epg42.xml: 30MB → 65MB peak, 8s parse).

Each <channel> and <programme> element is yielded to the caller as a dict, and
the underlying element is .clear()'d immediately so memory stays flat.
"""

from __future__ import annotations

import gzip
import io
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

import defusedxml.ElementTree as DET

from app.iptv.epg.normalize import bare_normalize, parse_xmltv_time


def open_xmltv(path: Path) -> IO[bytes]:
    """Open .xml or .xml.gz transparently; caller closes."""
    if path.suffix == ".gz":
        return gzip.open(path, "rb")
    return path.open("rb")


def iter_channels_and_programmes(
    stream: IO[bytes],
    *,
    preferred_lang: str = "es",
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ('channel', channel_dict) or ('programme', programme_dict) tuples.

    Channel dict shape:
        {channel_id, display_name, icon_url, aliases: list[(alias_norm, alias_raw)]}

    Programme dict shape (only complete rows — missing start/stop/title drop):
        {channel_id, start, stop, title, sub_title, description, category,
         episode_num, icon_url, is_new, is_live, is_premiere}
    """
    for _event, elem in DET.iterparse(stream, events=("end",)):
        if elem.tag == "channel":
            channel = _parse_channel(elem)
            if channel:
                yield "channel", channel
            elem.clear()
        elif elem.tag == "programme":
            programme = _parse_programme(elem, preferred_lang=preferred_lang)
            if programme:
                yield "programme", programme
            elem.clear()
        else:
            # let the parser keep the root <tv> open; clear() on it would break things
            pass


def _parse_channel(elem: Any) -> dict[str, Any] | None:
    cid = elem.get("id") or ""
    if not cid:
        return None
    raw_names = [(n.text or "").strip() for n in elem.findall("display-name")]
    raw_names = [n for n in raw_names if n]
    icon = elem.find("icon")
    icon_url = (icon.get("src") if icon is not None else None) or None
    aliases: list[tuple[str, str]] = []
    for raw in raw_names:
        norm = bare_normalize(raw)
        if norm and len(norm) >= 2:
            aliases.append((norm, raw))
    return {
        "channel_id": cid,
        "display_name": raw_names[0] if raw_names else cid,
        "icon_url": icon_url,
        "aliases": aliases,
    }


def _parse_programme(elem: Any, *, preferred_lang: str) -> dict[str, Any] | None:
    start = parse_xmltv_time(elem.get("start") or "")
    stop = parse_xmltv_time(elem.get("stop") or "")
    channel_ref = elem.get("channel") or ""
    title = _pick_text(elem, "title", preferred_lang)
    if not (start and stop and channel_ref and title):
        return None

    sub_title = _pick_text(elem, "sub-title", preferred_lang)
    description = _pick_text(elem, "desc", preferred_lang)

    cats = [(c.text or "").strip() for c in elem.findall("category")]
    cats = [c for c in cats if c]
    category = ", ".join(cats) if cats else None

    # episode-num: prefer system="onscreen" → "xmltv_ns" → first
    episode_num: str | None = None
    ep_els = elem.findall("episode-num")
    if ep_els:
        by_sys = {(e.get("system") or ""): (e.text or "").strip() for e in ep_els}
        episode_num = (
            by_sys.get("onscreen")
            or by_sys.get("xmltv_ns")
            or next(iter(by_sys.values()), None)
        )
        if episode_num == "":
            episode_num = None

    icon = elem.find("icon")
    icon_url = icon.get("src") if icon is not None else None

    return {
        "channel_id": channel_ref,
        "start": start,
        "stop": stop,
        "title": title,
        "sub_title": sub_title,
        "description": description,
        "category": category,
        "episode_num": episode_num,
        "icon_url": icon_url,
        "is_new": 1 if elem.find("new") is not None else 0,
        "is_live": 1 if elem.find("live") is not None else 0,
        "is_premiere": 1 if elem.find("premiere") is not None else 0,
    }


def _pick_text(elem: Any, tag: str, preferred_lang: str) -> str | None:
    """Among multiple <tag lang="..."> children, prefer the configured lang;
    fall back to first non-empty."""
    candidates = elem.findall(tag)
    if not candidates:
        return None
    preferred = next(
        (c.text for c in candidates if (c.get("lang") or "").lower() == preferred_lang.lower()),
        None,
    )
    if preferred:
        return preferred.strip()
    for c in candidates:
        text = (c.text or "").strip()
        if text:
            return text
    return None


def looks_like_gzip(buf: bytes) -> bool:
    return buf[:2] == b"\x1f\x8b"


def open_bytes(data: bytes) -> IO[bytes]:
    """For multipart upload: open in-memory bytes, transparent gzip."""
    if looks_like_gzip(data):
        return gzip.GzipFile(fileobj=io.BytesIO(data))
    return io.BytesIO(data)
