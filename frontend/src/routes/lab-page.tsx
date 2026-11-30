// GPU Lab: live transcoding on NVIDIA NVENC (or Apple VideoToolbox, or the
// CPU), with the hardware's numbers next to the picture, a one-click CPU vs
// GPU comparison, and the latest benchmark report.

import { useEffect, useRef, useState, type ReactNode } from "react";

import { ApiError } from "@/api/teleflix/errors";
import {
  activeSessions,
  useBenchmark,
  useCapabilities,
  useStartSession,
  useStats,
  useStopSession,
  type BenchReport,
  type Capabilities,
  type EncoderStatus,
  type Gpu,
  type NodeStats,
  type SessionCreate,
  type Stats,
} from "@/features/lab/api";
import { LabPlayer } from "@/features/lab/lab-player";
import { cn } from "@/lib/cn";

type Ladder = SessionCreate["ladder"];
type Codec = SessionCreate["codec"];
type SourceKind = "demo" | "media" | "url";

const HISTORY = 90; // samples (2 s apart) = 3 minutes

export function LabPage(): ReactNode {
  const caps = useCapabilities();
  const stats = useStats();
  const bench = useBenchmark();
  const start = useStartSession();
  const stop = useStopSession();
  const history = useHistory(stats.data);
  const [error, setError] = useState<string | null>(null);

  const sessions = activeSessions(stats.data);
  const remote = caps.data?.remote ?? null;

  const launch = async (bodies: SessionCreate[]) => {
    setError(null);
    try {
      for (const body of bodies) await start.mutateAsync(body);
    } catch (e) {
      setError(e instanceof ApiError ? (e.body?.message ?? e.message) : String(e));
    }
  };

  return (
    <div className="mx-auto max-w-7xl space-y-8 safe-px-3 py-6 sm:safe-px-4 md:safe-px-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <div className="text-xs font-semibold uppercase tracking-[0.2em] text-[#76b900]">
            GPU Lab
          </div>
          <h1 className="mt-1 text-2xl font-bold text-text-1 sm:text-3xl">
            Live transcoding, measured
          </h1>
          <p className="mt-1 max-w-2xl text-sm text-text-3">
            Re-encode a live stream on the GPU (NVDEC → scale_cuda → NVENC, frames never leave
            VRAM) or on the CPU, watch both, and see what each one costs.
          </p>
        </div>
        <div className="text-right text-xs text-text-3">
          {caps.data?.ffmpeg_version && <div>ffmpeg {caps.data.ffmpeg_version}</div>}
          {stats.data && (
            <div>
              {stats.data.totals?.active ?? 0} live · {stats.data.totals?.aggregate_fps ?? 0} fps
              total
            </div>
          )}
        </div>
      </header>

      <section className="grid gap-4 lg:grid-cols-2">
        {stats.data?.nodes.map((node) => (
          <NodeCard
            key={node.name}
            node={node}
            encoders={
              node.name === "local"
                ? caps.data?.encoders
                : remote?.capabilities?.encoders
            }
            label={node.name === "local" ? "This server" : node.name}
          />
        ))}
        {!stats.data && <div className="h-40 animate-pulse rounded-xl bg-bg-2" />}
      </section>

      <Launcher
        caps={caps.data}
        busy={start.isPending}
        onStart={(b) => void launch([b])}
        onCompare={(b) =>
          void launch([
            { ...b, encoder: "cpu", node: "local" },
            { ...b, encoder: "gpu", node: "auto" },
          ])
        }
      />
      {error && (
        <div className="rounded-md border border-red-900/50 bg-red-950/40 px-3 py-2 text-sm text-red-300">
          {error}
        </div>
      )}

      {sessions.length > 0 && (
        <section>
          <h2 className="mb-3 text-lg font-semibold text-text-1">Live sessions</h2>
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
            {sessions.map((s) => (
              <LabPlayer
                key={s.id}
                session={s}
                stopping={stop.isPending && stop.variables === s.id}
                onStop={() => stop.mutate(s.id)}
              />
            ))}
          </div>
        </section>
      )}

      <section className="rounded-xl border border-bg-3 bg-bg-2 p-4">
        <h2 className="text-lg font-semibold text-text-1">Load, last 3 minutes</h2>
        <p className="text-xs text-text-3">
          Host CPU vs. GPU engines while sessions run. Start the same source on CPU and GPU to see
          the gap.
        </p>
        <div className="mt-3 grid gap-4 md:grid-cols-2">
          {history.map((h) => (
            <div key={h.node}>
              <div className="mb-1 text-xs font-medium text-text-2">
                {h.node === "local" ? "This server" : h.node}
              </div>
              <Chart
                series={[
                  { name: "Host CPU", color: "#38bdf8", values: h.cpu },
                  { name: "GPU", color: "#a78bfa", values: h.gpu },
                  { name: "NVENC", color: "#76b900", values: h.enc },
                ]}
              />
            </div>
          ))}
        </div>
      </section>

      <BenchmarkCard report={bench.data ?? null} loading={bench.isLoading} />
    </div>
  );
}

// ── hardware ────────────────────────────────────────────────────────────────

function NodeCard({
  node,
  encoders,
  label,
}: {
  node: NodeStats;
  encoders: EncoderStatus[] | undefined;
  label: string;
}): ReactNode {
  if (!node.reachable) {
    return (
      <div className="rounded-xl border border-amber-900/50 bg-bg-2 p-4">
        <div className="text-sm font-semibold text-text-1">{label}</div>
        <div className="mt-1 text-xs text-amber-300">Unreachable: {node.error}</div>
      </div>
    );
  }
  const gpu: Gpu | undefined = node.gpus?.[0];
  const host = node.host;
  const working = (encoders ?? []).filter((e) => e.working);
  return (
    <div className="rounded-xl border border-bg-3 bg-bg-2 p-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="text-xs uppercase tracking-wider text-text-3">{label}</div>
          <div className="mt-0.5 text-base font-semibold text-text-1">
            {gpu ? gpu.name : working.some((e) => e.family === "videotoolbox") ? "Apple media engine" : "CPU only"}
          </div>
          {gpu && (
            <div className="text-xs text-text-3">
              driver {gpu.driver}
              {gpu.temperature_c != null && ` · ${gpu.temperature_c.toFixed(0)}°C`}
              {gpu.power_w != null && ` · ${gpu.power_w.toFixed(0)} W`}
              {gpu.encoder_sessions != null && ` · ${gpu.encoder_sessions} NVENC sessions`}
            </div>
          )}
        </div>
        <div className="text-right font-mono text-2xl tabular-nums text-text-1">
          {node.totals?.active ?? 0}
          <div className="font-sans text-[10px] uppercase tracking-wider text-text-3">live</div>
        </div>
      </div>
      <div className="mt-3 space-y-1.5">
        {host && <Bar label="Host CPU" value={host.cpu_percent} color="bg-sky-400" />}
        {gpu?.util_percent != null && <Bar label="GPU" value={gpu.util_percent} color="bg-violet-400" />}
        {gpu?.encoder_percent != null && (
          <Bar label="NVENC" value={gpu.encoder_percent} color="bg-[#76b900]" />
        )}
        {gpu?.decoder_percent != null && (
          <Bar label="NVDEC" value={gpu.decoder_percent} color="bg-emerald-600" />
        )}
        {gpu?.memory_used_mib != null && gpu.memory_total_mib && (
          <Bar
            label="VRAM"
            value={(100 * gpu.memory_used_mib) / gpu.memory_total_mib}
            color="bg-amber-400"
            text={`${(gpu.memory_used_mib / 1024).toFixed(1)} / ${(gpu.memory_total_mib / 1024).toFixed(0)} GB`}
          />
        )}
      </div>
      {working.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-1.5">
          {working.map((e) => (
            <span
              key={e.name}
              title={e.cuda_filters ? "Zero-copy: NVDEC → scale_cuda → NVENC" : undefined}
              className={cn(
                "rounded border px-1.5 py-0.5 font-mono text-[11px]",
                e.family === "cpu"
                  ? "border-bg-3 text-text-3"
                  : "border-[#76b900]/50 text-[#a3e635]",
              )}
            >
              {e.name}
              {e.cuda_filters && " ⚡"}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

function Bar({ label, value, color, text }: { label: string; value: number; color: string; text?: string }) {
  const v = Math.max(0, Math.min(100, value));
  return (
    <div className="flex items-center gap-2 text-xs">
      <span className="w-16 shrink-0 text-text-3">{label}</span>
      <div className="h-2 flex-1 overflow-hidden rounded-full bg-bg">
        <div className={cn("h-full rounded-full transition-all duration-700", color)} style={{ width: `${v}%` }} />
      </div>
      <span className="w-24 shrink-0 text-right font-mono tabular-nums text-text-2">
        {text ?? `${v.toFixed(0)}%`}
      </span>
    </div>
  );
}

// ── launcher ────────────────────────────────────────────────────────────────

function Launcher({
  caps,
  busy,
  onStart,
  onCompare,
}: {
  caps: Capabilities | undefined;
  busy: boolean;
  onStart: (b: SessionCreate) => void;
  onCompare: (b: SessionCreate) => void;
}): ReactNode {
  const [kind, setKind] = useState<SourceKind>("demo");
  const [input, setInput] = useState("");
  const [fps, setFps] = useState(60);
  const [ladder, setLadder] = useState<Ladder>("720p");
  const [codec, setCodec] = useState<Codec>("h264");
  const [encoder, setEncoder] = useState("auto");
  const [node, setNode] = useState<SessionCreate["node"]>("auto");

  const remoteOk = !!caps?.remote?.reachable;
  const anyGpu = !!caps?.gpu_encoding || !!caps?.remote?.capabilities?.gpu_encoding;
  const body = (): SessionCreate => ({
    source:
      kind === "demo"
        ? { kind, fps, height: 1080, vod: false }
        : kind === "media"
          ? { kind, path: input.trim(), fps: 60, height: 1080, vod: false }
          : { kind, url: input.trim(), fps: 60, height: 1080, vod: false },
    ladder,
    codec,
    encoder,
    node,
  });
  const ready = kind === "demo" || input.trim().length > 0;

  return (
    <section className="rounded-xl border border-bg-3 bg-bg-2 p-4">
      <h2 className="text-lg font-semibold text-text-1">Start a transcode</h2>
      <div className="mt-3 grid gap-3 md:grid-cols-6">
        <Field label="Source" className="md:col-span-2">
          <select value={kind} onChange={(e) => setKind(e.target.value as SourceKind)} className={selectCls}>
            <option value="demo">Test pattern (1080p, generated)</option>
            <option value="media" disabled={!caps?.media_library}>
              Media library file{caps?.media_library ? "" : " (not configured)"}
            </option>
            <option value="url">Stream URL / server path</option>
          </select>
        </Field>
        <Field label={kind === "demo" ? "Frame rate" : kind === "media" ? "File" : "URL"} className="md:col-span-2">
          {kind === "demo" ? (
            <select value={fps} onChange={(e) => setFps(Number(e.target.value))} className={selectCls}>
              <option value={60}>60 fps</option>
              <option value={30}>30 fps</option>
            </select>
          ) : (
            <input
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder={kind === "media" ? "movies/clip.mkv" : "https://… or /iptv/stream/…"}
              className={selectCls}
            />
          )}
        </Field>
        <Field label="Output">
          <select value={ladder} onChange={(e) => setLadder(e.target.value as Ladder)} className={selectCls}>
            <option value="720p">720p</option>
            <option value="1080p">1080p</option>
            <option value="480p">480p</option>
            <option value="abr">ABR 1080/720/480</option>
          </select>
        </Field>
        <Field label="Codec">
          <select value={codec} onChange={(e) => setCodec(e.target.value as Codec)} className={selectCls}>
            <option value="h264">H.264</option>
            <option value="hevc">HEVC</option>
            <option value="av1">AV1</option>
          </select>
        </Field>
        <Field label="Encoder" className="md:col-span-2">
          <select value={encoder} onChange={(e) => setEncoder(e.target.value)} className={selectCls}>
            <option value="auto">Auto (best available)</option>
            <option value="gpu" disabled={!anyGpu}>GPU</option>
            <option value="cpu">CPU</option>
          </select>
        </Field>
        {caps?.remote && (
          <Field label="Run on" className="md:col-span-2">
            <select value={node} onChange={(e) => setNode(e.target.value as SessionCreate["node"])} className={selectCls}>
              <option value="auto">Auto (GPU worker when needed)</option>
              <option value="local">This server</option>
              <option value="remote" disabled={!remoteOk}>
                {caps.remote.name}
                {remoteOk ? "" : " (offline)"}
              </option>
            </select>
          </Field>
        )}
        <div className="flex items-end gap-2 md:col-span-2">
          <button
            type="button"
            disabled={busy || !ready}
            onClick={() => onStart(body())}
            className="flex-1 rounded-md bg-accent px-4 py-2 text-sm font-medium text-white transition hover:bg-accent/90 disabled:opacity-50"
          >
            {busy ? "Starting…" : "Start"}
          </button>
          <button
            type="button"
            disabled={busy || !ready || !anyGpu}
            onClick={() => onCompare(body())}
            title={anyGpu ? "Same source, once on the CPU and once on the GPU" : "No GPU encoder available"}
            className="flex-1 rounded-md border border-[#76b900]/60 px-4 py-2 text-sm font-medium text-[#a3e635] transition hover:bg-[#76b900]/10 disabled:opacity-40"
          >
            CPU vs GPU
          </button>
        </div>
      </div>
    </section>
  );
}

const selectCls =
  "w-full rounded-md border border-bg-3 bg-bg px-3 py-2 text-sm text-text-1 focus:border-accent focus:outline-none disabled:opacity-50";

function Field({ label, className, children }: { label: string; className?: string; children: ReactNode }) {
  return (
    <label className={cn("block", className)}>
      <span className="mb-1 block text-[11px] font-medium uppercase tracking-wider text-text-3">{label}</span>
      {children}
    </label>
  );
}

// ── history + chart ─────────────────────────────────────────────────────────

interface NodeHistory {
  node: string;
  cpu: number[];
  gpu: number[];
  enc: number[];
}

function useHistory(stats: Stats | undefined): NodeHistory[] {
  const ref = useRef(new Map<string, NodeHistory>());
  const [, bump] = useState(0);
  const lastAt = useRef(0);
  useEffect(() => {
    if (!stats || stats.at === lastAt.current) return;
    lastAt.current = stats.at;
    for (const n of stats.nodes) {
      if (!n.reachable) continue;
      const h = ref.current.get(n.name) ?? { node: n.name, cpu: [], gpu: [], enc: [] };
      const g = n.gpus?.[0];
      h.cpu = [...h.cpu, n.host?.cpu_percent ?? 0].slice(-HISTORY);
      h.gpu = [...h.gpu, g?.util_percent ?? 0].slice(-HISTORY);
      h.enc = [...h.enc, g?.encoder_percent ?? 0].slice(-HISTORY);
      ref.current.set(n.name, h);
    }
    bump((x) => x + 1);
  }, [stats]);
  return [...ref.current.values()];
}

function Chart({ series }: { series: { name: string; color: string; values: number[] }[] }) {
  const w = 600;
  const h = 140;
  const path = (vals: number[]) =>
    vals
      .map((v, i) => {
        const x = (i / (HISTORY - 1)) * w;
        const y = h - (Math.max(0, Math.min(100, v)) / 100) * h;
        return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
  return (
    <div>
      <svg viewBox={`0 0 ${w} ${h}`} className="h-36 w-full rounded-md bg-bg" preserveAspectRatio="none">
        {[25, 50, 75].map((g) => (
          <line key={g} x1={0} x2={w} y1={h - (g / 100) * h} y2={h - (g / 100) * h} stroke="#ffffff10" />
        ))}
        {series.map((s) =>
          s.values.length > 1 ? (
            <path key={s.name} d={path(s.values)} fill="none" stroke={s.color} strokeWidth={2} vectorEffect="non-scaling-stroke" />
          ) : null,
        )}
      </svg>
      <div className="mt-1 flex gap-3 text-[11px] text-text-3">
        {series.map((s) => (
          <span key={s.name} className="flex items-center gap-1">
            <span className="inline-block h-2 w-2 rounded-full" style={{ background: s.color }} />
            {s.name} {s.values.length ? `${s.values[s.values.length - 1].toFixed(0)}%` : ""}
          </span>
        ))}
      </div>
    </div>
  );
}

// ── benchmark ───────────────────────────────────────────────────────────────

function BenchmarkCard({ report, loading }: { report: BenchReport | null; loading: boolean }): ReactNode {
  if (loading) return null;
  if (!report) {
    return (
      <section className="rounded-xl border border-dashed border-bg-3 p-4 text-sm text-text-3">
        <h2 className="text-lg font-semibold text-text-1">Benchmark</h2>
        <p className="mt-1">
          No benchmark yet. It ramps concurrent live 1080p60 transcodes on the CPU and on every
          GPU encoder until one can't keep real time, and records CPU, GPU, NVENC and VRAM at each
          step (~10 minutes).
        </p>
        <pre className="mt-3 overflow-x-auto rounded-md bg-bg p-3 font-mono text-xs text-text-2">
{`make bench                                   # Docker, Linux/macOS
.\\scripts\\windows\\teleflix.ps1 bench          # Docker, Windows
.\\scripts\\windows\\teleflix.ps1 bench-native   # bare-metal Windows`}
        </pre>
      </section>
    );
  }
  const best = Math.max(1, ...report.results.map((r) => r.max_streams));
  return (
    <section className="rounded-xl border border-bg-3 bg-bg-2 p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-lg font-semibold text-text-1">Benchmark</h2>
        <span className="text-xs text-text-3">
          {new Date(report.finished_at).toLocaleString()}
          {report.node && report.node !== "local" && ` · ran on ${report.node}`}
        </span>
      </div>
      {report.headline && (
        <p className="mt-2 rounded-md border-l-4 border-[#76b900] bg-bg px-3 py-2 text-sm text-text-1">
          {report.headline}
        </p>
      )}
      <div className="mt-4 space-y-2">
        {report.results.map((r) => (
          <div key={r.encoder} className="flex items-center gap-3 text-sm">
            <span className="w-36 shrink-0 font-mono text-xs text-text-2">{r.encoder}</span>
            <div className="h-6 flex-1 overflow-hidden rounded bg-bg">
              <div
                className={cn("flex h-full items-center px-2 text-xs font-semibold text-black", r.family === "cpu" ? "bg-sky-400" : "bg-[#76b900]")}
                style={{ width: `${Math.max(6, (100 * r.max_streams) / best)}%` }}
              >
                {r.max_streams}
              </div>
            </div>
            <span className="hidden w-48 shrink-0 text-xs text-text-3 sm:block">
              {r.uncapped_fps ? `${r.uncapped_fps} fps uncapped · ` : ""}
              {r.limited_by.replace(/_/g, " ")}
            </span>
          </div>
        ))}
        <div className="pt-1 text-[11px] text-text-3">
          Concurrent real-time 1080p60 → {report.ladder} streams. {report.machine.cpu}
          {report.machine.gpus[0] && ` · ${report.machine.gpus[0].name}`}
        </div>
      </div>
    </section>
  );
}
