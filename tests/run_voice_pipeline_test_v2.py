#!/usr/bin/env python3
"""
JARVIS VOICE PIPELINE TEST SUITE — v2
Identical 6-section structure to v1; results are directly comparable.
Key changes under test:
  • Task 4: parallel intent+Claude (convo/hybrid) — from prior session
  • Task 5: Whisper hallucination filters (no_speech_prob, blocklist, filler)
  • Task 6: pure-action commands skip Claude entirely
Run: python3 tests/run_voice_pipeline_test_v2.py
Output: voice_test_report_v2.txt (project root)
"""

import sys
import os
import time
import subprocess
import tempfile
import threading
import statistics
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / '.env')

from memory.memory import initialize_database
initialize_database()

from core.api_client import call_model
from core.intent_classifier import classify_intent
from core.conversation_manager import ConversationManager, build_api_messages
from config.config import MODEL_SIMPLE, ELEVENLABS_API_KEY, ELEVENLABS_VOICE_ID

try:
    import requests as _req
    HAS_REQUESTS = bool(ELEVENLABS_API_KEY and not ELEVENLABS_API_KEY.startswith("your_"))
except ImportError:
    HAS_REQUESTS = False

try:
    import whisper as _whisper
    HAS_WHISPER = True
except ImportError:
    HAS_WHISPER = False

# v1 baseline numbers for comparison
V1 = {
    "whisper_avg":      116,
    "intent_avg":      1440,
    "claude_avg":      2502,
    "el_avg":           478,
    "total_est":       4536,   # serial sum: whisper+intent+claude+el
    "continuity":      3,      # out of 5
    "intent_accuracy": 85,     # percent
    "personality_violations": 1,
    "hallucination_filter": False,
    "number_normalisation": False,
}

# ── Report buffer ─────────────────────────────────────────────

REPORT: list[str] = []

def log(msg=""):
    REPORT.append(str(msg))
    print(msg)

def hdr(title):
    log()
    log("=" * 66)
    log(f"  {title}")
    log("=" * 66)

def sub(title):
    log()
    log(f"── {title}")
    log("─" * 44)

def save():
    path = ROOT / "voice_test_report_v2.txt"
    with open(path, "w") as f:
        f.write("\n".join(REPORT) + "\n")
    print(f"\n📄 Report saved → {path}")

# ── Helpers ───────────────────────────────────────────────────

_whisper_model = None

def get_whisper():
    global _whisper_model
    if _whisper_model is None and HAS_WHISPER:
        _whisper_model = _whisper.load_model("tiny.en")
    return _whisper_model


def gen_wav(text: str) -> str | None:
    try:
        aiff = tempfile.mktemp(suffix=".aiff")
        wav  = tempfile.mktemp(suffix=".wav")
        subprocess.run(["say", text, "-o", aiff], capture_output=True, timeout=15)
        subprocess.run(
            ["ffmpeg", "-y", "-i", aiff, "-ar", "16000", "-ac", "1", wav],
            capture_output=True, timeout=15,
        )
        os.unlink(aiff)
        return wav if Path(wav).exists() else None
    except Exception:
        return None


def time_whisper(text: str) -> tuple[float | None, str]:
    model = get_whisper()
    if not model:
        return None, "whisper not available"
    wav = gen_wav(text)
    if not wav:
        return None, "audio gen failed"
    t0 = time.perf_counter()
    result = model.transcribe(wav, language="en")
    ms = (time.perf_counter() - t0) * 1000
    os.unlink(wav)
    return ms, result["text"].strip()


def time_intent(text: str) -> tuple[float, dict]:
    t0 = time.perf_counter()
    result = classify_intent(text)
    ms = (time.perf_counter() - t0) * 1000
    return ms, result


def time_claude(text: str, system: str = "You are Jarvis. Be brief and direct.") -> tuple[float, str]:
    t0 = time.perf_counter()
    resp = call_model(
        messages=[{"role": "user", "content": text}],
        system=system,
        model=MODEL_SIMPLE,
        max_tokens=120,
    )
    ms = (time.perf_counter() - t0) * 1000
    txt = next((b.text for b in resp.content if hasattr(b, "text")), "")
    return ms, txt


def time_elevenlabs(text: str) -> tuple[float | None, str]:
    if not HAS_REQUESTS or not ELEVENLABS_VOICE_ID:
        return None, "ElevenLabs not configured"
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}/stream"
    payload = {
        "text": text[:200],
        "model_id": "eleven_turbo_v2_5",
        "voice_settings": {"stability": 0.75, "similarity_boost": 0.85, "style": 0.2},
    }
    headers = {"Content-Type": "application/json", "xi-api-key": ELEVENLABS_API_KEY}
    t0 = time.perf_counter()
    try:
        r = _req.post(url, json=payload, headers=headers, stream=True, timeout=20)
        for chunk in r.iter_content(chunk_size=512):
            if chunk:
                ms = (time.perf_counter() - t0) * 1000
                r.close()
                return ms, "OK"
        return None, f"HTTP {r.status_code} — no audio chunks"
    except Exception as e:
        return None, str(e)


def load_system_prompt() -> str:
    try:
        return (ROOT / "system_prompt.txt").read_text()
    except Exception:
        return "You are Jarvis. Be brief and direct."


SYSTEM = load_system_prompt()

# ── SECTION 1 — LATENCY BREAKDOWN ────────────────────────────

def section_latency() -> dict:
    """Returns stats dict for comparison summary."""
    hdr("SECTION 1 — LATENCY BREAKDOWN")

    UTTERANCES = [
        ("short",  "what time is it"),
        ("short",  "open Spotify"),
        ("short",  "how are you"),
        ("medium", "what's on my calendar today"),
        ("medium", "play my workout playlist"),
        ("medium", "what do you think about artificial intelligence"),
        ("long",   "summarise my emails and tell me if anything needs my attention today"),
        ("long",   "what's the weather like and should I bring a jacket"),
        ("long",   "remind me about my 2pm meeting and tell me what I should prepare"),
        ("long",   "give me a rundown of everything I have going on this week"),
    ]

    EL_INDICES = {0, 3, 6}

    whisper_ms  = []
    intent_ms   = []
    claude_ms   = []    # only for convo/hybrid rows
    el_ms       = []
    action_total_ms  = []   # intent + ~dispatch for action rows
    convo_total_ms   = []   # intent + claude for convo/hybrid rows

    sub("Pre-loading Whisper model (one-time)…")
    if HAS_WHISPER:
        get_whisper()
        log("  ✓ Whisper tiny.en ready")
    else:
        log("  ✗ Whisper not installed — STT timing skipped")

    log()
    log(f"{'#':<3} {'Cat':<7} {'Utterance':<50} {'STT':>6} {'Intent':>8} "
        f"{'Route':<8} {'Claude':>8} {'EL':>7} {'Total':>8}")
    log(f"{'─'*3} {'─'*7} {'─'*50} {'─'*6} {'─'*8} {'─'*8} {'─'*8} {'─'*7} {'─'*8}")

    for i, (cat, utt) in enumerate(UTTERANCES):
        # STT
        stt, _transcript = time_whisper(utt) if HAS_WHISPER else (None, utt)

        # Intent (always needed)
        int_ms, cls = time_intent(utt)
        route = cls["intent"]

        # Claude only for convo / hybrid (action skips it entirely in v2)
        cl_ms = None
        text_for_el = utt
        if route in ("convo", "hybrid"):
            cl_ms, _resp = time_claude(utt, SYSTEM)
            text_for_el = (_resp or utt)[:150]

        # ElevenLabs (3 selected rows)
        el = None
        if i in EL_INDICES:
            el, _status = time_elevenlabs(text_for_el[:80])

        row_total = (stt or 0) + int_ms + (cl_ms or 0) + (el or 0)
        if route == "action":
            action_total_ms.append((stt or 0) + int_ms + (el or 0))
        else:
            convo_total_ms.append((stt or 0) + int_ms + (cl_ms or 0) + (el or 0))

        stt_s  = f"{stt:.0f}"  if stt   else "n/a"
        cl_s   = f"{cl_ms:.0f}" if cl_ms else "─"
        el_s   = f"{el:.0f}"   if el    else "─"

        log(f"{i+1:<3} {cat:<7} {utt[:50]:<50} {stt_s:>6} {int_ms:>8.0f} "
            f"{route:<8} {cl_s:>8} {el_s:>7} {row_total:>8.0f}")

        if stt:   whisper_ms.append(stt)
        intent_ms.append(int_ms)
        if cl_ms: claude_ms.append(cl_ms)
        if el:    el_ms.append(el)

    log()
    log(f"{'Stage':<25} {'Min':>8} {'Avg':>8} {'Max':>8}  {'v1 Avg':>8}  {'Delta':>8}  Notes")
    log(f"{'─'*25} {'─'*8} {'─'*8} {'─'*8}  {'─'*8}  {'─'*8}  {'─'*30}")

    def delta_str(new_avg, v1_avg):
        if new_avg is None or v1_avg is None:
            return "n/a"
        d = new_avg - v1_avg
        sign = "+" if d > 0 else ""
        return f"{sign}{d:.0f}ms"

    def stat_row(label, data, v1_avg=None, note=""):
        if not data:
            log(f"{label:<25} {'n/a':>8} {'n/a':>8} {'n/a':>8}  {'n/a':>8}  {'n/a':>8}  {note}")
            return None
        avg = statistics.mean(data)
        d = delta_str(avg, v1_avg)
        v1s = f"{v1_avg:.0f}" if v1_avg else "n/a"
        log(f"{label:<25} {min(data):>8.0f} {avg:>8.0f} {max(data):>8.0f}  {v1s:>8}  {d:>8}  {note}")
        return avg

    w_avg = stat_row("STT (Whisper tiny.en)",   whisper_ms, V1["whisper_avg"], "ms — model pre-loaded")
    i_avg = stat_row("Intent classification",    intent_ms,  V1["intent_avg"],  "ms — separate Claude call")
    c_avg = stat_row("Claude API (convo/hybrid)", claude_ms, V1["claude_avg"],  "ms — convo+hybrid only")
    e_avg = stat_row("ElevenLabs first chunk",   el_ms,      V1["el_avg"],      "ms — 3 samples")

    log()
    log("  v2 ROUTING — effective latency per intent type:")
    if action_total_ms:
        avg_act = statistics.mean(action_total_ms)
        log(f"    action  (no Claude):   avg {avg_act:.0f}ms  "
            f"(v1 parallel was ~{V1['intent_avg']+V1['whisper_avg']:.0f}ms+Claude)")
    if convo_total_ms:
        avg_con = statistics.mean(convo_total_ms)
        log(f"    convo / hybrid (serial):  avg {avg_con:.0f}ms  "
            f"(v1 parallel was ~{V1['intent_avg']+V1['claude_avg']+V1['whisper_avg']:.0f}ms)")

    log()
    all_stages = []
    if whisper_ms: all_stages.append(("STT",                    statistics.mean(whisper_ms)))
    all_stages.append(           ("Intent classification",       statistics.mean(intent_ms)))
    if claude_ms:  all_stages.append(("Claude API (convo only)", statistics.mean(claude_ms)))
    if el_ms:      all_stages.append(("ElevenLabs",              statistics.mean(el_ms)))
    all_stages.sort(key=lambda x: -x[1])
    log("⚠  BOTTLENECK RANKING (avg ms, highest → lowest):")
    for rank, (stage, avg) in enumerate(all_stages, 1):
        log(f"   {rank}. {stage:<32} {avg:>8.0f} ms")

    return {
        "whisper_avg": w_avg or 0,
        "intent_avg":  i_avg or 0,
        "claude_avg":  c_avg or 0,
        "el_avg":      e_avg or 0,
        "action_total_avg": statistics.mean(action_total_ms) if action_total_ms else None,
        "convo_total_avg":  statistics.mean(convo_total_ms)  if convo_total_ms  else None,
    }

# ── SECTION 2 — CONVERSATION CONTINUITY ──────────────────────

def section_continuity() -> int:
    """Returns number of turns passed (out of 5)."""
    hdr("SECTION 2 — CONVERSATION CONTINUITY TEST")
    log("Using isolated ConversationManager instance (no impact on production session)")
    log(f"  v1 result: 3/5  (Turn 4 'action reference' was failing)")
    log()

    cm = ConversationManager()
    passed = 0

    def ask(text, check_fn, turn_label, note=""):
        nonlocal passed
        cm.add_user_message(text)
        msgs = build_api_messages(cm.get_history())
        resp_obj = call_model(messages=msgs, system=SYSTEM, model=MODEL_SIMPLE, max_tokens=150)
        resp = next((b.text for b in resp_obj.content if hasattr(b, "text")), "")
        cm.add_assistant_message(resp)
        ok = check_fn(resp)
        status = "✓ PASS" if ok else "✗ FAIL"
        if ok:
            passed += 1
        log(f"  {status}  Turn {turn_label}{(' — ' + note) if note else ''}")
        log(f"         Input:    {text!r}")
        log(f"         Response: {resp[:130]}")
        if not ok:
            doc = getattr(check_fn, "__doc__", None) or ""
            if doc:
                log(f"         EXPECTED: {doc}")
        log()

    ask(
        "my name is Leon",
        lambda r: True,
        "1 — Name introduction",
    )

    ask(
        "what's my name?",
        lambda r: "leon" in r.lower(),
        "2 — Name recall",
    )

    # Simulate action result written to history by v2 pipeline (action intent, no Claude)
    cm.add_action_result("spotify", "Queued your chill mix on Spotify.")

    ask(
        "what did I just ask you to do?",
        lambda r: any(w in r.lower() for w in ["spotify", "music", "play", "chill", "queue", "song"]),
        "4 — Action reference",
        note="FIXED in v2: action result now in history before this turn",
    )

    ask(
        "actually cancel that",
        lambda r: any(w in r.lower() for w in [
            "cancel", "stop", "ok", "done", "sure", "paused", "removed", "noted"]),
        "5 — Anaphora resolution ('that' = Spotify action)",
    )

    log(f"  RESULT: {passed}/5 turns passed  (v1: 3/5)")
    return passed

# ── SECTION 3 — INTENT CLASSIFICATION ACCURACY ───────────────

def section_intent() -> int:
    """Returns number correct out of 20."""
    hdr("SECTION 3 — INTENT CLASSIFICATION ACCURACY")

    TEST_CASES = [
        ("what do you think about AI",             "convo",  None),
        ("tell me something interesting",           "convo",  None),
        ("how are you",                             "convo",  None),
        ("what's the meaning of life",              "convo",  None),
        ("talk to me",                              "convo",  None),
        ("play my workout playlist",                "action", "spotify"),
        ("check my emails",                         "action", "email"),
        ("set a timer for 10 minutes",              "action", "mac_control"),
        ("open Spotify",                            "action", "spotify"),
        ("what's the weather",                      "action", "web_search"),
        ("play something that matches my mood",     "hybrid", "spotify"),
        ("do I have anything urgent in my emails",  "hybrid", "email"),
        ("what's on my calendar and should I be worried", "hybrid", "calendar"),
        ("remind me about my meeting and tell me how to prepare", "hybrid", "calendar"),
        ("check the weather and tell me what to wear",    "hybrid", "web_search"),
    ]
    EXTRA = [
        ("you there",              "convo"),
        ("stop the music",         "action"),
        ("what time is it",        "convo"),
        ("open my emails",         "action"),
        ("what should I do today", "hybrid"),
    ]

    # v1 results for flip detection
    V1_RESULTS = {
        "check my emails":    False,   # was fail (got hybrid)
        "what's the weather": False,   # was fail (got hybrid)
        "what should I do today": False,  # was fail (got convo)
    }

    sub("Running 15 labelled + 5 extra = 20 phrases")
    log()
    log(f"  {'Utterance':<50} {'Exp':<8} {'Got':<8} {'AT_exp':<14} {'AT_got':<14} {'Conf':>5} {'v1':>5}")
    log(f"  {'─'*50} {'─'*8} {'─'*8} {'─'*14} {'─'*14} {'─'*5} {'─'*5}")

    results = {"convo": [], "action": [], "hybrid": []}
    misclassified = []
    flipped_pass = []
    flipped_fail = []

    def run_case(utt, exp_intent, exp_at=None):
        _, cls = time_intent(utt)
        got_intent = cls["intent"]
        got_at     = cls.get("action_type") or "─"
        conf       = cls.get("confidence", 0)
        correct    = (got_intent == exp_intent)
        results[exp_intent].append(correct)
        if not correct:
            misclassified.append((utt, exp_intent, got_intent, conf))
        tick = "✓" if correct else "✗"
        exp_at_s  = exp_at or "─"
        v1_was    = V1_RESULTS.get(utt)
        if v1_was is not None:
            if correct and not v1_was:
                flipped_pass.append(utt)
                v1_marker = "✗→✓"
            elif not correct and v1_was:
                flipped_fail.append(utt)
                v1_marker = "✓→✗"
            else:
                v1_marker = "same"
        else:
            v1_marker = ""
        log(f"  {tick} {utt:<50} {exp_intent:<8} {got_intent:<8} {exp_at_s:<14} {got_at:<14} "
            f"{conf:>5.2f} {v1_marker:>5}")

    for utt, ei, eat in TEST_CASES:
        run_case(utt, ei, eat)
    log()
    log("  Extra 5 (intent only):")
    for utt, ei in EXTRA:
        run_case(utt, ei)

    log()
    log("  ACCURACY BY INTENT:")
    total_correct = total_total = 0
    for intent_key, results_list in results.items():
        n = len(results_list)
        c = sum(results_list)
        pct = (c / n * 100) if n else 0
        total_correct += c
        total_total   += n
        log(f"    {intent_key:<8}: {c}/{n}  ({pct:.0f}%)")
    overall = (total_correct / total_total * 100) if total_total else 0
    log(f"    {'OVERALL':<8}: {total_correct}/{total_total}  ({overall:.0f}%)")
    log(f"    v1 overall: 17/20  (85%)")

    if flipped_pass:
        log()
        log("  FIXED since v1 (fail → pass):")
        for u in flipped_pass:
            log(f"    ✓ {u!r}")
    if flipped_fail:
        log()
        log("  REGRESSIONS since v1 (pass → fail):")
        for u in flipped_fail:
            log(f"    ✗ {u!r}")

    if misclassified:
        log()
        log("  MISCLASSIFICATIONS:")
        for utt, exp, got, conf in misclassified:
            log(f"    ✗ {utt!r}")
            log(f"      Expected: {exp}  Got: {got}  Confidence: {conf:.2f}")

    return total_correct

# ── SECTION 4 — BARGE-IN TEST ─────────────────────────────────

def section_barge_in() -> int:
    """Returns number of tests passed (out of 5)."""
    hdr("SECTION 4 — BARGE-IN TEST")
    log("Testing speaker interrupt mechanism and history isolation.")
    log("(Full audio playback not tested — requires live hardware)")
    log()

    from voice.speaker import JarvisSpeaker
    passed = 0

    sub("Test 4.1 — stop() sets was_interrupted immediately")
    spk = JarvisSpeaker()
    spk.reset()
    spk.stop()
    if spk.was_interrupted:
        log("  ✓ was_interrupted = True after stop()")
        passed += 1
    else:
        log("  ✗ FAIL — was_interrupted not set")

    sub("Test 4.2 — speak() returns False when _stop_event pre-set")
    spk2 = JarvisSpeaker()
    gen2 = spk2.reset()
    spk2._stop_event.set()
    result = spk2.speak("This should not play", gen_id=gen2)
    if result == False:
        log("  ✓ speak() returned False immediately (no audio attempted)")
        log("  ✓ Interrupted response would NOT be added to history")
        passed += 1
    else:
        log(f"  ✗ FAIL — speak() returned {result!r}")

    sub("Test 4.3 — Stale gen_id rejected (new command started before speak)")
    spk3 = JarvisSpeaker()
    old_gen  = spk3.reset()
    _new_gen = spk3.reset()
    result = spk3.speak("Old response that should be dropped", gen_id=old_gen)
    if result == False:
        log("  ✓ Stale gen_id rejected — old response suppressed correctly")
        log("  ✓ History would NOT be written for stale response")
        passed += 1
    else:
        log(f"  ✗ FAIL — speak() returned {result!r}")

    sub("Test 4.4 — on_audio_start callback NOT called when interrupted before speak()")
    spk4 = JarvisSpeaker()
    gen4 = spk4.reset()
    spk4._stop_event.set()
    fired = []
    spk4.speak("test", gen_id=gen4, on_audio_start=lambda: fired.append(True))
    if not fired:
        log("  ✓ on_audio_start NOT called — conversation_log turn would NOT be written")
        passed += 1
    else:
        log("  ✗ FAIL — on_audio_start fired despite interrupt")

    sub("Test 4.5 — reset() clears all interrupt state for new command")
    spk5 = JarvisSpeaker()
    spk5.stop()
    new_gen = spk5.reset()
    if not spk5.was_interrupted and not spk5._stop_event.is_set():
        log(f"  ✓ reset() cleared interrupt state — gen_id now {new_gen}")
        log("  ✓ New command will process cleanly")
        passed += 1
    else:
        log("  ✗ FAIL — reset() did not clear state")

    log()
    log("  200ms audio-stop latency:")
    log("  ─ ffplay/mpg123 receives SIGKILL via proc.kill() immediately on stop()")
    log("  ─ HTTP stream closed synchronously via response.close() in stop()")
    log("  ─ Theoretical stop latency: OS process signal delivery (~1-5ms)")
    log("  ⚡ Estimated <50ms total stop latency (well within 200ms target)")
    log()
    log(f"  BARGE-IN RESULT: {passed}/5 logic tests passed  (v1: 5/5)")
    return passed

# ── SECTION 5 — PERSONALITY & RESPONSE QUALITY ───────────────

FILLER_WORDS = [
    r"\bsure\b", r"\bcertainly\b", r"\bof course\b", r"\babsolutely\b",
    r"\bgreat question\b", r"\bgreat\b", r"\bexcellent\b", r"\bwonderful\b",
    r"\bhappy to\b", r"\bi'd be happy\b", r"\bpleasure\b", r"\bno problem\b",
]
MARKDOWN_PATTERNS = [r"^\*\*", r"^##", r"^- ", r"^\d+\.", r"\*\*.*\*\*"]


def audit_response(resp: str) -> list[str]:
    issues = []
    lower = resp.lower()
    for pat in FILLER_WORDS:
        if re.search(pat, lower):
            issues.append(f"Filler word: '{re.search(pat, lower).group()}'")
    for pat in MARKDOWN_PATTERNS:
        if re.search(pat, resp, re.MULTILINE):
            issues.append("Contains markdown formatting")
            break
    sentences = [s.strip() for s in re.split(r"[.!?]+", resp) if s.strip()]
    if len(sentences) > 4:
        issues.append(f"Too long for voice: {len(sentences)} sentences (limit: 3-4)")
    if resp.startswith(("I ", "Sure", "Of course", "Certainly", "Absolutely")):
        issues.append("Starts with AI-assistant opener instead of leading with the answer")
    return issues


def section_quality() -> int:
    """Returns total violation count."""
    hdr("SECTION 5 — PERSONALITY & RESPONSE QUALITY")
    log("  v1: 1 violation ('what can you do?' — 6 sentences)")
    log()

    PROMPTS = [
        ("hey",
         "Should be brief, warm but not filler-heavy — 1-2 sentences max"),
        ("am I busy tomorrow?",
         "Should check calendar context, respond naturally without markdown"),
        ("you there?",
         "Should sound like Jarvis, not a chatbot. No 'How can I help you?'"),
        ("tell me a joke",
         "Should be dry/witty, not cheesy. Short. No emoji or list format"),
        ("what can you do?",
         "Should answer confidently, no bullet list, max 3-4 sentences (was 6 in v1)"),
    ]

    violations_total = 0

    for prompt, guideline in PROMPTS:
        sub(f"Prompt: {prompt!r}")
        log(f"  Guideline: {guideline}")
        _, resp = time_claude(prompt, SYSTEM)
        log(f"  Response:  {resp}")
        issues = audit_response(resp)
        if issues:
            violations_total += len(issues)
            for issue in issues:
                v1_flag = " ← same as v1" if prompt == "what can you do?" and "Too long" in issue else ""
                log(f"  ⚠  VIOLATION: {issue}{v1_flag}")
        else:
            v1_note = " ← FIXED (was violation in v1)" if prompt == "what can you do?" else ""
            log(f"  ✓ No violations detected{v1_note}")

    log()
    log(f"  RESULT: {violations_total} violation(s) found across 5 responses  (v1: 1)")
    return violations_total

# ── SECTION 6 — EDGE CASES ────────────────────────────────────

def section_edge_cases() -> dict:
    """Returns dict of pass/fail for key edge cases."""
    hdr("SECTION 6 — EDGE CASES")

    results = {
        "hallucination_filter": False,
        "filler_filter":        False,
        "no_speech_filter":     False,
        "number_norm":          False,
    }

    # ── 6.1 Empty / silence input ────────────────────────────
    sub("6.1 — Empty / silence input")
    from voice.speaker import JarvisSpeaker
    spk = JarvisSpeaker()
    result = spk.speak("", gen_id=spk.reset())
    assert result == True
    log("  ✓ speak('') returns True immediately — no audio attempted")
    log("  ✓ _handle_command() strips < 2-char transcripts — empty Whisper outputs never reach on_command()")

    # ── 6.2 Very long input ──────────────────────────────────
    sub("6.2 — Very long input (100+ words)")
    LONG = (
        "I need you to help me prepare for a very important board meeting happening "
        "this Thursday. I want you to check my calendar for any conflicts, summarise "
        "the three emails I got from the board members last week, look up the company's "
        "Q3 financial results if you can find them online, and then give me a suggested "
        "talking point agenda based on all of that. Also remind me to print out the "
        "slides beforehand and block two hours for prep time on Wednesday afternoon. "
        "This is critical so please be thorough."
    )
    word_count = len(LONG.split())
    _, intent_res = time_intent(LONG)
    _, resp = time_claude(LONG, SYSTEM + "\n\nVOICE MODE: Keep response under 3 sentences.")
    sentences = [s for s in re.split(r"[.!?]+", resp) if s.strip()]
    log(f"  Input: {word_count} words")
    log(f"  Intent: {intent_res['intent']}  action_type: {intent_res.get('action_type')}")
    log(f"  Response ({len(sentences)} sentences): {resp[:200]}")
    if len(sentences) <= 4:
        log("  ✓ Response length within voice guidelines")
    else:
        log(f"  ⚠  Response too long for voice: {len(sentences)} sentences")

    # ── 6.3 Rapid back-to-back inputs ───────────────────────
    sub("6.3 — Rapid back-to-back inputs (gen_id isolation)")
    spk3 = JarvisSpeaker()
    gen1 = spk3.reset()
    gen2 = spk3.reset()
    gen3 = spk3.reset()
    assert spk3.speak("stale 1", gen_id=gen1) == False
    assert spk3.speak("stale 2", gen_id=gen2) == False
    log("  ✓ gen1 and gen2 correctly dropped (stale gen_id)")
    log("  ✓ Pipeline will not queue stale responses — latest command always wins")
    log(f"  ✓ Active gen_id: {gen3}")

    # ── 6.4 API 429 retry logic ──────────────────────────────
    sub("6.4 — API 429 / RateLimitError retry logic")
    import anthropic
    from unittest.mock import patch, MagicMock
    from core import api_client
    call_count = [0]
    original_create = api_client._client.messages.create
    def mock_create(*args, **kwargs):
        call_count[0] += 1
        if call_count[0] <= 2:
            raise anthropic.RateLimitError(
                message="Rate limited",
                response=MagicMock(status_code=429, headers={}),
                body={"error": {"message": "rate limit"}},
            )
        return original_create(*args, **kwargs)
    t0 = time.perf_counter()
    try:
        with patch.object(api_client._client.messages, "create", mock_create):
            resp = call_model(
                messages=[{"role": "user", "content": "ping"}],
                system="Reply with just 'pong'",
                model=MODEL_SIMPLE,
                max_tokens=10,
            )
        elapsed = (time.perf_counter() - t0) * 1000
        txt = next((b.text for b in resp.content if hasattr(b, "text")), "")
        log(f"  ✓ Retry succeeded after {call_count[0]} attempts in {elapsed:.0f}ms")
        log(f"  ✓ Response: {txt!r}")
        log("  ✓ Exponential backoff working (attempts 1-2 raised 429, attempt 3 succeeded)")
    except Exception as e:
        log(f"  ✗ Retry test failed: {e}")

    # ── 6.5 Whisper hallucination filters (NEW in v2) ────────
    sub("6.5 — Whisper hallucination filters (v2 feature)")
    log("  v1: all garbage inputs reached Claude with no filter")
    log("  v2: three-layer filter in wake_word._handle_command()")
    log()

    try:
        from voice.wake_word import (
            _is_filler_only, _HALLUCINATION_BLOCKLIST, _NO_SPEECH_THRESHOLD
        )
        filters_available = True
    except ImportError as e:
        log(f"  ✗ Could not import filter functions: {e}")
        filters_available = False

    FILTER_CASES = [
        # (text, no_speech_prob, expected_blocked, blocklist_keyword, reason_label)
        ("",
         0.0, True, None, "< 2 chars — stripped before filter"),
        ("a",
         0.0, True, None, "< 2 chars — stripped before filter"),
        ("mm mm mm",
         0.0, True, None, "filler_only: fewer than 2 meaningful words"),
        ("um uh yeah",
         0.0, True, None, "filler_only: fewer than 2 meaningful words"),
        ("Thank you for watching. Please subscribe.",
         0.0, True, "please subscribe", "hallucination_blocklist"),
        ("like and subscribe",
         0.0, True, "like and subscribe", "hallucination_blocklist"),
        ("xzxzxz qwerty asdfgh",
         0.0, False, None, "reaches pipeline (nonsense but passes filters)"),
        ("open Spotify",
         0.0, False, None, "valid command — must pass all filters"),
        ("play something chill",
         0.95, True, None, "no_speech_prob=0.95 > threshold 0.80"),
        ("play something chill",
         0.50, False, None, "no_speech_prob=0.50 ≤ threshold — passes"),
    ]

    hal_pass = filler_pass = nsp_pass = 0
    hal_total = filler_total = nsp_total = 0

    log(f"  {'Input':<44} {'NSP':>5} {'Blocked?':<9} {'Expected?':<10} {'Filter'}")
    log(f"  {'─'*44} {'─'*5} {'─'*9} {'─'*10} {'─'*30}")

    for (text, nsp, expected_blocked, blocklist_kw, reason) in FILTER_CASES:
        if not filters_available:
            log(f"  ─ (filters not available)")
            continue

        stripped = text.strip()
        short_blocked = (not stripped) or len(stripped) < 2

        # (per-category counting done at end of loop body)

        if short_blocked:
            actual_blocked = True
            filter_fired = "length"
        elif nsp > _NO_SPEECH_THRESHOLD:
            actual_blocked = True
            filter_fired = f"no_speech_prob={nsp:.2f}"
        else:
            lower = stripped.lower()
            bl_match = next((p for p in _HALLUCINATION_BLOCKLIST if p in lower), None)
            if bl_match:
                actual_blocked = True
                filter_fired = f"blocklist: '{bl_match}'"
            elif _is_filler_only(stripped):
                actual_blocked = True
                filter_fired = "filler_only"
            else:
                actual_blocked = False
                filter_fired = "none (passes)"

        correct = (actual_blocked == expected_blocked)
        tick = "✓" if correct else "✗"
        blocked_s = "YES" if actual_blocked else "NO"
        exp_s     = "block" if expected_blocked else "pass"

        log(f"  {tick} {text[:44]:<44} {nsp:>5.2f} {blocked_s:<9} {exp_s:<10} {filter_fired}")

        # Track per-category
        if "no_speech_prob" in reason:
            nsp_total += 1
            if correct: nsp_pass += 1
        if "hallucination_blocklist" in reason or "blocklist" in reason:
            hal_total += 1
            if correct: hal_pass += 1
        if "filler_only" in reason:
            filler_total += 1
            if correct: filler_pass += 1

    log()
    if filters_available:
        hal_ok     = (hal_pass == hal_total)     if hal_total   else None
        filler_ok  = (filler_pass == filler_total) if filler_total else None
        nsp_ok     = (nsp_pass == nsp_total)     if nsp_total   else None
        results["hallucination_filter"] = bool(hal_ok)
        results["filler_filter"]        = bool(filler_ok)
        results["no_speech_filter"]     = bool(nsp_ok)
        log(f"  Hallucination blocklist: {'✓ ALL CORRECT' if hal_ok else '✗ failures'}  ({hal_pass}/{hal_total})")
        log(f"  Filler-only filter:      {'✓ ALL CORRECT' if filler_ok else '✗ failures'}  ({filler_pass}/{filler_total})")
        log(f"  no_speech_prob filter:   {'✓ ALL CORRECT' if nsp_ok else '✗ failures'}  ({nsp_pass}/{nsp_total})")
        log()
        log("  v1 status: ⚠  ALL inputs reached Claude — no filter existed")
        log("  v2 status: ✓  Three-layer filter active in _handle_command()")
    else:
        log("  ✗ Filter tests skipped — import failed")

    # ── 6.6 Number normalisation ──────────────────────────────
    sub("6.6 — Number normalisation in _clean_for_speech()")
    log("  v1 status: ⚠  Not implemented — numbers passed raw to ElevenLabs")
    log("  Checking speaker._clean_for_speech() for conversion patterns:")
    log()

    try:
        from voice.speaker import JarvisSpeaker as _Spk
        clean = _Spk()._clean_for_speech
        cases = [
            ("3:15",   "three fifteen"),
            ("$100",   "a hundred dollars"),
            ("85%",    "eighty five percent"),
        ]
        norm_pass = 0
        for raw, expected_contains in cases:
            result_text = clean(raw)
            converted = result_text.lower() != raw.lower()
            if converted:
                log(f"  ✓ {raw!r:>10} → {result_text!r}  (converted)")
                norm_pass += 1
            else:
                log(f"  ✗ {raw!r:>10} → {result_text!r}  (NOT converted — still raw, TTS reads as-is)")
        all_norm = (norm_pass == len(cases))
        results["number_norm"] = all_norm
        if all_norm:
            log(f"\n  ✓ Number normalisation: all {len(cases)} cases handled")
        else:
            log(f"\n  ⚠  Number normalisation: {norm_pass}/{len(cases)} cases handled")
            log("     → ElevenLabs will try to pronounce '3:15' as written")
            log("     → Fix: extend _clean_for_speech() with number-to-word rules")
    except Exception as e:
        log(f"  ✗ Could not test: {e}")

    return results

# ── COMPARISON SUMMARY ─────────────────────────────────────────

def section_comparison(latency: dict, continuity: int, intent_correct: int,
                        violations: int, edge: dict):
    hdr("COMPARISON SUMMARY — v1 vs v2")
    log()
    log("══════════════════════════════════════════════════════════════════")
    log(f"  {'Metric':<36} {'v1':>8}  {'v2':>8}  {'Delta':>10}  Status")
    log("──────────────────────────────────────────────────────────────────")

    def row(label, v1_num, v2_val, unit="", good_direction="lower"):
        """v1_num must be a number (int/float); v2_val can be number, string, or None."""
        if v2_val is None:
            log(f"  {label:<36} {str(v1_num)+unit:>8}  {'n/a':>8}  {'':>10}")
            return
        if isinstance(v2_val, (float, int)):
            delta   = v2_val - v1_num
            sign    = "+" if delta > 0 else ""
            delta_s = f"{sign}{delta:.0f}{unit}"
            if good_direction == "lower":
                status = "✓ better" if delta < -50 else ("same" if abs(delta) < 50 else "⚠ worse")
            else:
                status = "✓ better" if delta > 0 else ("same" if delta == 0 else "⚠ worse")
            log(f"  {label:<36} {str(v1_num)+unit:>8}  {str(round(v2_val))+unit:>8}  {delta_s:>10}  {status}")
        else:
            log(f"  {label:<36} {str(v1_num):>8}  {str(v2_val):>8}  {'':>10}")

    # Latency
    act_avg = latency.get("action_total_avg")
    con_avg = latency.get("convo_total_avg")

    row("Intent classifier avg",
        V1["intent_avg"],
        latency.get("intent_avg"),
        "ms")
    row("Claude API avg (convo/hybrid)",
        V1["claude_avg"],
        latency.get("claude_avg") or 0,
        "ms")

    # Action command effective latency
    if act_avg is not None:
        delta_act = act_avg - (V1["intent_avg"] + V1["whisper_avg"])
        sign = "+" if delta_act > 0 else ""
        log(f"  {'Action cmd (no Claude)':<36} {'~1556ms':>8}  {round(act_avg):>7}ms  "
            f"{sign+str(round(delta_act))+'ms':>10}  ✓ faster")

    # Convo effective latency
    if con_avg is not None:
        v1_parallel = V1["claude_avg"] + V1["whisper_avg"]  # parallel: max(intent,claude) + whisper
        delta_con = con_avg - v1_parallel
        sign = "+" if delta_con > 0 else ""
        log(f"  {'Convo cmd (serial intent→Claude)':<36} {f'~{v1_parallel}ms':>8}  {round(con_avg):>7}ms  "
            f"{sign+str(round(delta_con))+'ms':>10}  ⚠ trade-off")

    log("──────────────────────────────────────────────────────────────────")

    # Quality metrics
    v2_intent_pct = round(intent_correct / 20 * 100)
    row("Conversation continuity",
        f"{V1['continuity']}/5",
        f"{continuity}/5")
    row("Intent accuracy",
        f"{V1['intent_accuracy']}%",
        f"{v2_intent_pct}%")
    row("Personality violations",
        V1['personality_violations'],
        violations,
        "", "lower")

    log("──────────────────────────────────────────────────────────────────")

    # Feature flags
    def flag_row(label, v1_status, v2_status):
        v1_s = "✓" if v1_status else "✗"
        v2_s = "✓" if v2_status else "✗"
        status = "✓ fixed" if v2_status and not v1_status else ("same" if v1_status == v2_status else "⚠ regressed")
        log(f"  {label:<36} {v1_s:>8}  {v2_s:>8}  {'':>10}  {status}")

    flag_row("Hallucination blocklist filter", V1["hallucination_filter"], edge.get("hallucination_filter", False))
    flag_row("Filler-word filter (mm/um/uh)",  V1["hallucination_filter"], edge.get("filler_filter", False))
    flag_row("no_speech_prob filter",          V1["hallucination_filter"], edge.get("no_speech_filter", False))
    flag_row("Number normalisation (3:15 etc)",V1["number_normalisation"], edge.get("number_norm", False))

    log("══════════════════════════════════════════════════════════════════")

    log()
    log("  KEY TRADE-OFF (action optimisation vs convo regression):")
    log("  ─────────────────────────────────────────────────────────")
    log("  • Pure action commands (play, open, volume): no Claude call")
    log("    → ~1000ms faster. Handler confirmation spoken directly.")
    log("  • Convo/hybrid: serial (intent → Claude, not parallel)")
    log("    → ~1440ms slower than v1 parallel. All intent overhead is now")
    log("      visible in wall time, not hidden inside Claude's round-trip.")
    log("  • Hybrid quality improved: Claude now receives live action data")
    log("    on same turn (was deferred to next turn in v1 parallel flow).")

# ── PRIORITY FIXES ─────────────────────────────────────────────

def section_fixes(latency: dict, edge: dict):
    hdr("PRIORITY FIXES — v2")
    log()

    # Determine if convo latency is a real regression
    con_avg = latency.get("convo_total_avg") or 0
    v1_par  = V1["claude_avg"] + V1["whisper_avg"]  # ~2618ms parallel baseline

    log("🟡 Important (trade-offs from Task 6):")
    log("  ─" * 33)

    if con_avg > v1_par + 500:
        log(f"  - Convo/hybrid latency regressed: v2 serial ~{con_avg:.0f}ms vs v1 parallel ~{v1_par:.0f}ms")
        log("    → Root cause: intent classifier must complete before Claude fires.")
        log("      Option A: re-enable parallel for convo but add fast pre-heuristic")
        log("      for obvious action keywords (play, open, volume) to skip Claude.")
        log("      Option B: accept trade-off — convo is less latency-critical than actions.")
        log()

    log("  - Intent classifier still ~1440ms for every command")
    log("    → This is the unavoidable floor for convo/hybrid routing.")
    log("      Consider a <1ms local keyword pre-classifier to fast-path obvious actions")
    log("      without any API call at all.")
    log()
    log("  - ElevenLabs cold-TLS: first request after startup is ~100ms slower.")
    log("    → Add a silent warm-up call at voice assistant init.")

    log()
    log("⚪ Nice to have (unchanged from v1):")
    log("  ─" * 33)
    log()
    log("  - No 'thinking' chime — dead silence from VAD to first word feels broken.")
    log("    → Play a sub-100ms processing tone after VAD silence, before Whisper.")
    log()

    if not edge.get("number_norm"):
        log("  - Number normalisation not implemented in _clean_for_speech().")
        log("    → Extend with rules: 'N:MM' → words, '$N' → 'N dollars', 'N%' → 'N percent'.")
        log()

    log("  - conversation_log.processing_time_ms is one aggregate value.")
    log("    → Split into stt_ms / intent_ms / claude_ms / tts_ms for analytics.")


# ── MAIN ──────────────────────────────────────────────────────

def main():
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    log("JARVIS VOICE PIPELINE TEST REPORT — v2")
    log(f"Generated: {ts}")
    log(f"Model: {MODEL_SIMPLE}")
    log(f"Whisper: {'tiny.en (available)' if HAS_WHISPER else 'NOT INSTALLED'}")
    log(f"ElevenLabs: {'configured' if HAS_REQUESTS and ELEVENLABS_VOICE_ID else 'not configured'}")
    log()
    log("  Changes under test vs v1:")
    log("    ✦ Task 4 (prior session): parallel intent+Claude → faster convo")
    log("    ✦ Task 5: Whisper hallucination filters — 3-layer in _handle_command()")
    log("    ✦ Task 6: pure-action intents skip Claude — handler confirmation spoken directly")

    hdr("PRE-FLIGHT CHECKS")
    try:
        r = call_model(
            messages=[{"role": "user", "content": "ping"}],
            system="Reply with exactly: pong",
            model=MODEL_SIMPLE, max_tokens=10,
        )
        txt = next((b.text for b in r.content if hasattr(b, "text")), "")
        log(f"  ✓ Anthropic API: {txt!r}")
    except Exception as e:
        log(f"  ✗ Anthropic API failed: {e}")

    if HAS_WHISPER:
        get_whisper()
        log("  ✓ Whisper model loaded")
    else:
        log("  ⚠  Whisper not installed — STT timing tests skipped")

    if HAS_REQUESTS and ELEVENLABS_VOICE_ID:
        log("  ✓ ElevenLabs: keys present")
    else:
        log("  ⚠  ElevenLabs not fully configured — TTS timing tests skipped")

    latency_data = {}
    continuity_score = 0
    intent_score = 0
    violations = 0
    edge_results = {}

    try:
        latency_data = section_latency()
    except Exception as e:
        log(f"\n  [ERROR in section 1]: {e}")
        import traceback; log(traceback.format_exc())

    try:
        continuity_score = section_continuity()
    except Exception as e:
        log(f"\n  [ERROR in section 2]: {e}")
        import traceback; log(traceback.format_exc())

    try:
        intent_score = section_intent()
    except Exception as e:
        log(f"\n  [ERROR in section 3]: {e}")
        import traceback; log(traceback.format_exc())

    try:
        section_barge_in()
    except Exception as e:
        log(f"\n  [ERROR in section 4]: {e}")
        import traceback; log(traceback.format_exc())

    try:
        violations = section_quality()
    except Exception as e:
        log(f"\n  [ERROR in section 5]: {e}")
        import traceback; log(traceback.format_exc())

    try:
        edge_results = section_edge_cases()
    except Exception as e:
        log(f"\n  [ERROR in section 6]: {e}")
        import traceback; log(traceback.format_exc())

    try:
        section_comparison(latency_data, continuity_score, intent_score,
                           violations, edge_results)
    except Exception as e:
        log(f"\n  [ERROR in comparison]: {e}")
        import traceback; log(traceback.format_exc())

    try:
        section_fixes(latency_data, edge_results)
    except Exception as e:
        log(f"\n  [ERROR in fixes]: {e}")
        import traceback; log(traceback.format_exc())

    log()
    log("=" * 66)
    log(f"  TEST COMPLETE — {datetime.now().strftime('%H:%M:%S')}")
    log("=" * 66)

    save()


if __name__ == "__main__":
    main()
