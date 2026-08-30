import { ThreadPrimitive, MessagePrimitive, ComposerPrimitive } from "@assistant-ui/react";

// Minimal styled Thread built on assistant-ui primitives (no Tailwind / shadcn
// registry dependency — plain CSS in styles.css). Renders the same transcript
// the voice interaction produces, plus a text composer that sends over the same
// /ws channel the legacy HUD used.

function UserMessage() {
  return (
    <MessagePrimitive.Root className="msg msg-user">
      <div className="msg-role">You</div>
      <div className="msg-body">
        <MessagePrimitive.Parts />
      </div>
    </MessagePrimitive.Root>
  );
}

function AssistantMessage() {
  return (
    <MessagePrimitive.Root className="msg msg-assistant">
      <div className="msg-role">JARVIS</div>
      <div className="msg-body">
        <MessagePrimitive.Parts />
      </div>
    </MessagePrimitive.Root>
  );
}

export function ChatThread() {
  return (
    <ThreadPrimitive.Root className="thread">
      <ThreadPrimitive.Viewport className="thread-viewport">
        <ThreadPrimitive.Empty>
          <div className="thread-empty">Systems online. What do you need?</div>
        </ThreadPrimitive.Empty>
        <ThreadPrimitive.Messages
          components={{ UserMessage, AssistantMessage }}
        />
      </ThreadPrimitive.Viewport>

      <ComposerPrimitive.Root className="composer">
        <ComposerPrimitive.Input
          className="composer-input"
          placeholder="Type a command…"
          autoFocus
        />
        <ComposerPrimitive.Send className="composer-send">Send</ComposerPrimitive.Send>
      </ComposerPrimitive.Root>
    </ThreadPrimitive.Root>
  );
}
