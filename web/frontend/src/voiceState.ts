import { socket, type ServerMessage } from "./ws";

// Orb state store. assistant-ui's voice Mode is only listening/speaking, so the
// orb reads this richer 4-state store instead. It is driven authoritatively by
// the backend `voice_state` broadcasts (real VAD / conversation-loop states);
// when those are absent (e.g. a purely typed chat turn that never invokes TTS)
// it falls back to inferring state from typing + message events, matching the
// legacy HUD's behaviour so the orb still animates.

export type OrbState = "idle" | "listening" | "thinking" | "speaking";
type Snap = { state: OrbState; volume: number };

let state: OrbState = "idle";
let volume = 0;
let lastVoiceStateTs = 0;
let speakTimer: number | null = null;

const subs = new Set<() => void>();
// Fresh object each commit so useSyncExternalStore's identity check fires.
let snapshot: Snap = { state, volume };

function commit(next: OrbState, vol?: number) {
  state = next;
  if (typeof vol === "number") volume = vol;
  else if (next === "idle") volume = 0;
  snapshot = { state, volume };
  subs.forEach((s) => s());
}

function clearSpeakTimer() {
  if (speakTimer != null) {
    window.clearTimeout(speakTimer);
    speakTimer = null;
  }
}

// Have we heard an authoritative backend voice_state recently? If so, don't let
// the message/typing fallbacks fight it.
function backendDriving() {
  return Date.now() - lastVoiceStateTs < 15000;
}

socket.subscribe((m: ServerMessage) => {
  if (m.type === "voice_state") {
    lastVoiceStateTs = Date.now();
    clearSpeakTimer();
    const s = m.state as OrbState;
    commit(s, typeof m.volume === "number" ? (m.volume as number) : undefined);
    return;
  }

  if (backendDriving()) return; // backend states win; skip inference

  if (m.type === "typing") {
    if (m.active) commit("thinking");
    else if (state === "thinking") commit("idle");
    return;
  }

  if (m.type === "message") {
    if (m.role === "user") {
      commit("thinking");
    } else if (m.role === "jarvis") {
      const text = String(m.content ?? "");
      // speak duration ~ reading time; floor/ceil so it always animates briefly
      const dur = Math.min(12000, Math.max(2500, text.length * 55));
      commit("speaking");
      clearSpeakTimer();
      speakTimer = window.setTimeout(() => {
        if (!backendDriving()) commit("idle");
      }, dur);
    }
  }
});

export const voiceStore = {
  subscribe(cb: () => void) {
    subs.add(cb);
    return () => subs.delete(cb);
  },
  getSnapshot() {
    return snapshot;
  },
};
