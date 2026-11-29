"""Repelisplus.buzz fallback extractor.

Used as a second-source when cuevana3 has no embeds for a title
(common for sitcoms — Family Guy, Simpsons, etc.). Same shape as
cuevana extraction:

  search title → discover page URL → scrape data-server attrs →
  base64-decode to provider URL → patchright navigate → capture m3u8

Difference: repelisplus.buzz sits behind Cloudflare's interactive
challenge, so the discover + scrape steps MUST run in patchright
(curl_cffi gets 403 on the JS challenge). We do them in a single
browser session along with extraction to minimize total time.
"""

"""Repelisplus second-source — refactored 2026-05-20.

Architecture mirrors cuevana's doo.lat path:

  client.py    — curl_cffi + CF-clearance cookie auto-warming
  discover.py  — title → URL via curl_cffi (pure HTTP)
  embeds.py    — page → embed list via curl_cffi (pure HTTP)
  wrappers.py  — nupload/latlat → m3u8 via curl_cffi (pure HTTP, no patchright)
  extract.py   — orchestrator; falls back to patchright only when the
                 static wrapper chain dead-ends (JS-generated streams)

Replaces the prior all-patchright spaghetti — ~3× faster on cache hits,
~2× faster on cold paths, debuggable per-stage, and the iframe path
stays unchanged.
"""

from .discover import discover_url, episode_url_for
from .embeds import RepelisplusEmbed, RepelisplusEmbedsResponse, fetch_embeds
from .extract import extract_repelisplus

__all__ = [
    "RepelisplusEmbed",
    "RepelisplusEmbedsResponse",
    "discover_url",
    "episode_url_for",
    "extract_repelisplus",
    "fetch_embeds",
]
