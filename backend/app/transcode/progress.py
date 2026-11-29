"""Parse ffmpeg's `-progress pipe:1` stream.

ffmpeg writes `key=value` lines and ends every report with
`progress=continue` (or `progress=end`). Pure, so the benchmark imports it
directly.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Progress:
    frame: int = 0
    fps: float = 0.0
    speed: float = 0.0  # 1.0 = real time
    out_time_s: float = 0.0
    bitrate_kbps: float = 0.0
    drop_frames: int = 0
    dup_frames: int = 0
    reports: int = 0
    ended: bool = False


def _num(value: str) -> float:
    value = value.strip().rstrip("x").replace("kbits/s", "")
    try:
        return float(value)
    except ValueError:
        return 0.0


class ProgressParser:
    """Feed it lines; `feed` returns the snapshot when a report completes."""

    def __init__(self) -> None:
        self.current = Progress()
        self._pending: dict[str, str] = {}

    def feed(self, line: str) -> Progress | None:
        key, sep, value = line.strip().partition("=")
        if not sep:
            return None
        if key != "progress":
            self._pending[key] = value
            return None
        p, kv = self.current, self._pending
        if "frame" in kv:
            p.frame = int(_num(kv["frame"]))
        if "fps" in kv:
            p.fps = _num(kv["fps"])
        if "speed" in kv:
            p.speed = _num(kv["speed"])
        if "out_time_us" in kv:
            p.out_time_s = max(0.0, _num(kv["out_time_us"]) / 1e6)
        if "bitrate" in kv:
            p.bitrate_kbps = _num(kv["bitrate"])
        if "drop_frames" in kv:
            p.drop_frames = int(_num(kv["drop_frames"]))
        if "dup_frames" in kv:
            p.dup_frames = int(_num(kv["dup_frames"]))
        p.reports += 1
        p.ended = value.strip() == "end"
        self._pending = {}
        return p
