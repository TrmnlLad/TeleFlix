// PIN screen for the public hostname (backend: app/middleware/pin_gate.py).
//
// On the LAN /auth/status says required=false and this renders children
// immediately. Through Cloudflare Tunnel the backend refuses every API call
// until POST /auth/pin sets the session cookie, so nothing below this gate is
// mounted (no profile fetches, no 401 noise) until the PIN is in.
//
// The real check is server-side; this screen is only the way to type it.

import { useCallback, useEffect, useState, type ReactNode } from "react";

import { cn } from "@/lib/cn";

type Status = { required: boolean; ok: boolean; locked_s: number; configured?: boolean; pin_length?: number };
type Phase = "checking" | "open" | "locked" | "disabled";

async function fetchStatus(): Promise<Status | null> {
  try {
    const r = await fetch("/auth/status", { credentials: "same-origin", cache: "no-store" });
    if (!r.ok || !(r.headers.get("content-type") ?? "").includes("json")) return null;
    return (await r.json()) as Status;
  } catch {
    return null;
  }
}

export function PinGate({ children }: { children: ReactNode }): ReactNode {
  const [phase, setPhase] = useState<Phase>("checking");
  const [length, setLength] = useState(5);
  const [lockedUntil, setLockedUntil] = useState(0);

  useEffect(() => {
    void fetchStatus().then((s) => {
      // An older backend without /auth (or a LAN-only Docker install): no gate.
      if (!s || !s.required || s.ok) return setPhase("open");
      if (s.configured === false) return setPhase("disabled");
      if (s.pin_length) setLength(s.pin_length);
      if (s.locked_s > 0) setLockedUntil(Date.now() + s.locked_s * 1000);
      setPhase("locked");
    });
  }, []);

  if (phase === "open") return <>{children}</>;
  if (phase === "checking") return <div className="min-h-screen bg-bg" />;
  return (
    <PinScreen
      disabled={phase === "disabled"}
      length={length}
      lockedUntil={lockedUntil}
      setLockedUntil={setLockedUntil}
      onUnlocked={() => setPhase("open")}
    />
  );
}

function PinScreen({
  disabled,
  length,
  lockedUntil,
  setLockedUntil,
  onUnlocked,
}: {
  disabled: boolean;
  length: number;
  lockedUntil: number;
  setLockedUntil: (t: number) => void;
  onUnlocked: () => void;
}): ReactNode {
  const [pin, setPin] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [shake, setShake] = useState(false);
  const [now, setNow] = useState(Date.now());

  const waitS = Math.max(0, Math.ceil((lockedUntil - now) / 1000));
  useEffect(() => {
    if (lockedUntil <= Date.now()) return;
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, [lockedUntil]);

  const submit = useCallback(
    async (value: string) => {
      if (busy || !value) return;
      setBusy(true);
      setError(null);
      try {
        const r = await fetch("/auth/pin", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pin: value }),
        });
        if (r.ok) return onUnlocked();
        const body = (await r.json().catch(() => ({}))) as { error?: { code?: string; retry_s?: number } };
        const retry = body.error?.retry_s ?? 0;
        if (retry > 0) {
          setLockedUntil(Date.now() + retry * 1000);
          setNow(Date.now());
        }
        setError(body.error?.code === "PIN_WRONG" ? "Wrong PIN" : body.error?.code === "PIN_LOCKED" ? null : "Couldn't check the PIN");
        setShake(true);
        window.setTimeout(() => setShake(false), 400);
        setPin("");
      } catch {
        setError("Can't reach TeleFlix");
      } finally {
        setBusy(false);
      }
    },
    [busy, onUnlocked, setLockedUntil],
  );

  const blocked = disabled || waitS > 0 || busy;
  const type = (d: string) => {
    if (blocked) return;
    const next = (pin + d).slice(0, 12);
    setPin(next);
    if (next.length >= length) void submit(next);
  };
  const back = () => setPin((p) => p.slice(0, -1));

  // Physical keyboards and TV remotes with number keys.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (/^[0-9]$/.test(e.key)) type(e.key);
      else if (e.key === "Backspace") back();
      else if (e.key === "Enter") void submit(pin);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  const message = disabled
    ? "Remote access isn't set up on this server."
    : waitS > 0
      ? `Too many tries. Try again in ${waitS >= 60 ? `${Math.ceil(waitS / 60)} min` : `${waitS}s`}.`
      : error ?? "Enter the PIN to continue";

  return (
    <div className="flex min-h-screen items-center justify-center bg-bg px-4 py-10">
      <div className="w-full max-w-xs text-center" role="dialog" aria-modal="true" aria-labelledby="pin-title">
        <div className="text-2xl font-black tracking-tight text-accent">TeleFlix</div>
        <h1 id="pin-title" className="sr-only">Enter PIN</h1>
        <p
          className={cn("mt-3 min-h-5 text-sm", error || waitS > 0 || disabled ? "text-red-400" : "text-text-3")}
          aria-live="polite"
        >
          {message}
        </p>

        <div className={cn("mt-6 flex justify-center gap-3", shake && "animate-[pin-shake_0.4s]")}>
          {Array.from({ length: Math.max(length, pin.length) }, (_, i) => (
            <span
              key={i}
              className={cn(
                "h-3.5 w-3.5 rounded-full border-2 transition",
                i < pin.length ? "border-accent bg-accent" : "border-bg-3",
              )}
            />
          ))}
        </div>

        <div className="mt-8 grid grid-cols-3 gap-3">
          {["1", "2", "3", "4", "5", "6", "7", "8", "9"].map((d) => (
            <Key key={d} onClick={() => type(d)} disabled={blocked}>
              {d}
            </Key>
          ))}
          <span />
          <Key onClick={() => type("0")} disabled={blocked}>
            0
          </Key>
          <Key onClick={back} disabled={blocked || !pin} label="Delete">
            ⌫
          </Key>
        </div>
      </div>
      <style>{`@keyframes pin-shake{0%,100%{transform:translateX(0)}20%,60%{transform:translateX(-8px)}40%,80%{transform:translateX(8px)}}`}</style>
    </div>
  );
}

function Key({
  children,
  onClick,
  disabled,
  label,
}: {
  children: ReactNode;
  onClick: () => void;
  disabled: boolean;
  label?: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      aria-label={label}
      className="aspect-square rounded-full border border-bg-3 bg-bg-2 text-2xl font-medium text-text-1 transition hover:border-text-3 focus:border-accent focus:outline-none active:scale-95 active:bg-bg-3 disabled:opacity-40"
    >
      {children}
    </button>
  );
}
