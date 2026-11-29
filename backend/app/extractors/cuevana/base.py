"""Shared types + a pure-Python Dean Edwards JSPacker unpacker.

The JSPacker is what streamwish/filemoon/vidhide/voe-and-friends use to
hide their `sources: [{file: "https://...m3u8"}]` blob. Without
unpacking, no regex search will find the URL. We DON'T eval untrusted
provider JS — the unpacker is a pure string-substitution port of Dean
Edwards's encoder, ~50 lines, no sandbox surface.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel

StreamKind = Literal["hls", "mp4"]

# Realistic desktop browser. Some providers UA-gate (older Android UAs
# get blocked or get downgraded mobile playlists with worse quality).
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class ExtractedStream(BaseModel):
    """Direct video URL + the upstream auth needed to fetch it.

    `cookies` is a `Cookie:`-header-shaped string.

    `playlists_b64` maps each .m3u8 URL we observed during browser
    extraction → base64'd response body. Providers chain {master →
    variant → segments}; the master + variant URLs are typically
    single-use signed tokens. Serving cached bodies for them avoids
    the second-fetch 403. Segments are NOT cached (volume is huge);
    they go through the proxy as usual.
    """

    url: str
    kind: StreamKind
    referer: str
    user_agent: str = DEFAULT_UA
    cookies: str = ""
    playlists_b64: dict[str, str] = {}
    provider: str


class ExtractorError(Exception):
    """Raised when an extractor can't find a URL in the provider's response."""


# --- Dean Edwards JSPacker unpacker -----------------------------------

# Encoded shape (single-line normalized):
#   eval(function(p,a,c,k,e,d){...return p}('PAYLOAD',R,C,'W1|W2|...'.split('|'),0,{}))
# Where R is the radix (10/36/62), C is the word count, and Wn is the
# symbol table. We capture the four args with one regex.
_PACK_ARGS_RE = re.compile(
    r"""eval\(function\(p,a,c,k,e,d\)\{.+?return\s+p\}\(
        \s*'(?P<payload>(?:[^'\\]|\\.)*)'
        \s*,\s*(?P<radix>\d+)
        \s*,\s*(?P<count>\d+)
        \s*,\s*'(?P<symtab>(?:[^'\\]|\\.)*)'
        \.split\(['"]\|['"]\)
    """,
    re.DOTALL | re.VERBOSE,
)


def _base_decode(word: str, radix: int) -> int:
    """Decode a Dean-Edwards-encoded word back to an integer.

    Radix ≤ 36: digits + lowercase a-z.
    Radix 37-62: also uppercase A-Z. Encoding uses parseInt+toString(36)
    for the first 36 then String.fromCharCode(c+29) for 36..61, which
    inverts as below.
    """
    n = 0
    for ch in word:
        if "0" <= ch <= "9":
            d = ord(ch) - ord("0")
        elif "a" <= ch <= "z":
            d = ord(ch) - ord("a") + 10
        elif "A" <= ch <= "Z":
            d = ord(ch) - ord("A") + 36
        else:
            raise ValueError(f"invalid char in packed token: {ch!r}")
        if d >= radix:
            raise ValueError(f"char {ch!r} out of radix {radix}")
        n = n * radix + d
    return n


def _unpack(payload: str, radix: int, count: int, symtab: list[str]) -> str:
    """Substitute every encoded word in `payload` with symtab lookup."""
    if len(symtab) != count:
        # Some packers pad with empty strings; tolerate.
        if len(symtab) < count:
            raise ValueError(f"packed corrupt: symtab {len(symtab)} < count {count}")

    def replace(match: re.Match[str]) -> str:
        word = match.group(0)
        try:
            idx = _base_decode(word, radix)
        except ValueError:
            return word
        if 0 <= idx < count and symtab[idx]:
            return symtab[idx]
        return word

    # \b…\b is the same boundary Dean Edwards's encoder uses internally.
    return re.sub(r"\b\w+\b", replace, payload)


def jsunpack(text: str) -> str | None:
    """Try to unpack the first packed eval block in `text`. Returns the
    unpacked JS source, or None if no packed block was found."""
    m = _PACK_ARGS_RE.search(text)
    if not m:
        return None
    try:
        return _unpack(
            payload=m.group("payload"),
            radix=int(m.group("radix")),
            count=int(m.group("count")),
            symtab=m.group("symtab").split("|"),
        )
    except (ValueError, IndexError):
        return None


def jsunpack_search(html: str, *, max_passes: int = 3) -> str:
    """Return the concatenation of the original HTML plus all packed
    blocks unpacked in-place. Multiple passes handle nested packing.

    Providers sometimes wrap the payload-containing eval inside another
    packed eval (we've seen this on voe.sx). Iterating until no further
    unpacking happens, or `max_passes` is hit, is cheap insurance.
    """
    out = html
    for _ in range(max_passes):
        unpacked = jsunpack(out)
        if not unpacked:
            break
        out = out + "\n" + unpacked
    return out
