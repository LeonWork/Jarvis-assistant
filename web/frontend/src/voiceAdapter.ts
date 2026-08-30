import { createVoiceSession, type RealtimeVoiceAdapter } from "@assistant-ui/react";
import { socket, mute } from "./ws";

// Custom RealtimeVoiceAdapter wrapping the EXISTING backend WebSocket.
//
// We deliberately do NOT use assistant-ui's built-in ElevenLabs adapter: STT
// (Deepgram Nova-2) and TTS (ElevenLabs) already run server-side in Jarvis'
// conversation loop, and audio never flows browser-to-provider. This adapter is
// therefore a thin state bridge: it reports the mode/volume the backend already
// computes so the orb animates, and routes mute through the existing gate.
//
// assistant-ui's voice Mode is only "listening" | "speaking". Jarvis also has
// "thinking" and "idle" — those richer states drive the orb directly from the
// voice_state WS events (see Orb.tsx / voiceState store); here we map the two
// states assistant-ui understands so useVoiceState()/the mic control behave.
export const jarvisVoiceAdapter: RealtimeVoiceAdapter = {
  connect: ({ abortSignal }) =>
    createVoiceSession({ abortSignal }, async (helpers) => {
      helpers.setStatus({ type: "running" });

      const unsub = socket.subscribe((m) => {
        if (helpers.isDisposed()) return;
        if (m.type === "voice_state") {
          const state = m.state as string;
          if (state === "speaking") helpers.emitMode("speaking");
          else if (state === "listening" || state === "thinking" || state === "idle")
            helpers.emitMode("listening");
          if (typeof m.volume === "number") helpers.emitVolume(m.volume);
        }
      });

      const unsubMute = mute.subscribe(() => {
        /* keep the session's notion of mute in sync via controls below */
      });

      return {
        disconnect: () => {
          unsub();
          unsubMute();
        },
        mute: () => mute.setMuted(true),
        unmute: () => mute.setMuted(false),
      };
    }),
};
