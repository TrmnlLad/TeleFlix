"""HEAD/GET probe for the constructed VidFast URL.

Per scraper-spec.md §4 Stage 3: VidFast is a Next.js SPA — it returns 200 for any
/{movie,tv}/{tmdb_id}[/...] path regardless of whether content is actually playable.
This probe therefore only verifies:

  1. The site is reachable.
  2. We are not being served a Cloudflare challenge.

Content availability for a specific title is determined upstream by the TMDB existence
check; iframe-load failure is the frontend's signal of last resort.
"""

from __future__ import annotations

import httpx

from app.errors import UpstreamBlocked
from app.http.client import get_vidfast_client, get_vidfast_semaphore, request_with_timeout
from app.logging_config import get_logger
from app.models.internal import ProbeResult

log = get_logger(__name__)

CF_BODY_MARKERS: tuple[str, ...] = (
    "Just a moment...",
    "cf-challenge",
    "__cf_chl_",
    "challenge-platform",
    "Attention Required! | Cloudflare",
)
PROBE_BODY_BYTES = 4096


def is_cloudflare_challenge(response: httpx.Response, body_sample: str) -> bool:
    if "cf-mitigated" in response.headers:
        return True
    server = response.headers.get("server", "").lower()
    if response.status_code in (403, 503) and "cloudflare" in server:
        return True
    return any(marker in body_sample for marker in CF_BODY_MARKERS)


async def probe(url: str) -> ProbeResult:
    """GET the URL with a small Range request, classify the response.

    Raises:
        UpstreamBlocked: if VidFast returned 5xx or a Cloudflare challenge page.

    Returns:
        ProbeResult: ok=True if the page returned 2xx and was not a CF challenge.
                     ok=False with detail if the page returned 4xx (not a hard failure —
                     VidFast SPA may still render something useful client-side).
    """
    client = get_vidfast_client()
    sem = get_vidfast_semaphore()
    response = await request_with_timeout(
        client,
        "GET",
        _strip_base(url, str(client.base_url)),
        semaphore=sem,
        headers={"Range": f"bytes=0-{PROBE_BODY_BYTES - 1}"},
    )

    body_sample = response.text[:PROBE_BODY_BYTES] if response.content else ""

    if is_cloudflare_challenge(response, body_sample):
        log.warning("vidfast_cloudflare_challenge", url=url, status=response.status_code)
        raise UpstreamBlocked(
            "VidFast returned a Cloudflare challenge.",
            details={"url": url, "status": response.status_code},
        )

    if response.status_code >= 500:
        raise UpstreamBlocked(
            f"VidFast returned {response.status_code}.",
            details={"url": url, "status": response.status_code},
        )

    if 200 <= response.status_code < 300:
        return ProbeResult(ok=True, status_code=response.status_code)

    return ProbeResult(
        ok=False,
        status_code=response.status_code,
        detail=f"VidFast returned {response.status_code} but did not block us.",
    )


def _strip_base(url: str, base: str) -> str:
    """Normalize the URL to a path relative to the configured client base."""
    base = base.rstrip("/")
    if url.startswith(base):
        return url[len(base) :] or "/"
    return url
