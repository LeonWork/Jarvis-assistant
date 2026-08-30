import { useEffect, useRef, useState } from "react";
import {
  useExternalStoreRuntime,
  type AppendMessage,
  type ThreadMessageLike,
} from "@assistant-ui/react";
import { socket, type ServerMessage } from "./ws";
import { jarvisVoiceAdapter } from "./voiceAdapter";

// The Thread's messages come from the backend over /ws. Every user utterance
// (voice OR typed) and every Jarvis reply is broadcast as a `message` event, so
// the external store is the single source of truth for the transcript — we do
// NOT also pipe voice transcripts through the adapter's onTranscript, which
// would double-render them. Typed messages we send are optimistically appended
// (the backend excludes the sender from its own echo).

export type JarvisMessage = {
  id: string;
  role: "user" | "assistant";
  text: string;
};

const convertMessage = (m: JarvisMessage): ThreadMessageLike => ({
  id: m.id,
  role: m.role,
  content: [{ type: "text", text: m.text }],
});

const uid = () =>
  typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : String(Math.random()).slice(2);

function extractText(message: AppendMessage): string {
  return message.content
    .map((p) => (p.type === "text" ? p.text : ""))
    .join("")
    .trim();
}

export function useJarvisRuntime() {
  const [messages, setMessages] = useState<JarvisMessage[]>([]);
  const [isRunning, setIsRunning] = useState(false);
  const seenInitial = useRef(false);
  // id of the bubble currently being streamed into, if any
  const streamingId = useRef<string | null>(null);

  useEffect(() => {
    const unsub = socket.subscribe((m: ServerMessage) => {
      if (m.type === "message") {
        const role = m.role === "jarvis" ? "assistant" : "user";
        const text = String(m.content ?? "");
        if (!text.trim()) return;
        // The connect greeting is re-sent on every reconnect — show it once.
        if (m.initial) {
          if (seenInitial.current) return;
          seenInitial.current = true;
        }
        setMessages((prev) => {
          // guard against the backend's cross-pipeline duplicates
          const last = prev[prev.length - 1];
          if (last && last.role === role && last.text === text) return prev;
          return [...prev, { id: uid(), role, text }];
        });
        if (role === "assistant") setIsRunning(false);
      } else if (m.type === "message_start") {
        // Local conversational tier: a reply can take 60s+, so it is streamed.
        // Open ONE assistant bubble and append deltas into it — a `message` per
        // chunk would push a separate bubble per token.
        const id = String(m.id ?? uid());
        streamingId.current = id;
        setMessages((prev) => [...prev, { id, role: "assistant", text: "" }]);
      } else if (m.type === "message_delta") {
        const id = String(m.id ?? "");
        const chunk = String(m.chunk ?? "");
        if (!chunk) return;
        setMessages((prev) =>
          prev.map((msg) => (msg.id === id ? { ...msg, text: msg.text + chunk } : msg)),
        );
      } else if (m.type === "message_end") {
        // Replace with the canonical text. Two reasons: progress chrome (e.g. the
        // "searching…" line) should not survive into the transcript, and the
        // backend still broadcasts a normal `message` afterwards — the dedup
        // guard above only suppresses it if the bubble text matches EXACTLY.
        const id = String(m.id ?? "");
        const finalText = String(m.content ?? "");
        streamingId.current = null;
        setMessages((prev) =>
          prev
            .map((msg) => (msg.id === id ? { ...msg, text: finalText } : msg))
            .filter((msg) => msg.text.trim() !== ""),
        );
        setIsRunning(false);
      } else if (m.type === "typing") {
        setIsRunning(Boolean(m.active));
      }
    });
    return unsub;
  }, []);

  const onNew = async (message: AppendMessage) => {
    const text = extractText(message);
    if (!text) return;
    // optimistic append — backend excludes us from its echo of this user turn
    setMessages((prev) => [...prev, { id: uid(), role: "user", text }]);
    setIsRunning(true);
    socket.sendCommand(text);
  };

  // No setMessages: we don't use branch editing/switching — the backend is the
  // source of truth and we append locally. onNew handles user sends.
  return useExternalStoreRuntime<JarvisMessage>({
    messages,
    isRunning,
    convertMessage,
    onNew,
    adapters: { voice: jarvisVoiceAdapter },
  });
}
