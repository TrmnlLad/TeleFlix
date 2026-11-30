"""One snapshot of transcoder, GPU and host state, shared by the GPU Lab's
`/transcode/stats` and Prometheus' `/metrics`.

nvidia-smi costs ~50 ms, so the GPU sample is cached for a second: a page
polling every two seconds and Prometheus scraping every five never stack up
more than one call per second, and a machine without NVIDIA never calls it.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector

from app.transcode.gpu import GpuSample, GpuSampler
from app.transcode.manager import get_manager, host_stats

_sampler: GpuSampler | None = None
_gpu_cache: tuple[float, list[GpuSample]] = (0.0, [])


def gpu_samples(max_age_s: float = 1.0) -> list[GpuSample]:
    global _sampler, _gpu_cache
    if _sampler is None:
        _sampler = GpuSampler()
    if not _sampler.available:
        return []
    at, cached = _gpu_cache
    if time.monotonic() - at > max_age_s:
        cached = _sampler.sample()
        _gpu_cache = (time.monotonic(), cached)
    return cached


def snapshot() -> dict[str, Any]:
    mgr = get_manager()
    mgr.sample_cpu()
    sessions = [s.public() for s in mgr.sessions.values()]
    active = [s for s in sessions if s["status"] in ("starting", "running")]
    host = host_stats()
    return {
        "at": time.time(),
        "gpus": [g.to_dict() for g in gpu_samples()],
        "host": host,
        "sessions": sessions,
        "totals": {
            "active": len(active),
            "active_gpu": sum(1 for s in active if s["gpu"]),
            "active_cpu": sum(1 for s in active if not s["gpu"]),
            "transcode_cpu_percent": round(sum(s["cpu_percent"] for s in active), 1),
            "aggregate_fps": round(sum(s["fps"] for s in active), 1),
        },
        "work_dir_free_mib": mgr.free_bytes() // 2**20,
    }


class TeleflixCollector(Collector):
    def collect(self) -> Iterator[GaugeMetricFamily | CounterMetricFamily]:
        snap = snapshot()
        mgr = get_manager()

        sessions = GaugeMetricFamily(
            "teleflix_transcode_sessions", "Active transcode sessions", labels=["encoder"]
        )
        by_enc: dict[str, int] = {}
        for s in snap["sessions"]:
            if s["status"] in ("starting", "running"):
                by_enc[s["encoder"]] = by_enc.get(s["encoder"], 0) + 1
        for enc, n in by_enc.items():
            sessions.add_metric([enc], n)
        yield sessions

        free = GaugeMetricFamily(
            "teleflix_transcode_workdir_free_bytes", "Free space where HLS output is written"
        )
        free.add_metric([], float(mgr.free_bytes()))
        yield free

        fps = GaugeMetricFamily(
            "teleflix_transcode_fps", "Frames per second per session", labels=["session", "encoder"]
        )
        speed = GaugeMetricFamily(
            "teleflix_transcode_speed",
            "Transcode speed per session (1.0 = real time)",
            labels=["session", "encoder"],
        )
        cpu = GaugeMetricFamily(
            "teleflix_transcode_process_cpu_percent",
            "CPU used by each ffmpeg process (100 = one core)",
            labels=["session", "encoder"],
        )
        dropped = GaugeMetricFamily(
            "teleflix_transcode_dropped_frames",
            "Frames dropped so far per session",
            labels=["session", "encoder"],
        )
        for s in snap["sessions"]:
            if s["status"] not in ("starting", "running"):
                continue
            lbl = [s["id"], s["encoder"]]
            fps.add_metric(lbl, s["fps"])
            speed.add_metric(lbl, s["speed"])
            cpu.add_metric(lbl, s["cpu_percent"])
            dropped.add_metric(lbl, s["dropped_frames"])
        yield from (fps, speed, cpu, dropped)

        started = CounterMetricFamily(
            "teleflix_transcode_sessions_started", "Transcode sessions started", labels=["encoder"]
        )
        for enc, n in mgr.started_total.items():
            started.add_metric([enc], n)
        failed = CounterMetricFamily(
            "teleflix_transcode_sessions_failed",
            "Transcode sessions that failed",
            labels=["encoder"],
        )
        for enc, n in mgr.failed_total.items():
            failed.add_metric([enc], n)
        yield from (started, failed)

        host = snap["host"]
        yield GaugeMetricFamily(
            "teleflix_host_cpu_percent", "Host CPU utilisation (0-100)", value=host["cpu_percent"]
        )
        yield GaugeMetricFamily("teleflix_host_cpu_count", "Logical CPUs", value=host["cpu_count"])
        yield GaugeMetricFamily(
            "teleflix_host_memory_used_bytes",
            "Host memory in use",
            value=host["memory_used_mib"] * 2**20,
        )

        gauges = {
            "util_percent": ("teleflix_gpu_utilization_percent", "GPU utilisation"),
            "encoder_percent": ("teleflix_gpu_encoder_utilization_percent", "NVENC utilisation"),
            "decoder_percent": ("teleflix_gpu_decoder_utilization_percent", "NVDEC utilisation"),
            "temperature_c": ("teleflix_gpu_temperature_celsius", "GPU temperature"),
            "power_w": ("teleflix_gpu_power_watts", "GPU power draw"),
            "encoder_sessions": ("teleflix_gpu_encoder_sessions", "Driver-reported NVENC sessions"),
        }
        families = {
            k: GaugeMetricFamily(n, h, labels=["gpu", "name"]) for k, (n, h) in gauges.items()
        }
        mem_used = GaugeMetricFamily(
            "teleflix_gpu_memory_used_bytes", "VRAM in use", labels=["gpu", "name"]
        )
        mem_total = GaugeMetricFamily(
            "teleflix_gpu_memory_total_bytes", "VRAM total", labels=["gpu", "name"]
        )
        for g in snap["gpus"]:
            lbl = [str(g["index"]), g["name"]]
            for key, fam in families.items():
                if g.get(key) is not None:
                    fam.add_metric(lbl, g[key])
            if g.get("memory_used_mib") is not None:
                mem_used.add_metric(lbl, g["memory_used_mib"] * 2**20)
            if g.get("memory_total_mib") is not None:
                mem_total.add_metric(lbl, g["memory_total_mib"] * 2**20)
        yield from families.values()
        yield from (mem_used, mem_total)


_registered = False


def register_collector() -> None:
    global _registered
    if not _registered:
        REGISTRY.register(TeleflixCollector())
        _registered = True


metrics_router = APIRouter(tags=["health"])


# Plain `def`: FastAPI runs it in the threadpool, so the nvidia-smi call in
# the collector never blocks the event loop that is serving video.
@metrics_router.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
