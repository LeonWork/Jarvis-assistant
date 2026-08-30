import { useEffect, useState } from "react";

// Faithful port of the legacy HUD's live panels. Same backend endpoints, same
// data — just rendered in React so nothing in use is dropped in the migration.

function usePoll<T>(url: string, ms: number): T | null {
  const [data, setData] = useState<T | null>(null);
  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const r = await fetch(url);
        if (r.ok && alive) setData(await r.json());
      } catch {
        /* keep last good value */
      }
    };
    load();
    const iv = window.setInterval(load, ms);
    return () => {
      alive = false;
      window.clearInterval(iv);
    };
  }, [url, ms]);
  return data;
}

type Stats = {
  battery_percent?: number;
  battery_charging?: boolean;
  cpu_percent?: number;
  ram_percent?: number;
  ram_used_gb?: number;
  ram_total_gb?: number;
  disk_percent?: number;
  time?: string;
  date?: string;
  weather_temp?: number | null;
  weather_desc?: string;
  spotify_track?: string;
  spotify_artist?: string;
  spotify_playing?: boolean;
  next_event_title?: string;
  next_event_time?: string;
  next_event_today?: boolean;
  session_tokens?: number;
  session_cost?: number;
};

type Status = { mode?: string; muted?: boolean; browser?: { active?: boolean; url?: string } };
type AgendaEvent = { title?: string; time?: string; all_day?: boolean };
type Business = { next_move?: string; missions?: unknown[]; tasks?: unknown[]; opportunities?: unknown[] };

function Bar({ label, pct, warn }: { label: string; pct?: number; warn?: number }) {
  const v = Math.max(0, Math.min(100, pct ?? 0));
  const hot = warn != null && v >= warn;
  return (
    <div className="stat-row">
      <span className="stat-label">{label}</span>
      <span className="stat-bar">
        <span className={`stat-fill ${hot ? "hot" : ""}`} style={{ width: `${v}%` }} />
      </span>
      <span className="stat-val">{Math.round(v)}%</span>
    </div>
  );
}

export function TopBar() {
  const s = usePoll<Stats>("/api/stats", 5000);
  const st = usePoll<Status>("/api/status", 4000);
  return (
    <div className="topbar">
      <div className="topbar-clock">
        <div className="clock-time">{s?.time ?? "—"}</div>
        <div className="clock-date">{s?.date ?? ""}</div>
      </div>
      <div className="topbar-weather">
        {s?.weather_temp != null ? `${Math.round(s.weather_temp)}° ${s.weather_desc ?? ""}` : ""}
      </div>
      <div className="topbar-mode">
        <span className="chip">{(st?.mode ?? "idle").toUpperCase()} MODE</span>
        {st?.muted && <span className="chip warn">MUTED</span>}
        {st?.browser?.active && <span className="chip live">BROWSER</span>}
      </div>
    </div>
  );
}

export function SystemPanel() {
  const s = usePoll<Stats>("/api/stats", 5000);
  return (
    <div className="panel">
      <div className="panel-title">SYSTEM</div>
      <Bar label="CPU" pct={s?.cpu_percent} warn={85} />
      <Bar label="RAM" pct={s?.ram_percent} warn={90} />
      <Bar label="DISK" pct={s?.disk_percent} warn={90} />
      <div className="stat-row">
        <span className="stat-label">BATT</span>
        <span className="stat-val wide">
          {s?.battery_percent != null ? `${s.battery_percent}%` : "—"}
          {s?.battery_charging ? " ⚡" : ""}
        </span>
      </div>
      <div className="stat-row">
        <span className="stat-label">TOKENS</span>
        <span className="stat-val wide">
          {(s?.session_tokens ?? 0).toLocaleString()} · ${(s?.session_cost ?? 0).toFixed(3)}
        </span>
      </div>
    </div>
  );
}

export function NowPlaying() {
  const s = usePoll<Stats>("/api/stats", 5000);
  if (!s?.spotify_track) return null;
  return (
    <div className="panel">
      <div className="panel-title">{s.spotify_playing ? "♪ NOW PLAYING" : "♪ PAUSED"}</div>
      <div className="np-track">{s.spotify_track}</div>
      <div className="np-artist">{s.spotify_artist}</div>
    </div>
  );
}

export function AgendaPanel() {
  const a = usePoll<{ events: AgendaEvent[] }>("/api/agenda", 60000);
  const events = a?.events ?? [];
  return (
    <div className="panel">
      <div className="panel-title">TODAY</div>
      {events.length === 0 && <div className="panel-dim">No events today.</div>}
      {events.map((ev, i) => (
        <div key={i} className="agenda-row">
          <span className="agenda-time">{ev.all_day ? "all day" : ev.time}</span>
          <span className="agenda-title">{ev.title}</span>
        </div>
      ))}
    </div>
  );
}

export function BusinessPanel() {
  const b = usePoll<Business>("/api/business", 30000);
  if (!b || (!b.next_move && !(b.missions?.length || b.tasks?.length))) return null;
  return (
    <div className="panel">
      <div className="panel-title">BUSINESS</div>
      {b.next_move && <div className="biz-move">{b.next_move}</div>}
      <div className="biz-counts">
        <span>{b.missions?.length ?? 0} missions</span>
        <span>{b.tasks?.length ?? 0} tasks</span>
        <span>{b.opportunities?.length ?? 0} opps</span>
      </div>
    </div>
  );
}
