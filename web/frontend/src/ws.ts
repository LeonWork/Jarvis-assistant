// Single shared WebSocket to the existing FastAPI backend (/ws).
//
// This wraps the SAME connection and message protocol the legacy HUD used — we
// are not introducing a new backend or a new transport. Everything (the voice
// adapter, the chat runtime, the orb, the dashboard panels) subscribes here.
//
// Server → client message `type`s we consume:
//   message      {role:"user"|"jarvis", content, source, timestamp, initial?}
//   message_start {id, role:"jarvis", timestamp}   streamed reply opens a bubble
//   message_delta {id, chunk}                      appended into that bubble
//   message_end   {id, content, model}             canonical text replaces it
//   typing       {active:boolean}
//   voice_state  {state:"idle"|"listening"|"thinking"|"speaking", volume?:number}  (NEW, backend-added)
//   mute_state   {muted:boolean}
//   mode_change  {mode, context}
//   confirm/searching/notify/... (forwarded to subscribers; unused here today)
//
// Client → server:
//   {message:"..."}        a chat/voice command
//   {type:"mute_toggle"}   toggle UI mute

export type ServerMessage = {
  type: string;
  [k: string]: unknown;
};

type Listener = (msg: ServerMessage) => void;

class JarvisSocket {
  private ws: WebSocket | null = null;
  private listeners = new Set<Listener>();
  private reconnectTimer: number | null = null;
  private queue: string[] = [];
  public connected = false;

  constructor() {
    this.connect();
  }

  private url(): string {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    // Loopback is auth-exempt on the backend; on the LAN a ?token= would be
    // appended, mirroring the legacy HUD. Left tokenless for the desktop HUD.
    return `${proto}://${location.host}/ws`;
  }

  private connect() {
    try {
      this.ws = new WebSocket(this.url());
    } catch {
      this.scheduleReconnect();
      return;
    }
    this.ws.onopen = () => {
      this.connected = true;
      this.emit({ type: "__open" });
      while (this.queue.length && this.ws?.readyState === WebSocket.OPEN) {
        this.ws.send(this.queue.shift()!);
      }
    };
    this.ws.onclose = () => {
      this.connected = false;
      this.emit({ type: "__close" });
      this.scheduleReconnect();
    };
    this.ws.onerror = () => {
      try {
        this.ws?.close();
      } catch {
        /* noop */
      }
    };
    this.ws.onmessage = (e) => {
      let data: ServerMessage;
      try {
        data = JSON.parse(e.data);
      } catch {
        return;
      }
      this.emit(data);
    };
  }

  private scheduleReconnect() {
    if (this.reconnectTimer != null) return;
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, 1500);
  }

  private emit(msg: ServerMessage) {
    for (const l of this.listeners) {
      try {
        l(msg);
      } catch {
        /* a bad subscriber must not break the socket */
      }
    }
  }

  subscribe(l: Listener): () => void {
    this.listeners.add(l);
    return () => this.listeners.delete(l);
  }

  sendRaw(obj: unknown) {
    const s = JSON.stringify(obj);
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(s);
    } else {
      this.queue.push(s);
    }
  }

  sendCommand(text: string) {
    this.sendRaw({ message: text });
  }
}

export const socket = new JarvisSocket();

// ── Mute: the backend only exposes a *toggle*, but callers want explicit
// set-muted semantics. Track the server-authoritative mute state (from
// mute_state broadcasts) and only send a toggle when it actually needs to flip.
class MuteController {
  private muted = false;
  private subs = new Set<(m: boolean) => void>();

  constructor() {
    socket.subscribe((m) => {
      if (m.type === "mute_state" && typeof m.muted === "boolean") {
        this.muted = m.muted;
        this.subs.forEach((s) => s(this.muted));
      }
    });
  }

  isMuted() {
    return this.muted;
  }

  subscribe(cb: (m: boolean) => void) {
    this.subs.add(cb);
    return () => this.subs.delete(cb);
  }

  setMuted(next: boolean) {
    if (next === this.muted) return;
    socket.sendRaw({ type: "mute_toggle" });
  }

  toggle() {
    socket.sendRaw({ type: "mute_toggle" });
  }
}

export const mute = new MuteController();
