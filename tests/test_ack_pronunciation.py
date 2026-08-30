"""
Regression tests for the garbled bare-wake acknowledgment ("yeahhuh"),
2026-07-24.

WHAT IT ACTUALLY WAS
    Not playback. Not the short-clip buffer runway. Synthesis.

    espeak-ng phonemizes "yeah" with a WORD-FINAL /h/:

        "Yeah?" -> jˈɛh?      "Yes?" -> jˈɛs?

    English has no word-final /h/ phoneme — /h/ only occurs syllable-initially —
    but espeak emits one for interjections like "yeah". Kokoro dutifully renders
    it as a distinct post-vowel aspiration, i.e. an audible "huh" tacked onto the
    end of the word.

    The 20ms energy envelope of the shipped clip shows it plainly: the burst for
    "yeah" decays to rms 0.0722 at t=0.36s and then RISES BACK to 0.1402 at
    t=0.40s before decaying again. That rebound is a second vocalisation, and it
    is 100% reproducible because it is baked into the phoneme string.

THE FIX
    Strip a word-final /h/ from the phoneme string and synthesize from phonemes.
    The repair is applied ONLY when it changes something, so every other
    utterance keeps the exact text path it had before.

    The rule is anchored to real word ends (end-of-string, whitespace, or
    punctuation) rather than "not followed by a vowel" — the looser version also
    ate the legitimate mid-word /h/ in "ahead" (ɐhˈɛd), whose /h/ is followed by
    a stress mark.
"""

from __future__ import annotations

import numpy as np
import pytest

from voice.local_speaker import repair_word_final_h

pytest.importorskip("kokoro_onnx")

from voice.local_voice import KOKORO_MODEL, KokoroTTS  # noqa: E402


# ── the repair rule, no models needed ────────────────────────────────────────

class TestWordFinalHRepair:

    @pytest.mark.parametrize("phonemes,expected", [
        ("jˈɛh?",                        "jˈɛ?"),           # Yeah?
        ("jˈɛh.",                        "jˈɛ."),           # Yeah.
        ("jˈɛh, wˌʌt?",                  "jˈɛ, wˌʌt?"),     # Yeah, what?
        ("jˈɛh aɪ dˈɪd ðæt",             "jˈɛ aɪ dˈɪd ðæt"),
        ("jˈɛh ˌoʊkˈeɪ.",                "jˈɛ ˌoʊkˈeɪ."),
    ])
    def test_strips_spurious_word_final_h(self, phonemes, expected):
        assert repair_word_final_h(phonemes) == expected

    @pytest.mark.parametrize("phonemes", [
        "ɡˌoʊ ɐhˈɛd.",                    # "Go ahead" — MID-word /h/, must stay
        "ɐhˈɛd ʌv skˈɛdʒuːl.",            # "Ahead of schedule"
        "aɪ hæv ðə ɹᵻpˈɔːɹt hˈɪɹ.",       # have / here
        "ðæt hˈæpənd æt hˈæf pˈæst θɹˈiː.",  # happened / half
        "ˈʌ hˈʌ?",                        # "Uh huh"
        "hiː hˈɜːd hɜː.",                 # he / heard / her
        "ðə hˈaʊs hɐz ɐ hjˈuːdʒ hˈɔːl.",  # house / has / huge / hall
        "hˈɑː!",                          # "Ha!"
        "blˈɑː blˈɑː.",                   # "Blah blah"
        "jˈɛs?",                          # "Yes?" — no /h/ at all
    ])
    def test_leaves_legitimate_h_alone(self, phonemes):
        assert repair_word_final_h(phonemes) == phonemes

    def test_is_a_no_op_for_ordinary_text(self):
        """The synthesis path only diverges when the repair bites."""
        ph = "aɪ hæv mˈuːvd jʊɹ tˈuː əklˈɑːk."
        assert repair_word_final_h(ph) == ph


# ── the acoustic property, needs the real model ──────────────────────────────

if not KOKORO_MODEL.exists():
    pytest.skip("Kokoro weights not fetched", allow_module_level=True)


@pytest.fixture(scope="module")
def tts():
    return KokoroTTS()


def _envelope(samples, rate, win=0.02):
    n = int(rate * win)
    return np.array([np.sqrt((samples[i:i + n] ** 2).mean())
                     for i in range(0, len(samples), n)])


def _rebound(samples, rate):
    """Largest energy RISE after a dip, following the global peak, normalised
    by the peak. A clean decaying tail scores near 0; a second vocal burst
    tacked onto the end scores high.

    Only meaningful for SHORT single-word utterances — a normal multi-syllable
    sentence legitimately scores ~0.9 because every syllable is a rise.
    """
    env = _envelope(samples, rate)
    peak = int(env.argmax())
    tail = env[peak:]
    running_min = np.minimum.accumulate(tail)
    return float((tail - running_min).max() / env.max())


REBOUND_LIMIT = 0.25   # measured: broken 0.370, repaired 0.155, "Yes?" 0.220


class TestAckSoundsClean:

    def test_ack_has_no_trailing_vocal_burst(self, tts):
        """THE BUG, measured acoustically rather than by ear."""
        from voice.local_speaker import ChunkedKokoroPlayer
        p = ChunkedKokoroPlayer(tts._kokoro, tts.voice, tts.lang)
        samples, rate = p._synth("Yeah?")
        samples = np.asarray(samples, dtype=np.float32)
        r = _rebound(samples, rate)
        assert r < REBOUND_LIMIT, (
            f"rebound {r:.3f} >= {REBOUND_LIMIT} — the ack has a second energy "
            f"burst after the word, i.e. the 'yeahhuh' artifact is back"
        )

    def test_unrepaired_ack_is_what_we_are_protecting_against(self, tts):
        """Pin the baseline: synthesizing the raw text still exhibits the
        artifact, so the assertion above is testing the repair, not luck."""
        samples, rate = tts._kokoro.create("Yeah?", voice=tts.voice, lang=tts.lang)
        samples = np.asarray(samples, dtype=np.float32)
        assert _rebound(samples, rate) > REBOUND_LIMIT

    def test_repair_shortens_the_clip(self, tts):
        """The artifact was real audio; removing it must remove duration."""
        from voice.local_speaker import ChunkedKokoroPlayer
        p = ChunkedKokoroPlayer(tts._kokoro, tts.voice, tts.lang)
        fixed, rate = p._synth("Yeah?")
        raw, _ = tts._kokoro.create("Yeah?", voice=tts.voice, lang=tts.lang)
        assert len(fixed) < len(raw)

    def test_ordinary_sentence_is_untouched_by_the_repair(self, tts):
        """No /h/ to fix → byte-identical to the plain text path."""
        from voice.local_speaker import ChunkedKokoroPlayer
        text = "I have moved your two o'clock to four."
        p = ChunkedKokoroPlayer(tts._kokoro, tts.voice, tts.lang)
        viaP, _ = p._synth(text)
        direct, _ = tts._kokoro.create(text, voice=tts.voice, lang=tts.lang)
        assert np.array_equal(np.asarray(viaP), np.asarray(direct))
