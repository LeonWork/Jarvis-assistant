# Jarvis — Personal AI Assistant

A voice-first, Mac-native personal assistant modeled after the Iron Man AI. Jarvis runs
as a local Python/FastAPI backend, uses Claude as its sole reasoning backbone, and
integrates with Gmail, Calendar, your Mac, and a live voice pipeline — with a roadmap
toward becoming a proper multi-user product.

---

## What Jarvis actually does today

- **Voice conversation** — Deepgram Flux for speech-to-text, ElevenLabs for
  natural-sounding replies, wake-word activation ("hey Jarvis").
- **Gmail + Calendar** — reads and summarizes your inbox, manages your schedule.
- **Mac control** — opens apps, manages windows, runs macros you record once and
  replay later, with an accessibility-first approach to finding UI elements
  reliably (not just fragile screen coordinates).
- **Browser agent** — can navigate and act on websites on your behalf.
- **Deep research** — multi-source research and briefings, not just a single
  web search.
- **Semantic memory** — remembers facts about you and your conversations over
  time, not just within a single session.
- **Self-coding** — Jarvis can read its own codebase and propose/implement
  changes to itself, gated behind an approval system before anything executes.
- **Smart model routing** — uses cheaper/faster models for simple tasks and
  escalates to more capable ones only when a task needs it.

Everything that touches your accounts, your Mac, or your files goes through a
unified approval gate — nothing sensitive runs without your sign-off.

---

## Architecture

```
jarvis/
├── main.py                    # Entry point
├── jarvis_ctl.sh              # Start / stop / restart, and the LAN opt-in toggle
├── config/
│   └── config.py              # All settings — models, hosts, feature flags
├── core/                      # Reasoning loop, planning, orchestration
├── memory/                    # SQLite short-term memory + semantic memory (Mem0)
├── voice/                     # Deepgram STT, ElevenLabs / Mac TTS, wake word
├── agents/                    # Mac control, the control agent, self-coder
├── tools/                     # Gmail, Calendar, browser-use, research, macros
├── web/                       # FastAPI server + local HUD (React frontend)
├── mac_bridge/                # Objective-C helper — global hotkeys, screen capture
├── prompts/                   # Externalized prompt files (e.g. the control agent)
├── scripts/                   # Build/install helpers and diagnostic probes
├── evals/                     # Eval harness, golden set, benchmarks
├── infra/                     # Optional self-hosted services (Langfuse tracing)
├── docs/                      # Design notes and specs, plus implementation-notes/
├── tests/                     # Test suite
├── .env.example               # Copy to .env and fill in your own keys
└── requirements*.txt          # Dependencies (some isolated per-feature venvs)
```

---

## Quick start

### 1. Clone and set up

```bash
git clone <this-repo-url> jarvis
cd jarvis
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Some features (browser agent, deep research) run in their own isolated virtual
environments — check the relevant `requirements-*.txt` files if you want those
enabled.

### 2. Configure your environment

```bash
cp .env.example .env
```

Fill in `.env` with your own API keys — at minimum `ANTHROPIC_API_KEY`. Gmail
and Calendar require a Google Cloud OAuth client (see below); voice requires
Deepgram and ElevenLabs keys.

### 3. Google OAuth setup (for Gmail + Calendar)

1. Create an OAuth 2.0 Client ID (Desktop app type) in the
   [Google Cloud Console](https://console.cloud.google.com/apis/credentials).
2. Download the credentials JSON and save it as `config/google_credentials.json`.
3. Run `python tools/auth_google.py` and complete the consent flow in your
   browser — this generates `config/google_token.json`.

Both of these files are gitignored and should never be committed.

### 4. Run Jarvis

```bash
./jarvis_ctl.sh restart
```

This starts the FastAPI backend and (on macOS) an accompanying Mac bridge
process. By default it binds to `127.0.0.1` only. To expose it on your local
network, use `./jarvis_ctl.sh lan on` — this is an explicit opt-in, not the
default.

---

## Security notes

- Jarvis defaults to loopback-only (`127.0.0.1`) — it does not expose itself
  to your LAN unless you explicitly turn that on.
- All destructive or sensitive actions (sending email, running Mac automation
  macros, self-modifying code) go through a unified approval gate.
- Never commit `.env`, `config/google_credentials.json`,
  `config/google_token.json`, `config/.spotify_cache`, or anything under
  `memory/` — these are all gitignored by default. If you fork this project,
  double-check your own `.gitignore` before your first commit.

---

## Status

This is an actively evolving personal project, not a polished consumer
product. Expect rough edges, in-progress features, and architecture that's
still being refined. Contributions, forks, and issues are welcome, but there's
no stability guarantee on internal APIs yet.
