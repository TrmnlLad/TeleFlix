"""What this machine can actually encode.

"Compiled in" is not "works": an ffmpeg built with NVENC lists h264_nvenc
even in a container that was started without the GPU. So every candidate
encoder gets a real 15-frame test encode, and NVENC additionally gets the
full CUDA filter path (upload + scale_cuda) tested, which tells the planner
whether frames can stay on the GPU end to end.

Pure stdlib + `ffmpeg_cmd`, so the benchmark uses it too.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass

try:  # inside the backend
    from app.transcode.ffmpeg_cmd import ENCODERS, EncoderSpec, test_encode_command
except ImportError:  # standalone (bench.py run directly)
    from ffmpeg_cmd import ENCODERS, EncoderSpec, test_encode_command  # type: ignore[no-redef]

#: jellyfin-ffmpeg ships NVENC, NVDEC and the CUDA filters for amd64 and arm64.
JELLYFIN_FFMPEG = "/usr/lib/jellyfin-ffmpeg/ffmpeg"

#: Best first. `auto` picks the first family with a working H.264 encoder.
FAMILY_PREFERENCE = ("nvenc", "videotoolbox", "cpu")


@dataclass
class EncoderStatus:
    name: str
    family: str
    codec: str
    compiled: bool
    working: bool
    #: NVENC only: frames can stay on the GPU (hwupload/NVDEC + scale_cuda).
    cuda_filters: bool = False
    test_ms: float | None = None
    error: str | None = None


@dataclass
class Capabilities:
    ffmpeg: str | None
    ffmpeg_version: str | None
    encoders: list[EncoderStatus]
    probed_at: float

    def working(self, family: str | None = None) -> list[EncoderStatus]:
        return [e for e in self.encoders if e.working and (family is None or e.family == family)]

    def find(self, name: str) -> EncoderStatus | None:
        return next((e for e in self.encoders if e.name == name), None)

    def best(self, family: str = "auto", codec: str = "h264") -> EncoderStatus | None:
        families = FAMILY_PREFERENCE if family == "auto" else (family,)
        for fam in families:
            for e in self.encoders:
                if e.working and e.family == fam and e.codec == codec:
                    return e
        return None

    def to_dict(self) -> dict:
        return {
            "ffmpeg": self.ffmpeg,
            "ffmpeg_version": self.ffmpeg_version,
            "probed_at": self.probed_at,
            "encoders": [asdict(e) for e in self.encoders],
            "gpu_encoding": bool(self.working("nvenc") or self.working("videotoolbox")),
        }


def find_ffmpeg(configured: str = "") -> str | None:
    if configured:
        return configured if (os.path.isfile(configured) or shutil.which(configured)) else None
    if os.path.isfile(JELLYFIN_FFMPEG):
        return JELLYFIN_FFMPEG
    return shutil.which("ffmpeg")


def _run(cmd: list[str], timeout: float = 20) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _short_error(text: str) -> str:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    return " | ".join(lines[-3:])[:300] if lines else "failed"


def _test(ffmpeg: str, enc: EncoderSpec, gpu_pipeline: bool) -> tuple[bool, float, str | None]:
    started = time.perf_counter()
    proc = _run(test_encode_command(ffmpeg, enc, gpu_pipeline=gpu_pipeline))
    elapsed = (time.perf_counter() - started) * 1000
    if proc is None:
        return False, elapsed, "timed out or could not start"
    if proc.returncode != 0:
        return False, elapsed, _short_error(proc.stderr)
    return True, elapsed, None


def probe(ffmpeg: str | None) -> Capabilities:
    if not ffmpeg:
        return Capabilities(None, None, [], time.time())
    version = None
    v = _run([ffmpeg, "-hide_banner", "-version"], timeout=10)
    if v and v.returncode == 0:
        m = re.search(r"ffmpeg version (\S+)", v.stdout)
        version = m.group(1) if m else v.stdout.splitlines()[0][:80]
    listing = _run([ffmpeg, "-hide_banner", "-encoders"], timeout=10)
    compiled = set()
    if listing and listing.returncode == 0:
        for line in listing.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].startswith("V"):
                compiled.add(parts[1])

    statuses: list[EncoderStatus] = []
    for enc in ENCODERS:
        st = EncoderStatus(
            enc.name, enc.family, enc.codec, compiled=enc.name in compiled, working=False
        )
        if st.compiled:
            if enc.family == "nvenc":
                ok, ms, err = _test(ffmpeg, enc, gpu_pipeline=True)
                if ok:
                    st.working, st.cuda_filters, st.test_ms = True, True, ms
                else:  # NVENC may work while the CUDA filters are missing
                    ok2, ms2, err2 = _test(ffmpeg, enc, gpu_pipeline=False)
                    st.working, st.test_ms = ok2, ms2
                    st.error = None if ok2 else (err2 or err)
            else:
                st.working, st.test_ms, st.error = _test(ffmpeg, enc, gpu_pipeline=False)
        statuses.append(st)
    return Capabilities(ffmpeg, version, statuses, time.time())
