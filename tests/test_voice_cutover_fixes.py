"""
Regression tests for two bugs found in the first real-voice test of the local
pipeline (post-P5 Moonshine+Kokoro cutover).

BUG 1 — "AM" spoken as the verb "am".
    Asking "what time is it" at 12:04 produced audio that said "twelve oh four
    AM" with the AM pronounced like "I *am* hungry".

    The cause was NOT a missing normalisation step — _normalise_for_speech has
    handled times since long before the cutover. It was _time_to_words LOWER-
    CASING the suffix: `result += " " + suffix.lower()`. Under ElevenLabs that
    was harmless, but Kokoro's espeak-ng G2P resolves the two spellings
    differently:

        "twelve oh four am"  -> twˈɛlv ˈoʊ fˈɔːɹ æm        <- the verb
        "twelve oh four AM"  -> twˈɛlv ˈoʊ fˈɔːɹ ˌeɪˈɛm    <- "ay-em"

    So the fix is to stop destroying the casing the abbreviation needs. It lives
    in _time_to_words, which is on the SHARED TTS input path
    (_normalise_for_speech), so it covers both the hardcoded instant-answer
    strings and any "3:15 PM" Claude generates.

BUG 2 — a bare wake word acked twice.
    Two "Jarvis." utterances 4.3s apart each produced a "Yeah?" ack. The UI
    text was deduped by the _emit_ui gate; the audio was not, so the speaker
    said "Yeah?" twice while the transcript showed it once. These tests pin the
    two channels together so they cannot drift apart again.
"""

import re
import time
from unittest.mock import MagicMock

import pytest

from voice.speaker import JarvisSpeaker, _time_to_words
import voice.voice_assistant as va_mod
from voice.voice_assistant import VoiceAssistant, UI_DEDUP_SECONDS


# ── helpers ──────────────────────────────────────────────────────────────────

def _norm(text: str) -> str:
    """Run the shared TTS normaliser without building a real speaker."""
    return JarvisSpeaker._normalise_for_speech(object.__new__(JarvisSpeaker), text)


def _says_the_verb_am(text: str) -> bool:
    """True if a standalone lowercase 'am' survives — the token espeak-ng reads
    as /æm/. Uppercase 'AM' is fine; that's what we want to emit."""
    return re.search(r'(?<![A-Za-z])am\b', text) is not None


# ── BUG 1: AM/PM ─────────────────────────────────────────────────────────────

class TestTimeSuffixPronunciation:

    def test_instant_answer_does_not_emit_the_verb_am(self):
        """The exact string the instant-answer path produced in the bug report."""
        out = _norm("It's 12:04 AM.")
        assert not _says_the_verb_am(out), (
            f"{out!r} contains a bare lowercase 'am' — Kokoro reads that as the "
            f"verb, which is the reported bug"
        )
        assert "AM" in out

    def test_time_is_still_expanded_to_words(self):
        """The fix must not regress the digit expansion that already worked."""
        assert _norm("It's 12:04 AM.") == "It's twelve oh four AM."

    def test_pm_is_preserved_too(self):
        out = _norm("It's 3:15 PM.")
        assert out == "It's three fifteen PM."

    def test_lowercase_input_is_upcased(self):
        """Claude writes '9:05 am' as often as '9:05 AM'; both must speak right."""
        out = _norm("Your flight is at 9:05 am.")
        assert not _says_the_verb_am(out)
        assert "nine oh five AM" in out

    def test_claude_generated_sentence_is_covered_by_the_shared_path(self):
        """Bug 1 is fixed in _normalise_for_speech, not in the instant-answer
        handler, so arbitrary LLM prose gets the same treatment."""
        out = _norm("You have a dentist appointment at 11:30 am and a call at 2:00 pm.")
        assert not _says_the_verb_am(out)
        assert "eleven thirty AM" in out
        assert "two o'clock PM" in out

    def test_suffixless_times_are_unchanged(self):
        assert _norm("The timer is set for 10:30.") == "The timer is set for ten thirty."

    def test_the_english_verb_am_is_left_alone(self):
        """Only the time suffix is upcased — ordinary prose must not be touched."""
        out = _norm("I am ready.")
        assert out == "I am ready."

    def test_time_to_words_directly(self):
        assert _time_to_words("12", "04", "AM") == "twelve oh four AM"
        assert _time_to_words("12", "04", "am") == "twelve oh four AM"
        assert _time_to_words("3", "15", "pm") == "three fifteen PM"
        assert _time_to_words("12", "04", "") == "twelve oh four"


# ── BUG 2: duplicate bare-wake ack ───────────────────────────────────────────

def _stub_va():
    """A VoiceAssistant with just enough state for the empty-command path."""
    va = object.__new__(VoiceAssistant)
    va.processing = False
    va._followup_depth = 0
    va._commitment_review = None
    va._awaiting_followup = False
    va._interrupted_response = None
    va._pending_message = None
    va._pending_proactive = None
    va._pending_thread_card = None
    va.vision_control = None
    va._last_emit = {"content": "", "t": 0.0}
    va._last_ack = 0.0
    va.speaker = MagicMock()
    va.speaker.reset.return_value = 1
    va.listener = MagicMock()
    va.listener.quiet_mode = False
    va.listener.ui_muted = False
    va.ui_emit = MagicMock()
    va.ui_state = None
    return va


class TestBareWakeAckDedup:

    def test_single_bare_wake_speaks_once(self):
        va = _stub_va()
        va.on_command("")
        assert va.speaker.speak.call_count == 1
        assert va.speaker.speak.call_args[0][0] == "Yeah?"

    def test_rapid_second_bare_wake_does_not_speak_again(self):
        """The reported bug: UI deduped, audio did not."""
        va = _stub_va()
        va.on_command("")
        va.on_command("")
        assert va.speaker.speak.call_count == 1, (
            "the second bare wake word within the dedup window must not produce "
            "a second spoken 'Yeah?'"
        )

    def test_audio_and_ui_dedup_agree(self):
        """The core defect was the two channels disagreeing. Whatever the window
        is, both must suppress the same duplicate."""
        va = _stub_va()
        va.on_command("")
        va.on_command("")
        jarvis_emits = [c for c in va.ui_emit.call_args_list if c[0][0] == "jarvis"]
        assert len(jarvis_emits) == va.speaker.speak.call_count == 1

    def test_bare_wake_after_the_window_acks_again(self):
        """A deliberate retry well after the ack finished still deserves an
        answer — silence there would be a worse bug than the duplicate."""
        va = _stub_va()
        va.on_command("")
        va._last_ack -= (UI_DEDUP_SECONDS + 1.0)
        va._last_emit["t"] -= (UI_DEDUP_SECONDS + 1.0)
        va.on_command("")
        assert va.speaker.speak.call_count == 2

    def test_dedup_does_not_suppress_real_commands(self):
        """The gate is scoped to the bare-wake ack only. A repeated real command
        must never be silently swallowed."""
        va = _stub_va()
        va.on_command("")
        va._handle_wit_command = MagicMock(return_value="tone adjusted")
        va.on_command("be more yourself")
        assert va.speaker.speak.call_count == 2

    def test_ack_window_matches_the_ui_gate(self):
        """Pin the shared constant so the two paths cannot drift apart."""
        va = _stub_va()
        va.on_command("")
        first = va.speaker.speak.call_count
        va._last_ack -= (UI_DEDUP_SECONDS - 0.5)
        va._last_emit["t"] -= (UI_DEDUP_SECONDS - 0.5)
        va.on_command("")
        assert va.speaker.speak.call_count == first, "still inside the window"
