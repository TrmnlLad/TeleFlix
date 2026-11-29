"""NVIDIA GPU telemetry via `nvidia-smi` (no NVML binding needed).

Works the same on bare-metal Linux, inside a container started with the
NVIDIA runtime, under WSL2 (Docker Desktop on Windows), and natively on
Windows. Pure stdlib, so the benchmark imports it directly.

Encoder/decoder utilisation fields only exist on newer drivers; when the
full query is rejected the sampler retries with the base fields and keeps
using whichever set worked.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import asdict, dataclass

BASE_FIELDS = (
    "index",
    "name",
    "driver_version",
    "utilization.gpu",
    "memory.used",
    "memory.total",
    "temperature.gpu",
    "power.draw",
)
EXTRA_FIELDS = ("utilization.encoder", "utilization.decoder", "encoder.stats.sessionCount")


@dataclass
class GpuSample:
    index: int
    name: str
    driver: str
    util_percent: float | None
    memory_used_mib: float | None
    memory_total_mib: float | None
    temperature_c: float | None
    power_w: float | None
    encoder_percent: float | None = None
    decoder_percent: float | None = None
    encoder_sessions: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _f(value: str) -> float | None:
    value = value.strip()
    if not value or value.startswith("[") or value.lower() in ("n/a", "[n/a]"):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def find_nvidia_smi() -> str | None:
    return shutil.which("nvidia-smi")


class GpuSampler:
    def __init__(self, binary: str | None = None) -> None:
        self.binary = binary if binary is not None else find_nvidia_smi()
        self._fields: tuple[str, ...] = BASE_FIELDS + EXTRA_FIELDS

    @property
    def available(self) -> bool:
        return bool(self.binary)

    def _query(self, fields: tuple[str, ...]) -> str | None:
        assert self.binary
        try:
            proc = subprocess.run(
                [self.binary, f"--query-gpu={','.join(fields)}", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    def sample(self) -> list[GpuSample]:
        if not self.binary:
            return []
        out = self._query(self._fields)
        if out is None and self._fields != BASE_FIELDS:
            self._fields = BASE_FIELDS
            out = self._query(self._fields)
        if out is None:
            return []
        return parse_csv(out, self._fields)


def parse_csv(text: str, fields: tuple[str, ...]) -> list[GpuSample]:
    samples = []
    for line in text.strip().splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) != len(fields):
            continue
        row = dict(zip(fields, cols, strict=True))
        sessions = _f(row.get("encoder.stats.sessionCount", ""))
        samples.append(
            GpuSample(
                index=int(_f(row["index"]) or 0),
                name=row["name"],
                driver=row["driver_version"],
                util_percent=_f(row["utilization.gpu"]),
                memory_used_mib=_f(row["memory.used"]),
                memory_total_mib=_f(row["memory.total"]),
                temperature_c=_f(row["temperature.gpu"]),
                power_w=_f(row["power.draw"]),
                encoder_percent=_f(row.get("utilization.encoder", "")),
                decoder_percent=_f(row.get("utilization.decoder", "")),
                encoder_sessions=int(sessions) if sessions is not None else None,
            )
        )
    return samples
