"""ffmpeg command lines for live HLS transcoding, CPU or GPU.

Pure functions over plain data: no app imports, no I/O. The benchmark
(`bench.py`) imports this file directly so it can run outside the backend,
for example natively on a Windows box with an NVIDIA GPU.

Three encoder families, one output shape (HLS, optionally an ABR ladder):

* ``nvenc``: NVIDIA. With ``hw_decode`` the whole pipeline stays on the GPU:
  NVDEC decodes into CUDA frames, ``scale_cuda`` resizes them in VRAM and
  NVENC encodes them, so raw frames never cross PCIe. Sources NVDEC cannot
  decode (a generated test pattern) are uploaded once with ``hwupload_cuda``
  and then follow the same GPU path.
* ``videotoolbox``: Apple's hardware encoder; scaling stays on the CPU.
* ``cpu``: libx264 / libx265 / libsvtav1, the baseline every GPU number is
  measured against.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Rendition:
    name: str
    height: int
    video_kbps: int
    audio_kbps: int = 128


LADDERS: dict[str, tuple[Rendition, ...]] = {
    "1080p": (Rendition("1080p", 1080, 6000, 160),),
    "720p": (Rendition("720p", 720, 3000),),
    "480p": (Rendition("480p", 480, 1400, 96),),
    # Adaptive bitrate: one decode, three encodes, the player picks.
    "abr": (
        Rendition("1080p", 1080, 6000, 160),
        Rendition("720p", 720, 3000),
        Rendition("480p", 480, 1400, 96),
    ),
}


@dataclass(frozen=True)
class EncoderSpec:
    name: str  # ffmpeg encoder, e.g. "h264_nvenc"
    family: str  # "nvenc" | "videotoolbox" | "cpu"
    codec: str  # "h264" | "hevc" | "av1"

    @property
    def is_gpu(self) -> bool:
        return self.family != "cpu"


ENCODERS: tuple[EncoderSpec, ...] = (
    EncoderSpec("h264_nvenc", "nvenc", "h264"),
    EncoderSpec("hevc_nvenc", "nvenc", "hevc"),
    EncoderSpec("av1_nvenc", "nvenc", "av1"),
    EncoderSpec("h264_videotoolbox", "videotoolbox", "h264"),
    EncoderSpec("hevc_videotoolbox", "videotoolbox", "hevc"),
    EncoderSpec("libx264", "cpu", "h264"),
    EncoderSpec("libx265", "cpu", "hevc"),
    EncoderSpec("libsvtav1", "cpu", "av1"),
)
ENCODERS_BY_NAME = {e.name: e for e in ENCODERS}


@dataclass(frozen=True)
class SourceInput:
    """How ffmpeg reads the source."""

    args: tuple[str, ...]  # everything up to and including the last `-i ...`
    #: NVDEC can decode it (a real stream or file, not a lavfi generator).
    decodable_on_gpu: bool = True
    has_audio: bool = True
    #: A live stream (sliding-window playlist) rather than a file (event playlist).
    live: bool = True


def demo_source(width: int = 1920, height: int = 1080, fps: int = 60) -> SourceInput:
    """A generated test pattern with a tone: needs no content and no network."""
    return SourceInput(
        args=(
            "-re",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate={fps}",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
        ),
        decodable_on_gpu=False,
        has_audio=True,
        live=True,
    )


def url_source(url: str, *, vod: bool = False) -> SourceInput:
    """A network stream. ``vod``: a movie/episode rather than a live channel.
    It is read ahead of real time (a 30 s burst, then 4x) into an event playlist
    that keeps every segment, so the whole title becomes seekable as the GPU
    gets through it, instead of a live sliding window."""
    pace = ("-readrate", "4", "-readrate_initial_burst", "30") if vod else ()
    # Proxied HLS often serves segments at extension-less URLs (".../segment").
    # ffmpeg >= 7.1 rejects those as "Invalid data" unless told not to check.
    if ".m3u8" in url:
        # seg_max_retry: re-fetch a failed source segment instead of skipping it
        # (a skip becomes empty output segments).
        pace = (*pace, "-extension_picky", "0", "-allowed_extensions", "ALL", "-seg_max_retry", "5")
    return SourceInput(
        args=(
            *pace,
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "5",
            "-rw_timeout",
            "15000000",
            "-i",
            url,
        ),
        live=not vod,
    )


def file_source(path: str, *, loop: bool = False, realtime: bool = False) -> SourceInput:
    """A local file. `realtime` paces it like a live channel (benchmarks);
    otherwise it is read at up to 2x so playback never waits on the encoder."""
    pace = ("-re",) if realtime else ("-readrate", "2")
    looping = ("-stream_loop", "-1") if loop else ()
    return SourceInput(args=(*pace, *looping, "-i", path), live=loop or realtime)


def write_loop_list(path: str, dest: Path, repeats: int) -> Path:
    """An ffconcat list that plays `path` `repeats` times in a row.

    Looping a file with `-stream_loop` makes ffmpeg flush the decoder at the
    wrap. With NVDEC (`-hwaccel cuda -hwaccel_output_format cuda`) the decoder
    then hands out a new CUDA frames context, ffmpeg reconfigures the filter
    graph ("hwaccel changed") and, on Linux (Docker/WSL2 at least, ffmpeg 7.1
    and 8.1), fails with "Error reinitializing filters" (ENOSYS), killing the
    zero-copy pipeline at the first loop. The concat demuxer keeps one decoder
    across the joins, so the frames context, and the graph, survive.
    """
    quoted = "'" + path.replace("'", "'\\''") + "'"
    dest.write_text("ffconcat version 1.0\n" + f"file {quoted}\n" * repeats)
    return dest


def looped_file_source(concat_list: Path, *, realtime: bool = False) -> SourceInput:
    """Reads a `write_loop_list` playlist: an endlessly repeating file for all
    practical purposes, without `-stream_loop` (see there)."""
    pace = ("-re",) if realtime else ()
    return SourceInput(
        args=(*pace, "-f", "concat", "-safe", "0", "-i", str(concat_list)), live=True
    )


@dataclass(frozen=True)
class Plan:
    """Everything needed to launch one transcode."""

    encoder: EncoderSpec
    ladder: tuple[Rendition, ...]
    source: SourceInput
    out_dir: Path
    segment_s: int = 4
    #: Decode on the GPU too (nvenc only). Falls back to upload when the
    #: source is not decodable there.
    hw_decode: bool = True
    #: `scale_cuda` is available (most NVENC builds; some minimal ones lack it).
    cuda_filters: bool = True
    extra_input_args: tuple[str, ...] = field(default_factory=tuple)


def _video_filter(rendition: Rendition, gpu_frames: bool) -> str:
    h = rendition.height
    if gpu_frames:
        return f"scale_cuda=-2:{h}:format=yuv420p"
    return f"scale=-2:{h}:flags=bicubic,format=yuv420p"


def _encoder_args(enc: EncoderSpec, r: Rendition, idx: int) -> list[str]:
    v = f"-c:v:{idx}"
    rate = [
        f"-b:v:{idx}",
        f"{r.video_kbps}k",
        f"-maxrate:v:{idx}",
        f"{int(r.video_kbps * 1.5)}k",
        f"-bufsize:v:{idx}",
        f"{r.video_kbps * 2}k",
    ]
    if enc.family == "nvenc":
        # p4 = NVIDIA's balanced preset; low-latency tuning and CBR suit live HLS.
        return [
            v,
            enc.name,
            f"-preset:v:{idx}",
            "p4",
            f"-tune:v:{idx}",
            "ll",
            f"-rc:v:{idx}",
            "cbr",
            "-forced-idr",
            "1",
            *rate,
        ]
    if enc.family == "videotoolbox":
        return [v, enc.name, "-realtime", "1", "-allow_sw", "0", *rate]
    if enc.name == "libx264":
        return [
            v,
            "libx264",
            f"-preset:v:{idx}",
            "veryfast",
            f"-tune:v:{idx}",
            "zerolatency",
            *rate,
        ]
    if enc.name == "libx265":
        return [
            v,
            "libx265",
            f"-preset:v:{idx}",
            "veryfast",
            "-x265-params",
            "log-level=error",
            *rate,
        ]
    if enc.name == "libsvtav1":
        return [v, "libsvtav1", f"-preset:v:{idx}", "10", *rate]
    raise ValueError(f"unknown encoder {enc.name}")


def uses_gpu_frames(plan: Plan) -> bool:
    return plan.encoder.family == "nvenc" and plan.cuda_filters


def build_command(ffmpeg: str, plan: Plan) -> list[str]:
    """The full ffmpeg argv for `plan`, writing HLS into `plan.out_dir`."""
    enc, ladder, src = plan.encoder, plan.ladder, plan.source
    gpu_frames = uses_gpu_frames(plan)
    gpu_decode = gpu_frames and plan.hw_decode and src.decodable_on_gpu

    cmd: list[str] = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-progress",
        "pipe:1",
        "-stats_period",
        "1",
    ]
    if gpu_decode:
        cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    elif gpu_frames:
        cmd += ["-init_hw_device", "cuda=gpu", "-filter_hw_device", "gpu"]
    cmd += list(plan.extra_input_args)
    cmd += list(src.args)

    # One decode, N scaled outputs. Frames already on the GPU stay there.
    n = len(ladder)
    head = "[0:v]format=nv12,hwupload_cuda," if gpu_frames and not gpu_decode else "[0:v]"
    split = f"{head}split={n}" + "".join(f"[s{i}]" for i in range(n))
    chains = [f"[s{i}]{_video_filter(r, gpu_frames)}[v{i}]" for i, r in enumerate(ladder)]
    cmd += ["-filter_complex", ";".join([split, *chains])]

    # A generator source brings its tone as a second input.
    audio_input = "1:a:0" if _counts_inputs(src.args) > 1 else "0:a:0?"
    for i in range(n):
        cmd += ["-map", f"[v{i}]"]
        if src.has_audio:
            cmd += ["-map", audio_input]
    keyframes = f"expr:gte(t,n_forced*{plan.segment_s})"
    for i, r in enumerate(ladder):
        cmd += _encoder_args(enc, r, i)
        if src.has_audio:
            cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", f"{r.audio_kbps}k", f"-ac:a:{i}", "2"]
    cmd += ["-force_key_frames", keyframes]

    fmp4 = enc.codec in ("hevc", "av1")
    out = plan.out_dir
    var_map = " ".join(
        f"v:{i},a:{i},name:{r.name}" if src.has_audio else f"v:{i},name:{r.name}"
        for i, r in enumerate(ladder)
    )
    cmd += [
        "-f",
        "hls",
        "-hls_time",
        str(plan.segment_s),
        "-hls_segment_type",
        "fmp4" if fmp4 else "mpegts",
        "-master_pl_name",
        "master.m3u8",
        "-var_stream_map",
        var_map,
        "-hls_segment_filename",
        str(out / "%v" / ("seg_%05d.m4s" if fmp4 else "seg_%05d.ts")),
    ]
    if fmp4:
        cmd += ["-hls_fmp4_init_filename", "init.mp4"]
    if src.live:
        cmd += [
            "-hls_list_size",
            "8",
            "-hls_flags",
            "delete_segments+independent_segments+omit_endlist+temp_file",
        ]
    else:
        cmd += [
            "-hls_list_size",
            "0",
            "-hls_playlist_type",
            "event",
            "-hls_flags",
            # temp_file: playlists and segments are written to .tmp and renamed,
            # so a player polling the playlist never reads a truncated file.
            "independent_segments+temp_file",
        ]
    cmd += [str(out / "%v" / "index.m3u8")]
    return cmd


def _counts_inputs(args: tuple[str, ...]) -> int:
    return sum(1 for a in args if a == "-i")


def test_encode_command(ffmpeg: str, enc: EncoderSpec, *, gpu_pipeline: bool) -> list[str]:
    """A 15-frame encode that proves an encoder (and, for NVENC, the CUDA
    filter path) really works on this machine, not just that it is compiled in."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if gpu_pipeline:
        cmd += ["-init_hw_device", "cuda=gpu", "-filter_hw_device", "gpu"]
    cmd += ["-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-frames:v", "15"]
    if gpu_pipeline:
        cmd += ["-vf", "format=nv12,hwupload_cuda,scale_cuda=-2:360"]
    else:
        cmd += ["-vf", "format=yuv420p"]
    cmd += ["-c:v", enc.name]
    if enc.family == "videotoolbox":
        cmd += ["-allow_sw", "0"]
    cmd += ["-f", "null", "-"]
    return cmd
