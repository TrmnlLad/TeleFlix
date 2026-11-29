"""CPU vs GPU live-transcode benchmark.

Answers one question with numbers: how many live streams can this machine
transcode in real time on the CPU, how many on the GPU, and what does each
cost in CPU?

Method
------
1. A reproducible source: 20 s of 1080p60 H.264 at ~12 Mb/s (a moving test
   pattern with film-grain noise so the encoder has real work), generated
   once and cached. Or bring your own with --source.
2. For every encoder under test, ramp N = 1, 2, 3, ... concurrent ffmpeg jobs.
   Each job reads the source in real time (-re, looped), exactly like a live
   channel, and writes a live HLS rendition (default 720p) the same way the
   GPU Lab does. NVENC jobs use the zero-copy path: NVDEC -> scale_cuda ->
   NVENC.
3. After a warm-up, sample once a second for --duration seconds: system CPU,
   CPU of the ffmpeg processes, GPU / NVENC / NVDEC utilisation, VRAM, power.
4. A step passes when every job kept up with real time (its output clock
   advanced at >= 0.97x wall clock) and none crashed. The highest passing N
   is the encoder's sustained stream count. The ramp stops at the first
   failure (or --max-streams, or the driver's NVENC session limit).
5. Each encoder also gets one uncapped job for raw throughput (fps).

Outputs (in --report-dir): latest.json, latest.md (with the headline
sentence), latest.svg (CPU load vs streams), plus timestamped copies.

Runs inside the backend container (`python -m app.transcode.bench`) or
standalone on any machine with Python 3.10+, ffmpeg and psutil, including
natively on Windows: `python backend/app/transcode/bench.py`.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

try:
    from app.transcode.capabilities import Capabilities, EncoderStatus, find_ffmpeg, probe
    from app.transcode.ffmpeg_cmd import (
        ENCODERS_BY_NAME,
        LADDERS,
        Plan,
        SourceInput,
        build_command,
        looped_file_source,
        write_loop_list,
    )
    from app.transcode.gpu import GpuSampler
    from app.transcode.progress import ProgressParser
except ImportError:  # run as a plain script
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from capabilities import (  # type: ignore[no-redef]
        Capabilities,
        EncoderStatus,
        find_ffmpeg,
        probe,
    )
    from ffmpeg_cmd import (  # type: ignore[no-redef]
        ENCODERS_BY_NAME,
        LADDERS,
        Plan,
        SourceInput,
        build_command,
        looped_file_source,
        write_loop_list,
    )
    from gpu import GpuSampler  # type: ignore[no-redef]
    from progress import ProgressParser  # type: ignore[no-redef]

try:
    import psutil
except ImportError:  # pragma: no cover
    sys.exit("The benchmark needs psutil: pip install psutil")

REALTIME_THRESHOLD = 0.97
#: How many times the 20 s source repeats in the loop playlist: 2 h, far past
#: the longest run (the uncapped test at several hundred fps).
LOOP_REPEATS = 360
SESSION_LIMIT_MARKERS = (
    "OpenEncodeSessionEx failed",
    "No capable devices found",
    "incompatible client key",
    "out of memory",
)


def default_report_dir() -> Path:
    env = os.environ.get("TELEFLIX_REPORT_DIR")
    if env:
        return Path(env)
    data = Path("/data")
    if data.is_dir() and os.access(data, os.W_OK):
        return data / "benchmarks"
    return Path(__file__).resolve().parents[2] / ".cache" / "benchmarks"


# ── Jobs ────────────────────────────────────────────────────────────────────
class Job:
    def __init__(self, cmd: list[str], out_dir: Path) -> None:
        self.out_dir = out_dir
        self.parser = ProgressParser()
        self.stderr: list[str] = []
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self.ps = psutil.Process(self.proc.pid)
        self.ps.cpu_percent(None)
        threading.Thread(target=self._pump_out, daemon=True).start()
        threading.Thread(target=self._pump_err, daemon=True).start()

    def _pump_out(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            self.parser.feed(line)

    def _pump_err(self) -> None:
        assert self.proc.stderr
        for line in self.proc.stderr:
            if line.strip():
                self.stderr.append(line.strip())
                del self.stderr[:-30]

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def out_time(self) -> float:
        return self.parser.current.out_time_s

    def cpu(self) -> float:
        try:
            return self.ps.cpu_percent(None)
        except psutil.Error:
            return 0.0

    def stop(self) -> None:
        if self.alive:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        shutil.rmtree(self.out_dir, ignore_errors=True)


@dataclass
class Step:
    streams: int
    passed: bool
    reason: str
    min_rate: float
    mean_rate: float
    system_cpu_percent: float
    ffmpeg_cpu_percent: float  # normalised: 100 = the whole machine
    gpu_util_percent: float | None = None
    encoder_util_percent: float | None = None
    decoder_util_percent: float | None = None
    vram_used_mib: float | None = None
    gpu_power_w: float | None = None
    fps_per_stream: float = 0.0


@dataclass
class EncoderResult:
    encoder: str
    family: str
    codec: str
    pipeline: str
    uncapped_fps: float | None
    max_streams: int
    limited_by: str
    steps: list[Step] = field(default_factory=list)

    def step(self, n: int) -> Step | None:
        return next((s for s in self.steps if s.streams == n), None)


def _mean(values: list[float | None] | list[float]) -> float | None:
    xs = [x for x in values if x is not None]
    return round(statistics.fmean(xs), 1) if xs else None


def _pipeline(st: EncoderStatus) -> str:
    if st.family == "nvenc":
        return "NVDEC → scale_cuda → NVENC" if st.cuda_filters else "CPU decode/scale → NVENC"
    if st.family == "videotoolbox":
        return "CPU decode/scale → VideoToolbox"
    return f"CPU decode/scale → {st.name}"


class Bench:
    def __init__(self, args: argparse.Namespace, ffmpeg: str, caps: Capabilities) -> None:
        self.args = args
        self.ffmpeg = ffmpeg
        self.caps = caps
        self.gpu = GpuSampler()
        self.work = Path(tempfile.mkdtemp(prefix="teleflix-bench-"))
        self.ncpu = psutil.cpu_count(logical=True) or 1

    def log(self, msg: str) -> None:
        print(msg, flush=True)

    def plan(self, st: EncoderStatus, source: SourceInput, out: Path) -> Plan:
        return Plan(
            encoder=ENCODERS_BY_NAME[st.name],
            ladder=LADDERS[self.args.ladder],
            source=source,
            out_dir=out,
            cuda_filters=st.cuda_filters,
        )

    def _launch(self, st: EncoderStatus, source: SourceInput, tag: str) -> Job:
        out = self.work / tag
        out.mkdir(parents=True, exist_ok=True)
        for r in LADDERS[self.args.ladder]:
            (out / r.name).mkdir(exist_ok=True)
        return Job(build_command(self.ffmpeg, self.plan(st, source, out)), out)

    def _loop_list(self, src: Path) -> Path:
        dest = self.work / "loop.ffconcat"
        if not dest.is_file():
            write_loop_list(str(src.resolve()), dest, LOOP_REPEATS)
        return dest

    def uncapped_fps(self, st: EncoderStatus, src: Path) -> float | None:
        source = looped_file_source(self._loop_list(src))
        job = self._launch(st, source, f"{st.name}-uncapped")
        time.sleep(self.args.warmup)
        f0, t0 = job.parser.current.frame, time.monotonic()
        time.sleep(min(10, self.args.duration))
        f1, t1 = job.parser.current.frame, time.monotonic()
        alive = job.alive
        job.stop()
        return round((f1 - f0) / (t1 - t0), 1) if alive and f1 > f0 else None

    def run_step(self, st: EncoderStatus, src: Path, n: int) -> Step:
        source = looped_file_source(self._loop_list(src), realtime=True)
        jobs = [self._launch(st, source, f"{st.name}-{n}-{i}") for i in range(n)]
        try:
            time.sleep(self.args.warmup)
            psutil.cpu_percent(None)
            for j in jobs:
                j.cpu()
            start = [(j.out_time(), j.parser.current.frame, time.monotonic()) for j in jobs]
            sys_cpu, ff_cpu, gpu_rows = [], [], []
            for _ in range(int(self.args.duration)):
                time.sleep(1)
                sys_cpu.append(psutil.cpu_percent(None))
                ff_cpu.append(sum(j.cpu() for j in jobs) / self.ncpu)
                gs = self.gpu.sample()
                if gs:
                    gpu_rows.append(gs[0])
                if not all(j.alive for j in jobs):
                    break
            rates, fps = [], []
            for j, (o0, f0, t0) in zip(jobs, start, strict=True):
                dt = max(1e-6, time.monotonic() - t0)
                rates.append((j.out_time() - o0) / dt)
                fps.append((j.parser.current.frame - f0) / dt)
            crashed = [j for j in jobs if not j.alive]
            reason = "ok"
            if crashed:
                err = " | ".join(crashed[0].stderr[-3:])
                reason = (
                    "nvenc_session_limit"
                    if any(m in err for m in SESSION_LIMIT_MARKERS)
                    else f"crashed: {err[:160]}"
                )
            elif min(rates) < REALTIME_THRESHOLD:
                reason = "fell_behind_realtime"
            return Step(
                streams=n,
                passed=reason == "ok",
                reason=reason,
                min_rate=round(min(rates), 3),
                mean_rate=round(statistics.fmean(rates), 3),
                system_cpu_percent=_mean(sys_cpu) or 0.0,
                ffmpeg_cpu_percent=_mean(ff_cpu) or 0.0,
                gpu_util_percent=_mean([g.util_percent for g in gpu_rows]),
                encoder_util_percent=_mean([g.encoder_percent for g in gpu_rows]),
                decoder_util_percent=_mean([g.decoder_percent for g in gpu_rows]),
                vram_used_mib=_mean([g.memory_used_mib for g in gpu_rows]),
                gpu_power_w=_mean([g.power_w for g in gpu_rows]),
                fps_per_stream=round(statistics.fmean(fps), 1),
            )
        finally:
            for j in jobs:
                j.stop()

    def run_encoder(self, st: EncoderStatus, src: Path) -> EncoderResult:
        self.log(f"\n== {st.name} ({_pipeline(st)})")
        uncapped = self.uncapped_fps(st, src)
        self.log(f"   uncapped single stream: {uncapped} fps")
        res = EncoderResult(st.name, st.family, st.codec, _pipeline(st), uncapped, 0, "max_streams")
        for n in range(1, self.args.max_streams + 1):
            step = self.run_step(st, src, n)
            res.steps.append(step)
            gpu = (
                f" gpu {step.gpu_util_percent}% enc {step.encoder_util_percent}%"
                if step.gpu_util_percent is not None
                else ""
            )
            self.log(
                f"   {n:>2} streams: {'PASS' if step.passed else 'FAIL'} "
                f"min {step.min_rate:.2f}x  cpu {step.system_cpu_percent:.0f}%{gpu}"
                f"  ({step.reason})"
            )
            if step.passed:
                res.max_streams = n
            else:
                res.limited_by = step.reason
                break
        return res

    def close(self) -> None:
        shutil.rmtree(self.work, ignore_errors=True)


# ── Source ──────────────────────────────────────────────────────────────────
def ensure_source(ffmpeg: str, cache: Path) -> Path:
    path = cache / "bench-source-1080p60.mp4"
    if path.is_file():
        return path
    cache.mkdir(parents=True, exist_ok=True)
    print("generating the benchmark source (20 s of 1080p60, once)...", flush=True)
    tmp = path.with_suffix(".tmp.mp4")
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1920x1080:rate=60",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "20",
            "-vf",
            "noise=alls=12:allf=t+u,format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-b:v",
            "12M",
            "-maxrate",
            "15M",
            "-bufsize",
            "24M",
            "-g",
            "120",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            str(tmp),
        ],
        check=True,
    )
    tmp.replace(path)
    return path


# ── Machine and report ──────────────────────────────────────────────────────
def cpu_model() -> str:
    try:
        if sys.platform == "darwin":
            return subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True
            ).stdout.strip()
        if sys.platform.startswith("linux"):
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
        if sys.platform == "win32":
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor).Name"],
                capture_output=True,
                text=True,
            ).stdout.strip()
            if out:
                return out.splitlines()[0]
    except Exception:
        pass
    return platform.processor() or platform.machine()


def machine_info(ffmpeg_version: str | None) -> dict:
    gpus = GpuSampler().sample()
    return {
        "os": f"{platform.system()} {platform.release()}",
        "in_container": Path("/.dockerenv").exists(),
        "cpu": cpu_model(),
        "cpu_logical": psutil.cpu_count(logical=True),
        "cpu_physical": psutil.cpu_count(logical=False),
        "memory_gib": round(psutil.virtual_memory().total / 2**30, 1),
        "gpus": [
            {"name": g.name, "driver": g.driver, "vram_mib": g.memory_total_mib} for g in gpus
        ],
        "ffmpeg": ffmpeg_version,
    }


def headline(report: dict) -> str | None:
    results = {r["encoder"]: r for r in report["results"]}
    cpu = next((r for r in report["results"] if r["family"] == "cpu"), None)
    gpu = results.get("h264_nvenc") or next(
        (r for r in report["results"] if r["family"] != "cpu"), None
    )
    if not cpu or not gpu:
        return None
    m, n = cpu["max_streams"], gpu["max_streams"]
    at = max(1, m)
    cs = next((s for s in cpu["steps"] if s["streams"] == at), None)
    gs = next((s for s in gpu["steps"] if s["streams"] == at), None)
    gpu_name = (report["machine"]["gpus"] or [{"name": gpu["family"].upper()}])[0]["name"]
    capped = {
        "nvenc_session_limit": " (capped by the driver's NVENC session limit)",
        "max_streams": " (the benchmark's ceiling, not the GPU's)",
    }.get(gpu["limited_by"], "")
    text = (
        f"On {gpu_name}, {gpu['encoder']} sustained {n} concurrent real-time 1080p60 → "
        f"{report['ladder']} live transcodes{capped} vs {m} on the CPU "
        f"({report['machine']['cpu']}, {cpu['encoder']})"
    )
    if cs and gs and cs["system_cpu_percent"] > 0:
        cut = 100 * (1 - gs["system_cpu_percent"] / cs["system_cpu_percent"])
        text += (
            f"; at {at} stream{'s' if at > 1 else ''}, host CPU load fell from "
            f"{cs['system_cpu_percent']:.0f}% to {gs['system_cpu_percent']:.0f}% "
            f"(−{cut:.0f}%)"
        )
    return text + "."


def markdown(report: dict) -> str:
    m = report["machine"]
    lines = ["# TeleFlix transcode benchmark", "", f"_{report['finished_at']}_", ""]
    if report.get("headline"):
        lines += [f"**{report['headline']}**", ""]
    lines += [
        "## Machine",
        "",
        f"- CPU: {m['cpu']} ({m['cpu_physical']} cores / {m['cpu_logical']} threads)",
        f"- RAM: {m['memory_gib']} GiB",
        *[f"- GPU: {g['name']} ({g['vram_mib']:.0f} MiB, driver {g['driver']})" for g in m["gpus"]],
        f"- OS: {m['os']}{' (container)' if m['in_container'] else ''}",
        f"- ffmpeg: {m['ffmpeg']}",
        "",
        f"Source: 1080p60 H.264 ~12 Mb/s, played in real time and looped. Output: live HLS "
        f"{report['ladder']}. A step passes when every stream keeps ≥{REALTIME_THRESHOLD}x real time.",
        "",
        "## Summary",
        "",
        "| Encoder | Pipeline | Max live streams | Limited by | Uncapped fps (1 stream) |",
        "|---|---|---:|---|---:|",
    ]
    for r in report["results"]:
        lines.append(
            f"| {r['encoder']} | {r['pipeline']} | **{r['max_streams']}** | "
            f"{r['limited_by']} | {r['uncapped_fps'] or '–'} |"
        )
    for r in report["results"]:
        lines += [
            "",
            f"### {r['encoder']}",
            "",
            "| Streams | Result | Min speed | Host CPU | ffmpeg CPU | GPU | NVENC | NVDEC | VRAM MiB | Power W |",
            "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for s in r["steps"]:

            def f(v: float | None, suf: str = "") -> str:
                return "–" if v is None else f"{v:.0f}{suf}"

            lines.append(
                f"| {s['streams']} | {'✅' if s['passed'] else '❌ ' + s['reason']} | "
                f"{s['min_rate']:.2f}x | {s['system_cpu_percent']:.0f}% | "
                f"{s['ffmpeg_cpu_percent']:.0f}% | {f(s['gpu_util_percent'], '%')} | "
                f"{f(s['encoder_util_percent'], '%')} | {f(s['decoder_util_percent'], '%')} | "
                f"{f(s['vram_used_mib'])} | {f(s['gpu_power_w'])} |"
            )
    return "\n".join(lines) + "\n"


def svg_chart(report: dict) -> str:
    """Host CPU load against concurrent streams, one line per encoder."""
    w, h, pad = 720, 360, 50
    results = report["results"]
    max_n = max([len(r["steps"]) for r in results] + [1])
    colors = ["#e5484d", "#76b900", "#3e63dd", "#f5a524", "#8e4ec6", "#12a594"]

    def x(n: float) -> float:
        return pad + (w - 2 * pad) * (n - 1) / max(1, max_n - 1)

    def y(v: float) -> float:
        return h - pad - (h - 2 * pad) * v / 100

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" font-family="system-ui" font-size="12">',
        f'<rect width="{w}" height="{h}" fill="#0b0b0f"/>',
    ]
    for v in range(0, 101, 25):
        parts.append(f'<line x1="{pad}" x2="{w - pad}" y1="{y(v)}" y2="{y(v)}" stroke="#2a2a33"/>')
        parts.append(
            f'<text x="{pad - 8}" y="{y(v) + 4}" fill="#9a9aa5" text-anchor="end">{v}%</text>'
        )
    for n in range(1, max_n + 1):
        parts.append(
            f'<text x="{x(n)}" y="{h - pad + 18}" fill="#9a9aa5" text-anchor="middle">{n}</text>'
        )
    parts.append(
        f'<text x="{w / 2}" y="{h - 10}" fill="#c9c9d1" text-anchor="middle">concurrent live streams</text>'
    )
    parts.append(
        f'<text x="{pad}" y="24" fill="#f2f2f5" font-size="15" font-weight="600">Host CPU load vs streams</text>'
    )
    for i, r in enumerate(results):
        c = colors[i % len(colors)]
        pts = " ".join(
            f"{x(s['streams'])},{y(min(100, s['system_cpu_percent']))}" for s in r["steps"]
        )
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{c}" stroke-width="2.5"/>')
        for s in r["steps"]:
            fill = c if s["passed"] else "#0b0b0f"
            parts.append(
                f'<circle cx="{x(s["streams"])}" cy="{y(min(100, s["system_cpu_percent"]))}" r="4" fill="{fill}" stroke="{c}" stroke-width="2"/>'
            )
        parts.append(
            f'<text x="{w - pad}" y="{40 + 16 * i}" fill="{c}" text-anchor="end">{r["encoder"]} (max {r["max_streams"]})</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def write_reports(report: dict, out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    md, svg, js = markdown(report), svg_chart(report), json.dumps(report, indent=2)
    for name in ("latest", stamp):
        (out / f"{name}.json").write_text(js, encoding="utf-8")
        (out / f"{name}.md").write_text(md, encoding="utf-8")
        (out / f"{name}.svg").write_text(svg, encoding="utf-8")
    return out / "latest.md"


# ── CLI ─────────────────────────────────────────────────────────────────────
def choose_encoders(caps: Capabilities, requested: str | None) -> list[EncoderStatus]:
    if requested:
        chosen = []
        for name in requested.split(","):
            st = caps.find(name.strip())
            if not st or not st.working:
                sys.exit(f"encoder {name} does not work here: {st.error if st else 'unknown'}")
            chosen.append(st)
        return chosen
    chosen = [s for s in (caps.best("cpu", "h264"),) if s]
    chosen += [e for e in caps.working() if e.family in ("nvenc", "videotoolbox")]
    return chosen


def _safe_console() -> None:
    """Never die on a character the console can't show. Windows Python writes a
    redirected stdout in the ANSI code page (cp1252), which has no "→", so
    `bench-native > log.txt` crashed on the first encoder heading."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> int:
    _safe_console()
    p = argparse.ArgumentParser(description="TeleFlix CPU vs GPU live-transcode benchmark")
    p.add_argument("--ffmpeg", default=os.environ.get("TRANSCODE_FFMPEG_PATH", ""))
    p.add_argument(
        "--encoders",
        help="comma list, e.g. libx264,h264_nvenc (default: CPU + every working GPU encoder)",
    )
    p.add_argument("--source", help="video file to use instead of the generated 1080p60 source")
    p.add_argument("--ladder", default="720p", choices=sorted(LADDERS))
    p.add_argument("--duration", type=float, default=15, help="measured seconds per step")
    p.add_argument("--warmup", type=float, default=5, help="seconds before measuring")
    p.add_argument("--max-streams", type=int, default=12)
    p.add_argument("--quick", action="store_true", help="short smoke run (CI)")
    p.add_argument("--report-dir", default=None)
    args = p.parse_args(argv)
    if args.quick:
        args.duration, args.warmup, args.max_streams = 4, 2, 2

    ffmpeg = find_ffmpeg(args.ffmpeg)
    if not ffmpeg:
        sys.exit("ffmpeg not found (install it or pass --ffmpeg)")
    caps = probe(ffmpeg)
    encoders = choose_encoders(caps, args.encoders)
    if not encoders:
        sys.exit("no working encoders found")
    report_dir = Path(args.report_dir) if args.report_dir else default_report_dir()
    src = Path(args.source) if args.source else ensure_source(ffmpeg, report_dir / "cache")

    print(f"ffmpeg {caps.ffmpeg_version} at {ffmpeg}")
    print("encoders under test: " + ", ".join(e.name for e in encoders))
    started = datetime.now(UTC)
    bench = Bench(args, ffmpeg, caps)
    try:
        results = [bench.run_encoder(st, src) for st in encoders]
    finally:
        bench.close()
    report = {
        "version": 1,
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "ladder": args.ladder,
        "duration_s": args.duration,
        "source": "generated 1080p60 H.264" if not args.source else Path(args.source).name,
        "machine": machine_info(caps.ffmpeg_version),
        "results": [asdict(r) for r in results],
    }
    report["headline"] = headline(report)
    path = write_reports(report, report_dir)
    print(f"\nreport: {path}")
    if report["headline"]:
        print("\n" + report["headline"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
