# JARVIS — Personal AI Assistant

Your personal AI assistant. Runs on your Mac, controls your devices, manages your life.

---

## Quick Start

### 1. Clone and setup
```bash
cd jarvis
chmod +x setup.sh
./setup.sh
```

### 2. Add your API keys to `.env`
```
USER_NAME=YourName
ANTHROPIC_API_KEY=your_key_here
OPENAI_API_KEY=your_key_here
JARVIS_LLM_PROVIDER=openai
ELEVENLABS_API_KEY=your_key_here
ELEVENLABS_VOICE_ID=your_voice_id_here
```

### 3. Run setup wizard
```bash
source venv/bin/activate
python main.py --setup
```

### 4. Start Jarvis
```bash
# Text mode
python main.py

# Voice mode (say "Jarvis" to activate)
python main.py --voice
```

---

## What Jarvis Can Do (Phase 1)

### Computer Control
- "Open Roblox"
- "Close Spotify"
- "Volume up / down / mute"
- "Next song / previous song"
- "Lock screen"
- "Take a screenshot"
- "System info"
- "Open [any app]"

### Memory
- "Remember that [fact]"
- "What do you know about me?"
- Automatically learns from conversations

### General Intelligence
- Research and analysis
- Planning and advice
- Any question answered

---

## Project Structure

```
jarvis/
├── main.py                 # Start here
├── config/
│   └── config.py           # All settings — change brain device here
├── core/
│   ├── jarvis.py           # Brain — GPT primary, Claude fallback
│   └── personality.py      # How Jarvis speaks and thinks
├── memory/
│   ├── memory.py           # SQLite memory system
│   └── jarvis.db           # Your personal memory (auto-created)
├── voice/
│   ├── listener.py         # Whisper speech-to-text
│   └── speaker.py          # ElevenLabs / Mac TTS
├── agents/
│   └── mac_agent.py        # Mac computer control
├── tools/                  # Integrations (Gmail, Calendar etc — Phase 2+)
├── .env                    # Your API keys (never commit this)
└── requirements.txt        # Dependencies
```

---

## Model routing

Jarvis is GPT-first across conversation, self-coding, classifiers, vision,
research, semantic memory, browser-use, and desktop Computer Use. The default
tiers are `gpt-5.6-sol`, `gpt-5.6-terra`, and `gpt-5.6-luna`. Matching Claude
models are retained only as automatic fallbacks.

Set `JARVIS_LLM_PROVIDER=anthropic` for an emergency global rollback. The older
`JARVIS_BRAIN_PROVIDER` and `JARVIS_SELF_CODER_PROVIDER` switches remain as
narrow compatibility overrides.

See [docs/gpt-first-validation.md](docs/gpt-first-validation.md) for the live
validation checklist to run after adding OpenAI credits.

---

## Migrating to PC Later

When you're ready to move Jarvis to your Windows PC:

1. Copy the `jarvis/` folder to your PC
2. Copy `memory/jarvis.db` (your memories move with you)
3. Change one line in `config/config.py`:
```python
JARVIS_BRAIN = "windows"  # was "mac"
```
4. Run `python main.py` on your PC

That's it. Jarvis picks up exactly where it left off.

---

## Phases

| Phase | Feature | Status |
|-------|---------|--------|
| 1 | Core brain + memory + voice | ✅ Built |
| 2 | Gmail + Calendar | 🔜 Next |
| 3 | Web research + briefings | 🔜 |
| 4 | Full Mac control | 🔜 |
| 5 | iPhone app | 🔜 |
| 6 | CarPlay | 🔜 |
| 7 | Phone data access | 🔜 |
| 8 | Net worth + Excel | 🔜 |
| 9 | PC control + migration | 🔜 |
| 10 | Financial tools | 🔒 Locked |

---

## Getting Your ElevenLabs Voice ID

1. Go to elevenlabs.io
2. Browse voices or clone your own
3. Click a voice → copy the Voice ID
4. Paste into your `.env` as `ELEVENLABS_VOICE_ID`

Recommended voice for Jarvis feel: **Adam** or **Daniel** (British, calm)
