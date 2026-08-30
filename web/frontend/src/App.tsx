import { useEffect } from "react";
import { AssistantRuntimeProvider, useVoiceControls } from "@assistant-ui/react";
import { useJarvisRuntime } from "./runtime";
import { Orb } from "./components/Orb";
import { ChatThread } from "./components/ChatThread";
import { ApprovalsPanel } from "./components/ApprovalsPanel";
import {
  TopBar,
  SystemPanel,
  NowPlaying,
  AgendaPanel,
  BusinessPanel,
} from "./components/Dashboard";

// Starts the voice session so the RealtimeVoiceAdapter is connected (drives
// useVoiceState / the mic control). Orb animation reads the richer voiceStore,
// but connecting keeps assistant-ui's voice runtime in sync.
function VoiceAutoConnect() {
  const { connect } = useVoiceControls();
  useEffect(() => {
    try {
      connect();
    } catch {
      /* adapter always configured; ignore double-connect races */
    }
  }, [connect]);
  return null;
}

function Layout() {
  return (
    <div className="hud">
      <TopBar />
      <div className="hud-main">
        <aside className="hud-left">
          <SystemPanel />
          <AgendaPanel />
          <NowPlaying />
          <BusinessPanel />
        </aside>
        <section className="hud-center">
          <Orb />
          <ChatThread />
        </section>
        <aside className="hud-right">
          <ApprovalsPanel />
        </aside>
      </div>
    </div>
  );
}

export default function App() {
  const runtime = useJarvisRuntime();
  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <VoiceAutoConnect />
      <Layout />
    </AssistantRuntimeProvider>
  );
}
