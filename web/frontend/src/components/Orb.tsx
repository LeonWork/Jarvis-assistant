import { useEffect, useRef, useSyncExternalStore } from "react";
import { voiceStore, type OrbState } from "../voiceState";
import { mute } from "../ws";

const LABEL: Record<OrbState, string> = {
  idle: "STANDING BY",
  listening: "LISTENING",
  thinking: "PROCESSING",
  speaking: "SPEAKING",
};

const COLOR: Record<OrbState, string> = {
  idle: "#2bd6ff",
  listening: "#39ffd0",
  thinking: "#ffb020",
  speaking: "#2bd6ff",
};

export function Orb() {
  const snap = useSyncExternalStore(voiceStore.subscribe, voiceStore.getSnapshot);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const muted = useMuted();

  // arc-reactor style canvas: rotating rings that intensify with state/volume
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d")!;
    let raf = 0;
    const start = performance.now();

    const draw = (now: number) => {
      const dpr = window.devicePixelRatio || 1;
      const size = 260;
      if (canvas.width !== size * dpr) {
        canvas.width = size * dpr;
        canvas.height = size * dpr;
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, size, size);
      const cx = size / 2;
      const cy = size / 2;
      const t = (now - start) / 1000;
      const color = COLOR[snap.state];
      const active = snap.state !== "idle";
      const vol = Math.min(1, Math.max(0, snap.volume));
      const pulse =
        snap.state === "speaking"
          ? 0.5 + 0.5 * Math.abs(Math.sin(t * 6))
          : snap.state === "listening"
            ? 0.35 + 0.65 * vol
            : snap.state === "thinking"
              ? 0.4 + 0.3 * Math.abs(Math.sin(t * 3))
              : 0.25 + 0.1 * Math.sin(t * 1.5);

      // outer rotating ticks
      const rings = 3;
      for (let r = 0; r < rings; r++) {
        const radius = 60 + r * 22;
        const ticks = 36 + r * 12;
        ctx.save();
        ctx.translate(cx, cy);
        ctx.rotate((t * (active ? 0.6 : 0.15) * (r % 2 ? -1 : 1)) % (Math.PI * 2));
        for (let i = 0; i < ticks; i++) {
          const a = (i / ticks) * Math.PI * 2;
          const len = 4 + (i % 3 === 0 ? 6 : 0);
          ctx.beginPath();
          ctx.moveTo(Math.cos(a) * radius, Math.sin(a) * radius);
          ctx.lineTo(Math.cos(a) * (radius + len), Math.sin(a) * (radius + len));
          ctx.strokeStyle = color;
          ctx.globalAlpha = 0.25 + 0.4 * pulse * (1 - r * 0.2);
          ctx.lineWidth = 1.5;
          ctx.stroke();
        }
        ctx.restore();
      }

      // core glow
      const coreR = 34 * (1 + 0.18 * pulse);
      const grad = ctx.createRadialGradient(cx, cy, 2, cx, cy, coreR);
      grad.addColorStop(0, color);
      grad.addColorStop(0.6, color + "66");
      grad.addColorStop(1, "transparent");
      ctx.globalAlpha = 0.85;
      ctx.fillStyle = grad;
      ctx.beginPath();
      ctx.arc(cx, cy, coreR, 0, Math.PI * 2);
      ctx.fill();
      ctx.globalAlpha = 1;

      raf = requestAnimationFrame(draw);
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, [snap.state, snap.volume]);

  return (
    <div className="orb-wrap">
      <button
        className={`orb ${muted ? "muted" : ""}`}
        onClick={() => mute.toggle()}
        title={muted ? "Muted — click to unmute" : "Click to mute"}
        aria-label="Toggle mute"
      >
        <canvas ref={canvasRef} width={260} height={260} />
        {muted && <span className="orb-mute-x">MUTED</span>}
      </button>
      <div className="orb-label" style={{ color: COLOR[snap.state] }}>
        {LABEL[snap.state]}
      </div>
    </div>
  );
}

function useMuted(): boolean {
  return useSyncExternalStore(
    (cb) => mute.subscribe(cb),
    () => mute.isMuted(),
  );
}
