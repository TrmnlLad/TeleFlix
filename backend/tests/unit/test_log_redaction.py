"""Verify the structlog redaction processor masks credentials.

Two failure modes covered:
  1. Logging a known-secret field key: e.g. log.info("...", iptv_password=...)
  2. Embedding the literal credential value inside an unrelated string:
     e.g. log.warning("upstream URL: http://h/.../<creds>/...")
"""

from __future__ import annotations

from app.logging_config import _build_redactor


def test_redacts_known_secret_keys() -> None:
    redact = _build_redactor(["mysecret123", "password456"])
    out = redact(None, "info", {
        "event": "test",
        "iptv_username": "u",
        "iptv_password": "p",
        "iptv_epg_admin_secret": "s",
        "password": "raw",
        "x_teleflix_admin": "x",
        "harmless": "fine",
    })
    assert out["iptv_username"] == "[REDACTED]"
    assert out["iptv_password"] == "[REDACTED]"
    assert out["iptv_epg_admin_secret"] == "[REDACTED]"
    assert out["password"] == "[REDACTED]"
    assert out["x_teleflix_admin"] == "[REDACTED]"
    assert out["harmless"] == "fine"
    assert out["event"] == "test"


def test_redacts_literal_secret_in_string_value() -> None:
    redact = _build_redactor(["mysecret123", "passVALUE"])
    out = redact(None, "warning", {
        "event": "stream_error",
        "url": "http://provider.tld/live/u/mysecret123/45619.m3u8",
        "msg": "auth rejected: passVALUE",
        "nested": {"deep": "ok mysecret123 here"},
        "list": ["one", "two passVALUE three"],
    })
    assert "mysecret123" not in out["url"]
    assert "passVALUE" not in out["msg"]
    assert "mysecret123" not in out["nested"]["deep"]
    assert "passVALUE" not in out["list"][1]
    assert out["list"][0] == "one"


def test_empty_secrets_is_safe_noop() -> None:
    redact = _build_redactor(["", None, "  "])  # type: ignore[list-item]
    out = redact(None, "info", {"event": "x", "value": "anything"})
    assert out["value"] == "anything"


def test_known_keys_with_empty_value_left_alone() -> None:
    redact = _build_redactor(["s"])
    out = redact(None, "info", {"iptv_password": "", "iptv_username": None})
    # Empty/None values aren't replaced — avoids confusing "[REDACTED]" for
    # "field present but blank".
    assert out["iptv_password"] == ""
    assert out["iptv_username"] is None
