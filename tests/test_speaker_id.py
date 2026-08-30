"""Verification for local speaker-ID (voice/speaker_id.py).

RUN UNDER .venv-voiceid (the isolated SpeechBrain stack), not the main venv:

    .venv-voiceid/bin/python -m pytest tests/test_speaker_id.py -v

Under the main venv speechbrain is absent and every model test SKIPs, matching
tests/test_local_voice.py.

These tests make ZERO Anthropic/LLM calls — voice.speaker_id imports no
config/anthropic (asserted by test_module_makes_no_llm_import).

Test material is LibriSpeech dev-clean (CC BY 4.0), fetched once to
~/Library/Caches/jarvis/librispeech. No live microphone recording of the real
user exists yet, so every number here is measured on read speech from a quiet
studio; see the session report for what still needs a real enrolment.

Each speaker is enrolled on one chapter and verified against a DIFFERENT
chapter, so a pass means the embedding generalised to a new recording session
rather than memorising one.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("speechbrain")
pytest.importorskip("soundfile")

import soundfile as sf

from voice.speaker_id import (
    DEFAULT_THRESHOLD,
    EMBED_DIM,
    MIN_SECONDS,
    SpeakerEncoder,
    SpeakerRegistry,
    cosine,
    equal_error_threshold,
)

LIBRISPEECH = Path.home() / "Library/Caches/jarvis/librispeech/LibriSpeech/dev-clean"
if not LIBRISPEECH.exists():
    pytest.skip("LibriSpeech dev-clean not fetched", allow_module_level=True)

SR = 16_000
# Three enrolled speakers (M, F, F) plus one never enrolled, used as the
# unknown-voice case. Speaker 1988 is deliberately excluded: its chapter 148538
# is an out-of-distribution recording for that label (0.19-0.25 against the same
# speaker's other chapters despite 0.90 internal consistency), so it measures a
# dataset defect rather than the verifier.
ENROLLED = ["1272", "1462", "1673"]
UNKNOWN = "174"
# (test speaker, claimed identity) — the hardest impostor pair in dev-clean.
# Kept in the enrolled set on purpose: cherry-picking easy speakers would make
# the suite look better than the verifier actually is.
HARD_PAIR = ("1673", "1462")


def _chapters(spk: str) -> list[Path]:
    return sorted(d for d in (LIBRISPEECH / spk).iterdir() if d.is_dir())


def _clips(spk: str, chapter_idx: int, n: int) -> list[np.ndarray]:
    ch = _chapters(spk)[chapter_idx]
    return [sf.read(str(f), dtype="float32")[0] for f in sorted(ch.glob("*.flac"))[:n]]


@pytest.fixture(scope="session")
def encoder():
    e = SpeakerEncoder()
    e.warm()
    return e


@pytest.fixture(scope="session")
def registry(encoder):
    """Enrolled on chapter 0 only; all tests verify against chapter 1."""
    reg = SpeakerRegistry(encoder=encoder, path=None)
    for spk in ENROLLED:
        reg.enroll(spk, _clips(spk, 0, 5), save=False)
    return reg


# ── Embeddings ────────────────────────────────────────────────

def test_embedding_shape_and_normalisation(encoder):
    emb = encoder.embed(_clips(ENROLLED[0], 0, 1)[0])
    assert emb.shape == (EMBED_DIM,)
    assert np.isclose(np.linalg.norm(emb), 1.0, atol=1e-5)


def test_enrolment_records_quality_metadata(registry):
    prof = registry.profiles[ENROLLED[0]]
    assert prof.n_samples == 5
    assert prof.total_seconds > MIN_SECONDS
    assert np.isclose(np.linalg.norm(prof.centroid), 1.0, atol=1e-5)
    # Healthy single-session enrolments measure 0.77-0.90 self-consistency.
    assert prof.self_consistency > 0.6, prof.self_consistency
    assert not prof.is_incoherent


# ── Same speaker: high score, accept ──────────────────────────

@pytest.mark.parametrize("spk", ENROLLED)
def test_same_speaker_accepts_across_sessions(registry, spk):
    for clip in _clips(spk, 1, 3):
        r = registry.verify(clip, spk)
        assert r.accept, f"{spk} rejected against itself: {r.score:.3f}"
        assert r.score > DEFAULT_THRESHOLD


# ── Different speaker: low score, reject ──────────────────────

def test_different_speakers_reject(registry):
    """Every cross-speaker pair must fall below threshold, except the one
    documented collision that test_known_hard_pair_* pins separately."""
    failures = []
    for spk in ENROLLED:
        for clip in _clips(spk, 1, 3):
            for claimed in ENROLLED:
                if claimed == spk or (spk, claimed) == HARD_PAIR:
                    continue
                r = registry.verify(clip, claimed)
                if r.accept:
                    failures.append((spk, claimed, round(r.score, 3)))
    assert not failures, f"false accepts: {failures}"


def test_known_hard_pair_collides_but_identify_resolves_it(registry):
    """The honest limitation, pinned rather than hidden.

    1673-vs-1462 is the highest impostor score in the entire dev-clean
    calibration (0.510 across 7,410 trials) and it clears DEFAULT_THRESHOLD, so
    1:1 verify() false-accepts it. 1:N identify() still resolves it correctly,
    because the genuine score (0.85-0.87) beats the impostor by a wide margin —
    ranking is robust exactly where an absolute threshold is not.

    Pinned so that a regression in either direction shows up: if the collision
    disappears (score normalisation landed) or worsens (margin collapses), this
    test says so.
    """
    target, impostor = HARD_PAIR
    gaps = []
    for clip in _clips(target, 1, 3):
        genuine = registry.verify(clip, target).score
        false_score = registry.verify(clip, impostor).score
        assert genuine > false_score, "ranking inverted — worse than documented"
        gaps.append(genuine - false_score)
        # 1:N must still pick the right speaker despite the collision.
        assert registry.identify(clip).speaker == target

    assert min(gaps) > 0.3, f"genuine/impostor margin collapsed: {gaps}"


def test_same_speaker_outscores_impostors_by_margin(registry):
    """The genuine score must beat every impostor score for the same clip —
    a ranking check, independent of where the threshold happens to sit."""
    for spk in ENROLLED:
        clip = _clips(spk, 1, 1)[0]
        genuine = registry.verify(clip, spk).score
        impostors = [
            registry.verify(clip, other).score for other in ENROLLED if other != spk
        ]
        assert genuine > max(impostors) + 0.2, (spk, genuine, impostors)


# ── Identification (1:N) ──────────────────────────────────────

def test_identify_picks_the_right_speaker(registry):
    for spk in ENROLLED:
        for clip in _clips(spk, 1, 2):
            r = registry.identify(clip)
            assert r.speaker == spk, f"identified as {r.speaker} ({r.score:.3f})"
            assert r.accept


def test_identify_rejects_unenrolled_voice(registry):
    """An unknown speaker must come back as None, not the nearest profile."""
    for clip in _clips(UNKNOWN, 0, 3):
        r = registry.identify(clip)
        assert r.speaker is None, f"unknown voice matched {r.speaker} at {r.score:.3f}"
        assert not r.accept


# ── Guards ────────────────────────────────────────────────────

def test_enrolment_refuses_too_short_sample(registry, encoder):
    reg = SpeakerRegistry(encoder=encoder, path=None)
    tiny = np.zeros(int(SR * (MIN_SECONDS / 2)), dtype=np.float32)
    with pytest.raises(ValueError, match="below the"):
        reg.enroll("tiny", [tiny], save=False)


def test_verify_flags_short_audio_without_forcing_reject(registry):
    """Short clips are annotated, not vetoed: a high score on brief audio is
    still trustworthy (impostor scores barely move with duration), so the flag
    exists to tell the caller a LOW score is uninformative."""
    spk = ENROLLED[0]
    clip = _clips(spk, 1, 1)[0][: int(SR * 1.0)]
    r = registry.verify(clip, spk)
    assert r.too_short
    assert r.duration_s == pytest.approx(1.0, abs=0.01)


def test_verify_unknown_name_raises(registry):
    with pytest.raises(KeyError):
        registry.verify(_clips(ENROLLED[0], 1, 1)[0], "nobody")


# ── Persistence ───────────────────────────────────────────────

def test_registry_roundtrips_through_disk(registry, encoder, tmp_path):
    path = tmp_path / "speakers.json"
    saved = SpeakerRegistry(encoder=encoder, path=path)
    saved.profiles = dict(registry.profiles)
    saved.save()

    loaded = SpeakerRegistry(encoder=encoder, path=path)
    assert set(loaded.profiles) == set(ENROLLED)
    for spk in ENROLLED:
        a, b = registry.profiles[spk], loaded.profiles[spk]
        assert np.allclose(a.centroid, b.centroid, atol=1e-6)
        assert a.n_samples == b.n_samples
        assert b.self_consistency == pytest.approx(a.self_consistency)
    # A reloaded profile must still verify its own speaker.
    assert loaded.verify(_clips(ENROLLED[0], 1, 1)[0], ENROLLED[0]).accept


# ── Threshold helper (pure, no model) ─────────────────────────

def test_equal_error_threshold_finds_the_crossing():
    same = [0.8, 0.75, 0.9, 0.6]
    diff = [0.1, 0.2, 0.05, 0.3]
    thr, eer = equal_error_threshold(same, diff)
    assert 0.3 < thr <= 0.6
    assert eer == 0.0          # these sets are perfectly separable


def test_equal_error_threshold_requires_both_sides():
    with pytest.raises(ValueError):
        equal_error_threshold([0.8], [])


def test_cosine_is_scale_invariant():
    v = np.array([1.0, 2.0, 3.0])
    assert cosine(v, v * 5) == pytest.approx(1.0)
    assert cosine(v, -v) == pytest.approx(-1.0)


# ── Isolation guarantee ───────────────────────────────────────

def test_module_makes_no_llm_import():
    """Importing voice.speaker_id must not pull in anthropic or the main app's
    config — structural proof that voice-ID cannot make an LLM/API call.
    Checked via sys.modules (what actually got imported), not source text."""
    import importlib
    import sys

    for mod in ("anthropic", "config.config", "core.api_client"):
        sys.modules.pop(mod, None)
    importlib.reload(importlib.import_module("voice.speaker_id"))

    assert "anthropic" not in sys.modules
    assert "config.config" not in sys.modules
    assert "core.api_client" not in sys.modules
