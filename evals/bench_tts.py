"""
TTS LATENCY BENCHMARK — measured, not quoted.

Answers three questions that the voice-bundle upgrade turns on, and deliberately
keeps them separate, because conflating them is how you end up switching vendors
to fix your own bug:

  1. VENDOR   — how fast does each provider return its first audio byte?
                (raw POST, no Jarvis code in the path at all)
  2. PIPELINE — how fast does Jarvis actually start *playing* audio?
                (drives the real JarvisSpeaker path via voice_latency marks)
  3. THE GAP  — pipeline minus vendor = latency we inflicted on ourselves.

The gap is the interesting number. speaker._fetch_el_chunk drains the ENTIRE
response into a bytearray before returning a single byte to the player, so the
`stream=True` on the request is decorative and playback of sentence 1 cannot
begin until sentence 1 is fully synthesised.

No microphone required — this measures the TTS half of the cascade only.
Voice-to-voice (which includes STT end-of-turn) needs a real spoken turn.

Usage:
    .venv/bin/python -m evals.bench_tts              # vendor TTFB only (silent)
    .venv/bin/python -m evals.bench_tts --pipeline   # also drive the real speaker (AUDIBLE)
"""

import argparse
import os
import statistics
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.config import (            # noqa: E402
    CARTESIA_API_KEY, CARTESIA_MODEL, CARTESIA_VOICE_ID,
    ELEVENLABS_API_KEY, ELEVENLABS_VOICE_ID,
)

# Short, mid, and long — TTFB should be roughly flat across these for a truly
# streaming vendor. If it climbs with length, something is synthesising the whole
# clip before returning, which is exactly the bug we are hunting.
UTTERANCES = [
    "Yes.",
    "It's about sixty-eight degrees and clear.",
    "You have three meetings today: a standup at ten, a design review at noon, "
    "and a one-on-one with Sarah at four thirty.",
]

RUNS = 3          # per utterance per config; we report the median


# ── vendor-level: raw time to first audio byte ────────────────────────────────

def ttfb_elevenlabs(text: str, model_id: str) -> float | None:
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}/stream"
    payload = {
        "text": text,
        "model_id": model_id,
        "voice_settings": {"stability": 0.75, "similarity_boost": 0.85,
                           "style": 0.2, "use_speaker_boost": True},
    }
    headers = {"Content-Type": "application/json", "xi-api-key": ELEVENLABS_API_KEY}
    t0 = time.perf_counter()
    try:
        r = requests.post(url, json=payload, headers=headers, stream=True, timeout=20)
        if r.status_code != 200:
            print(f"    ! elevenlabs {model_id} HTTP {r.status_code}: {r.text[:90]}")
            return None
        for chunk in r.iter_content(4096):
            if chunk:
                dt = (time.perf_counter() - t0) * 1000
                r.close()
                return dt
    except Exception as e:
        print(f"    ! elevenlabs {model_id} error: {e}")
    return None


def ttfb_cartesia(text: str) -> float | None:
    url = "https://api.cartesia.ai/tts/bytes"
    payload = {
        "model_id": CARTESIA_MODEL,
        "transcript": text,
        "voice": {"mode": "id", "id": CARTESIA_VOICE_ID},
        "output_format": {"container": "mp3", "sample_rate": 44100, "bit_rate": 128000},
        "language": "en",
    }
    headers = {
        "Content-Type": "application/json",
        "X-API-Key": CARTESIA_API_KEY,
        "Cartesia-Version": "2026-03-01",
    }
    t0 = time.perf_counter()
    try:
        r = requests.post(url, json=payload, headers=headers, stream=True, timeout=20)
        if r.status_code != 200:
            print(f"    ! cartesia HTTP {r.status_code}: {r.text[:120]}")
            return None
        for chunk in r.iter_content(4096):
            if chunk:
                dt = (time.perf_counter() - t0) * 1000
                r.close()
                return dt
    except Exception as e:
        print(f"    ! cartesia error: {e}")
    return None


CONFIGS = {
    "elevenlabs turbo_v2_5 (CURRENT)": lambda t: ttfb_elevenlabs(t, "eleven_turbo_v2_5"),
    "elevenlabs flash_v2_5":           lambda t: ttfb_elevenlabs(t, "eleven_flash_v2_5"),
    "cartesia " + (CARTESIA_MODEL or "?"): ttfb_cartesia,
}


def bench_vendors() -> dict:
    print("\n" + "=" * 78)
    print("VENDOR TIME-TO-FIRST-BYTE  (raw POST — no Jarvis code in the path)")
    print("=" * 78)
    results: dict = {}
    for name, fn in CONFIGS.items():
        print(f"\n  {name}")
        per_utt = []
        for utt in UTTERANCES:
            samples = [s for s in (fn(utt) for _ in range(RUNS)) if s is not None]
            if not samples:
                print(f"    {'—':>7}  {utt[:52]!r}")
                continue
            med = statistics.median(samples)
            per_utt.append(med)
            print(f"    {med:6.0f}ms  {utt[:52]!r}")
        if per_utt:
            results[name] = statistics.median(per_utt)
            print(f"    {'-'*46}")
            print(f"    {results[name]:6.0f}ms  MEDIAN")
    return results


# ── pipeline-level: what the user actually waits for ──────────────────────────

def bench_pipeline() -> None:
    """Drive the real JarvisSpeaker. AUDIBLE — it plays through the speakers."""
    from core import voice_latency
    from voice.speaker import JarvisSpeaker

    print("\n" + "=" * 78)
    print("PIPELINE TIME-TO-FIRST-AUDIO  (real JarvisSpeaker — AUDIBLE)")
    print("=" * 78)
    print("  tts_vendor = the vendor's fault.  tts_buffer = OUR fault.\n")

    spk = JarvisSpeaker()
    if not spk.use_elevenlabs:
        print("  ! ElevenLabs not configured on JarvisSpeaker — skipping")
        return

    for utt in UTTERANCES[:2]:
        # A canned token stream stands in for Claude; speak_stream can't tell the
        # difference, so this exercises the true production TTS path.
        voice_latency.begin(utt, provider="elevenlabs", last_voiced=time.time())
        spk.speak_stream(iter(utt.split(" ")), gen_id=spk.reset())
        spans = voice_latency.finish()
        if spans:
            print(f"    vendor={spans.get('tts_vendor', float('nan')):6.0f}ms  "
                  f"buffer={spans.get('tts_buffer', float('nan')):6.0f}ms  "
                  f"TOTAL={spans.get('tts_ttfa', float('nan')):6.0f}ms  {utt[:40]!r}")
        time.sleep(0.5)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pipeline", action="store_true",
                    help="also drive the real speaker (plays audio out loud)")
    args = ap.parse_args()

    missing = [n for n, v in (("ELEVENLABS_API_KEY", ELEVENLABS_API_KEY),
                              ("CARTESIA_API_KEY", CARTESIA_API_KEY),
                              ("CARTESIA_VOICE_ID", CARTESIA_VOICE_ID)) if not v]
    if missing:
        print(f"missing config: {', '.join(missing)}")
        return 1

    vendor = bench_vendors()

    if vendor:
        print("\n" + "=" * 78)
        print("VERDICT")
        print("=" * 78)
        best = min(vendor, key=vendor.get)
        for name, ms in sorted(vendor.items(), key=lambda kv: kv[1]):
            tag = "  ← fastest" if name == best else ""
            print(f"  {ms:6.0f}ms  {name}{tag}")

    if args.pipeline:
        bench_pipeline()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
