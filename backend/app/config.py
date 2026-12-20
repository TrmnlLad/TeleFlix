"""Application configuration loaded from environment via pydantic-settings."""

from __future__ import annotations

import json
from functools import cached_property, lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.iptv.accounts import Account, Profile

Environment = Literal["dev", "staging", "prod"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    environment: Environment = Field(default="dev")
    log_level: str = Field(default="INFO")

    cors_allowed_origins: str = Field(
        default=(
            "http://localhost:5173,http://127.0.0.1:5173,"
            "http://localhost:5174,http://127.0.0.1:5174,"
            "http://localhost,https://localhost,capacitor://localhost"
        ),
        description=(
            "Comma-separated list of allowed origins. Includes the Capacitor "
            "WebView origins for the Android APK build: `http://localhost` "
            "(default with androidScheme:'http'), `https://localhost` (default "
            "with androidScheme:'https'), and `capacitor://localhost` (legacy "
            "scheme). Plus 5174 (current Vite dev port)."
        ),
    )

    cors_allowed_origin_regex: str = Field(
        default=(
            r"^https?://("
            r"localhost|127\.0\.0\.1|\[::1\]|"
            r"[A-Za-z0-9][A-Za-z0-9-]*\.local|"
            r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
            r"192\.168\.\d{1,3}\.\d{1,3}|"
            r"172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            r")(:\d+)?$"
        ),
        description=(
            "Regex of additionally-allowed origins, OR'd with the explicit list "
            "above (Starlette checks the list first, then this). Default matches "
            "loopback, any Bonjour *.local name, and any RFC1918 private address, "
            "on any port. This is what keeps LAN devices working after the host's "
            "DHCP lease or network changes: enumerating literal LAN IPs breaks the "
            "moment the subnet does, which is exactly how the old 192.168.1.7 "
            "entry went stale. Scope is private-LAN + loopback only — no public "
            "origin can match, so this grants nothing to the internet at large. "
            "Set to an empty string to disable and use only the explicit list."
        ),
    )

    tmdb_api_key: str = Field(
        default="",
        description="TMDB v4 read access token (Bearer). Required at runtime; empty is permitted "
        "during import so tests/healthchecks can run.",
    )
    tmdb_base_url: str = Field(default="https://api.themoviedb.org/3")

    # vidfast.pro 301s to vidfast.vc (2026-08). Serving the embed from the
    # final domain matters beyond latency: the iframe's permissions policy
    # is origin-scoped, and a cross-origin redirect inside the frame is what
    # broke the player's own fullscreen button.
    vidfast_base_url: str = Field(default="https://vidfast.vc")

    http_timeout_s: float = Field(default=10.0, gt=0)
    max_concurrency_per_host: int = Field(default=8, gt=0)

    redis_url: str = Field(default="", description="Empty → in-process cache.")
    cache_ttl_title_s: int = Field(default=7 * 24 * 3600, gt=0)
    cache_ttl_stream_s: int = Field(default=30 * 60, gt=0)

    build_sha: str = Field(default="dev")

    # Phase 4 — direct stream extraction
    extraction_enabled: bool = Field(
        default=True,
        description="Master switch for the patchright-based VidFast stream extractor.",
    )
    cache_ttl_m3u8_s: int = Field(
        default=30 * 60,
        gt=0,
        description="How long to cache an extracted m3u8 URL. Conservative vs CF max-age.",
    )
    patchright_profile_dir: str = Field(
        default="",
        description="Override path for the persistent Chromium profile. Empty = $TMPDIR.",
    )
    extraction_timeout_s: float = Field(
        default=20.0,
        gt=0,
        description="Per-extraction wall-clock budget (page load + click + capture).",
    )

    # Phase 5 — IPTV (Xtream-Codes provider). Defaults are off so the existing TMDB/VidFast
    # flow stays the only user-visible feature until iptv_enabled=true is set in env.
    iptv_enabled: bool = Field(
        default=False,
        description="Master switch for the IPTV section (Live TV / VOD / Series / EPG).",
    )
    iptv_hosts: str = Field(
        default="",
        description="Comma-separated Xtream provider hosts (failover order).",
    )
    iptv_username: str = Field(
        default="",
        description="DEPRECATED — set IPTV_ACCOUNTS instead. Kept as a single-account fallback.",
    )
    iptv_password: str = Field(
        default="",
        description="DEPRECATED — set IPTV_ACCOUNTS instead. Kept as a single-account fallback.",
    )
    iptv_accounts: str = Field(
        default="",
        description=(
            "JSON list of pooled Xtream accounts. Each entry: "
            "{id, username, password, label?, max_concurrent?}. "
            "Example: '[{\"id\":\"primary\",\"username\":\"u1\",\"password\":\"p1\"},"
            "{\"id\":\"backup\",\"username\":\"u2\",\"password\":\"p2\"}]'. "
            "Empty falls back to a 1-element list built from "
            "IPTV_USERNAME/IPTV_PASSWORD with id='default'."
        ),
    )
    iptv_profiles: str = Field(
        default="",
        description=(
            "JSON list of TV / household profiles. Each entry: "
            "{id, label, avatar_color, pinned_account_id?}. "
            "Example: '[{\"id\":\"living-room\",\"label\":\"Living Room\","
            "\"avatar_color\":\"red\",\"pinned_account_id\":\"primary\"}]'. "
            "Empty falls back to a single 'default' profile (unpinned)."
        ),
    )
    iptv_user_agent: str = Field(
        default="Wink/1.31.1",
        description="UA sent to the provider; community-recommended to avoid python-httpx blocks.",
    )
    iptv_request_timeout_s: float = Field(default=10.0, gt=0)
    iptv_stream_idle_timeout_s: float = Field(
        default=45.0,
        gt=0,
        description="Read timeout for live segments. Bumped from 30→45 in Bigplans4-era "
        "tuning so dual-stream load on a Pi 4 doesn't see false-positive read timeouts when "
        "one stream momentarily starves the other under contention. Real CDN segments "
        "complete in 1-3s; 45s is generous headroom for jitter.",
    )
    iptv_image_proxy_allowed_hosts: str = Field(
        default=(
            # Probed across cat 151 (LAT|MEXICO), 152 (ARG), 672 (US ENTERTAINMENT). Expand as
            # new categories surface new hosts; the proxy 403s on unlisted hosts so failures
            # are visible rather than silent SSRF.
            "51.158.145.100,103.176.90.95,103.176.90.118,picons.cmshulk.com,images.pluto.tv"
        ),
        description="Comma-separated hostnames the image proxy may fetch from. SSRF defense.",
    )
    iptv_epg_db_path: str = Field(
        default="",
        description="Override path for the EPG SQLite file. Empty → backend/.cache/iptv-epg.sqlite.",
    )
    iptv_epg_import_dir: str = Field(
        default="",
        description="Override path for the watched XMLTV import directory. "
        "Empty → backend/.cache/iptv-epg-imports/.",
    )
    iptv_epg_watch_interval_s: int = Field(
        default=60,
        gt=0,
        description="How often the watcher polls iptv_epg_import_dir for new files.",
    )
    iptv_epg_stale_threshold_s: int = Field(
        default=36 * 3600,
        gt=0,
        description="If the most recent import is older than this, EPG responses set stale=true.",
    )
    iptv_epg_preferred_lang: str = Field(
        default="es",
        description="Preferred lang attr when XMLTV elements ship multi-language. LATAM focus.",
    )
    iptv_epg_admin_secret: str = Field(
        default="",
        description="Shared secret for /iptv/epg/import|reimport|delete write endpoints. "
        "Empty disables those endpoints entirely (read-only EPG).",
    )

    # Bigplans4-followup — rate limit tuning. The original 10 burst / 1 r/s
    # stream bucket lived per-IP and was sized for a single playing TV. With
    # the prefetch ring now serving segments from RAM in <10ms, hls.js bursts
    # to fill its 60s buffer (~10 segments in 1-2s) and 2 TVs sharing one
    # source IP exhausted the bucket instantly. The middleware now tiers by
    # what each path actually protects — see app/middleware/rate_limit.py.
    iptv_rate_limit_acquire_burst: int = Field(
        default=12,
        gt=0,
        description="/iptv/stream/live acquire bucket — per source IP. Defends "
        "against rapid session creation (a scraper could try to enumerate or "
        "exhaust slot pools by acquiring repeatedly). Each acquire costs a slot, "
        "so this is the only stream-side path that needs IP-granular defense.",
    )
    iptv_rate_limit_acquire_refill_per_s: float = Field(
        default=1.0,
        gt=0,
        description="/iptv/stream/live acquire bucket refill rate, per IP. 1/s "
        "is plenty for legitimate channel-switching (humans don't surf faster "
        "than ~1 channel/s).",
    )
    iptv_rate_limit_session_burst: int = Field(
        default=60,
        gt=0,
        description="/iptv/stream/{segment,refresh,release} bucket per session. "
        "hls.js cold-start fills a 60s buffer (~10 segments) and worker-mode "
        "fetches in parallel; sized to absorb any prefetch-driven mini-burst "
        "with 5-6x headroom while still bounding a runaway client.",
    )
    iptv_rate_limit_session_refill_per_s: float = Field(
        default=6.0,
        gt=0,
        description="Per-session refill. Steady-state hls.js demand is ~0.4 r/s "
        "(1 segment + 1 m3u8 per ~6s). 6 r/s tolerates 15x normal load without "
        "ever throttling legitimate playback.",
    )

    # Bigplans4 — user-created profiles persisted in SQLite (SQLAlchemy 2.0 + alembic).
    profiles_db_path: str = Field(
        default="",
        description="Override path for the profiles SQLite file. "
        "Empty → backend/.cache/teleflix-profiles.sqlite.",
    )

    # GPU Lab: live transcoding with ffmpeg (NVENC on NVIDIA, CPU fallback).
    transcode_enabled: bool = Field(
        default=True,
        description="Mount /transcode. Nothing runs until a session is requested.",
    )
    transcode_ffmpeg_path: str = Field(
        default="",
        description="ffmpeg binary. Empty → first of jellyfin-ffmpeg, then `ffmpeg` on PATH.",
    )
    transcode_encoder: Literal["auto", "nvenc", "videotoolbox", "cpu"] = Field(
        default="auto",
        description="Encoder family. auto = best one that passes a real test encode.",
    )
    transcode_max_sessions: int = Field(
        default=8,
        ge=1,
        le=64,
        description="Concurrent transcodes. GeForce drivers allow 8 NVENC sessions.",
    )
    transcode_idle_timeout_s: float = Field(
        default=45.0,
        gt=0,
        description="Stop a session nobody has fetched a playlist/segment from for this long.",
    )
    transcode_work_dir: str = Field(
        default="",
        description="Where HLS output is written. Empty → system temp dir. VOD sessions keep "
        "every segment (~1 GB per hour per rendition), so put this on a real disk.",
    )
    transcode_min_free_mb: int = Field(
        default=1024,
        ge=64,
        description="Free space to keep in the work dir. Below it, finished sessions are "
        "evicted, then the longest-idle ones; new sessions need twice this to start.",
    )
    transcode_media_dir: str = Field(
        default="",
        description="Local video library that `media:` sources may read from. Empty → disabled.",
    )
    transcode_allowed_hosts: str = Field(
        default="",
        description="Comma-separated hosts http(s) sources may come from, in addition to "
        "this backend itself. Empty → only this backend's own stream proxies and demo/media sources.",
    )
    # Remote GPU worker: lend this machine's GPU to another TeleFlix, or borrow one.
    transcode_worker_token: str = Field(
        default="",
        description="Worker side: when set, every /transcode call must send this token in "
        "X-Teleflix-Worker-Token. Set it on the machine with the GPU.",
    )
    transcode_remote_worker: str = Field(
        default="",
        description="Controller side: base URL of a GPU worker, e.g. http://192.168.0.50:8001.",
    )
    transcode_remote_token: str = Field(default="", description="Controller side: the worker's token.")
    transcode_remote_name: str = Field(default="GPU worker", description="Label shown in the GPU Lab.")
    transcode_public_base: str = Field(
        default="",
        description="Controller side: this backend's LAN URL, so the worker can pull stream "
        "sources from it (e.g. http://192.168.0.226:8001).",
    )

    # Public hostname PIN gate (app/middleware/pin_gate.py). Only requests that
    # arrive through Cloudflare Tunnel are gated; LAN use never asks for a PIN.
    public_pin: str = Field(
        default="",
        description="PIN required for tunnel traffic. Empty = tunnel traffic is refused outright.",
    )
    public_pin_hash: str = Field(
        default="scrypt$15$8$1$8$2ebfbbf4bb87f7227d22d9fbcc79c57d$"
        "0e52abdb1f1b3872310372efd723bb7903d19d707d64d0ccb3b4a78adf43d3dc",
        description="scrypt$<log2 N>$<r>$<p>$<pin length>$<salt hex>$<hash hex>. When set it "
        "replaces PUBLIC_PIN, so the PIN can be reset from the repo without the plaintext "
        "ever being committed. Empty = use PUBLIC_PIN.",
    )
    public_pin_secret: str = Field(
        default="",
        description="HMAC key for the PIN session cookie. Empty = a random key kept in "
        ".cache/pin-gate.key. Changing it (or the PIN) signs everyone out.",
    )
    public_hosts: str = Field(
        default="teleflix.kurtschrute.xyz",
        description="Comma-separated hostnames treated as public even without Cloudflare headers.",
    )

    @field_validator("log_level")
    @classmethod
    def _normalize_log_level(cls, v: str) -> str:
        return v.upper()

    @property
    def transcode_allowed_hosts_list(self) -> list[str]:
        return [h.strip().lower() for h in self.transcode_allowed_hosts.split(",") if h.strip()]

    @property
    def cors_allowed_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def use_redis(self) -> bool:
        return bool(self.redis_url)

    @property
    def iptv_hosts_list(self) -> list[str]:
        return [h.strip() for h in self.iptv_hosts.split(",") if h.strip()]

    @property
    def iptv_image_proxy_allowed_hosts_set(self) -> frozenset[str]:
        return frozenset(
            h.strip() for h in self.iptv_image_proxy_allowed_hosts.split(",") if h.strip()
        )

    @cached_property
    def accounts(self) -> list[Account]:
        """Pooled Xtream accounts. Parsed from IPTV_ACCOUNTS JSON, with a
        fallback to a 1-element list built from the legacy
        IPTV_USERNAME/IPTV_PASSWORD env vars (id='default').

        Validates at parse time:
          - well-formed JSON list of objects
          - 'id' / 'username' / 'password' all non-empty
          - 'id' values are unique across the pool

        Raises ValueError on bad config — callers should let it propagate
        so the FastAPI app refuses to start instead of failing on first
        slot acquire.
        """
        raw = self.iptv_accounts.strip()
        if not raw:
            # Legacy fallback. Single account with id='default'. The downstream
            # code paths treat this case identically to a 1-element pool — no
            # special-casing required anywhere else.
            return [
                Account(
                    id="default",
                    username=self.iptv_username,
                    password=self.iptv_password,
                    label="Default",
                )
            ]
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"IPTV_ACCOUNTS is not valid JSON: {e}") from e
        if not isinstance(parsed, list):
            raise ValueError("IPTV_ACCOUNTS must be a JSON list of account objects.")
        seen_ids: set[str] = set()
        out: list[Account] = []
        for i, item in enumerate(parsed):
            if not isinstance(item, dict):
                raise ValueError(f"IPTV_ACCOUNTS[{i}] is not an object.")
            account_id = item.get("id")
            username = item.get("username")
            password = item.get("password")
            if not account_id or not isinstance(account_id, str):
                raise ValueError(f"IPTV_ACCOUNTS[{i}].id missing or not a string.")
            if not username or not isinstance(username, str):
                raise ValueError(f"IPTV_ACCOUNTS[{i}].username missing or empty.")
            if not password or not isinstance(password, str):
                raise ValueError(f"IPTV_ACCOUNTS[{i}].password missing or empty.")
            if account_id in seen_ids:
                raise ValueError(f"IPTV_ACCOUNTS[{i}].id={account_id!r} duplicated.")
            seen_ids.add(account_id)
            out.append(
                Account(
                    id=account_id,
                    username=username,
                    password=password,
                    label=str(item.get("label") or account_id),
                    max_concurrent=int(item.get("max_concurrent") or 1),
                )
            )
        return out

    @cached_property
    def profiles(self) -> list[Profile]:
        """Profile catalog. Parsed from IPTV_PROFILES JSON, with a fallback
        to a single unpinned 'default' profile when unset.

        Validates at parse time:
          - well-formed JSON list of objects
          - 'id' / 'label' / 'avatar_color' all non-empty
          - 'id' values are unique
          - 'pinned_account_id' (if set) references a real account from
            self.accounts — referential integrity enforced here, not at
            request time.

        Raises ValueError on bad config — same loud-on-startup contract
        as accounts above.
        """
        raw = self.iptv_profiles.strip()
        if not raw:
            return [
                Profile(
                    id="default",
                    label="Default",
                    avatar_color="red",
                    pinned_account_id=None,
                )
            ]
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"IPTV_PROFILES is not valid JSON: {e}") from e
        if not isinstance(parsed, list):
            raise ValueError("IPTV_PROFILES must be a JSON list of profile objects.")
        valid_account_ids = {a.id for a in self.accounts}
        seen_ids: set[str] = set()
        out: list[Profile] = []
        for i, item in enumerate(parsed):
            if not isinstance(item, dict):
                raise ValueError(f"IPTV_PROFILES[{i}] is not an object.")
            profile_id = item.get("id")
            label = item.get("label")
            avatar_color = item.get("avatar_color")
            pinned = item.get("pinned_account_id")
            if not profile_id or not isinstance(profile_id, str):
                raise ValueError(f"IPTV_PROFILES[{i}].id missing or not a string.")
            if not label or not isinstance(label, str):
                raise ValueError(f"IPTV_PROFILES[{i}].label missing.")
            if not avatar_color or not isinstance(avatar_color, str):
                raise ValueError(f"IPTV_PROFILES[{i}].avatar_color missing.")
            if profile_id in seen_ids:
                raise ValueError(f"IPTV_PROFILES[{i}].id={profile_id!r} duplicated.")
            if pinned is not None:
                if not isinstance(pinned, str):
                    raise ValueError(
                        f"IPTV_PROFILES[{i}].pinned_account_id must be a string or omitted."
                    )
                if pinned not in valid_account_ids:
                    raise ValueError(
                        f"IPTV_PROFILES[{i}].pinned_account_id={pinned!r} "
                        f"references no account in IPTV_ACCOUNTS."
                    )
            seen_ids.add(profile_id)
            out.append(
                Profile(
                    id=profile_id,
                    label=label,
                    avatar_color=avatar_color,
                    pinned_account_id=pinned,
                )
            )
        return out


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """Test-only: clear the lru_cache so env overrides take effect."""
    get_settings.cache_clear()
