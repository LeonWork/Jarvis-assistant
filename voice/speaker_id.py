"""Fully-local speaker verification / voice-ID (Voice Session C).

Runs INSIDE .venv-voiceid (SpeechBrain + torch). Imports nothing from the main
app — no config.config, no anthropic — so this module structurally cannot make
an LLM/API call, the same contract as voice/local_voice.py.

    audio ──▶ ECAPA-TDNN encoder ──▶ 192-d embedding ──▶ cosine vs enrolled
                                                          centroid ──▶ accept/reject

Provider replaced vs the previous plan:
    Picovoice Eagle  ->  SpeechBrain ECAPA-TDNN (spkrec-ecapa-voxceleb)

Eagle was dropped because its signup is gated behind a company email address.
SpeechBrain and the pretrained checkpoint are both Apache-2.0, no signup, no
paid tier, and the model runs on CPU offline once cached.

Enrollment averages several utterances into one L2-normalised centroid; that is
the standard speaker-verification recipe and it is what makes the score stable
across a phrase the speaker has never said before (text-independent).

Scores are plain cosine similarity in [-1, 1]. See DEFAULT_THRESHOLD for the
calibration behind the operating point.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# ── Model + storage locations ─────────────────────────────────
ECAPA_SOURCE = os.getenv("JARVIS_ECAPA_SOURCE", "speechbrain/spkrec-ecapa-voxceleb")
ECAPA_DIR = Path(
    os.getenv("JARVIS_ECAPA_DIR", Path.home() / "Library" / "Caches" / "jarvis" / "ecapa")
)
REGISTRY_PATH = Path(
    os.getenv("JARVIS_SPEAKER_REGISTRY", Path.home() / "Library" / "Caches" / "jarvis" / "speakers.json")
)

SAMPLE_RATE = 16_000   # ECAPA-TDNN is trained at 16 kHz mono
EMBED_DIM = 192

# Calibrated on LibriSpeech dev-clean: 39 speakers (20M/19F), 195 genuine and
# 7,410 impostor trials, enrolled on one chapter and tested on a *different*
# chapter so the score reflects a new recording session, not a replayed one.
#   equal-error rate  0.49% @ 0.382
#   threshold 0.40    FAR 0.283%  FRR 0.513%
#   threshold 0.45    FAR 0.054%  FRR 1.026%   <- chosen
#   threshold 0.50    FAR 0.013%  FRR 3.590%
# 0.45 sits deliberately above the EER point. The two errors are not equally
# expensive here: a false accept hands a stranger the command surface, while a
# false reject just means saying it again. 0.45 cuts false accepts ~20x versus
# the EER point for one extra false reject in 200.
DEFAULT_THRESHOLD = float(os.getenv("JARVIS_SPEAKER_THRESHOLD", "0.45"))

# Verification degrades hard on short audio, and asymmetrically: truncating the
# test clip drags GENUINE scores down (mean 0.79 full -> 0.64 at 2s -> 0.45 at
# 1s) while impostor scores barely move (0.114 -> 0.104 -> 0.088). At 1s the
# false-reject rate is 50%; at 2s it is 3.3%. So short audio makes Jarvis fail
# to recognise its own user — it does NOT let strangers in. That asymmetry is
# why `too_short` annotates the result instead of forcing a reject: a high score
# on a brief clip is still trustworthy, a LOW one is simply uninformative and
# the caller should collect more audio before concluding anything.
MIN_SECONDS = 2.0
# Enrolment quality floor: fewer/shorter samples than this yields a centroid
# that drifts on unseen phrases.
RECOMMENDED_ENROLL_SECONDS = 15.0


def _to_float32_mono(audio: np.ndarray) -> np.ndarray:
    """Coerce int16/float PCM (any shape) to mono float32 in [-1, 1]."""
    a = np.asarray(audio)
    if a.ndim > 1:
        a = a.mean(axis=1)
    if a.dtype == np.int16:
        a = a.astype(np.float32) / 32768.0
    else:
        a = a.astype(np.float32)
    return a


def _l2_normalize(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine similarity of two embeddings (safe on unnormalised input)."""
    return float(np.dot(_l2_normalize(np.asarray(a)), _l2_normalize(np.asarray(b))))


# ── Encoder: ECAPA-TDNN ───────────────────────────────────────

class SpeakerEncoder:
    """Wraps the SpeechBrain ECAPA-TDNN speaker encoder.

    The checkpoint is fetched from HF once into ECAPA_DIR; afterwards this runs
    fully offline (set HF_HUB_OFFLINE=1 to prove it). Weights load lazily so
    constructing the encoder stays cheap — call warm() to pay the ~5s model load
    up front rather than on the first utterance.
    """

    def __init__(self, source: str = ECAPA_SOURCE, savedir: Path = ECAPA_DIR, device: str = "cpu"):
        self.source = source
        self.savedir = Path(savedir)
        self.device = device
        self._encoder = None

    def warm(self) -> None:
        if self._encoder is None:
            from speechbrain.inference.speaker import EncoderClassifier
            self._encoder = EncoderClassifier.from_hparams(
                source=self.source,
                savedir=str(self.savedir),
                run_opts={"device": self.device},
            )

    def embed(self, audio: np.ndarray, rate: int = SAMPLE_RATE) -> np.ndarray:
        """audio: mono PCM (int16 or float) at `rate`. Returns a 192-d
        L2-normalised embedding. Normalising here means every downstream
        comparison is a plain dot product and centroids average correctly."""
        self.warm()
        import torch

        a = _to_float32_mono(audio)
        if rate != SAMPLE_RATE:
            import torchaudio
            a = torchaudio.functional.resample(
                torch.from_numpy(a), rate, SAMPLE_RATE
            ).numpy()
        with torch.no_grad():
            emb = self._encoder.encode_batch(torch.from_numpy(a).unsqueeze(0))
        return _l2_normalize(emb.squeeze().cpu().numpy().astype(np.float32))


# ── Enrolled speaker profiles ─────────────────────────────────

@dataclass
class SpeakerProfile:
    """One enrolled speaker: the averaged embedding plus the provenance needed
    to judge whether the enrolment was good enough to trust."""

    name: str
    centroid: np.ndarray
    n_samples: int
    total_seconds: float
    self_consistency: float | None = None
    created_at: float = field(default_factory=time.time)

    @property
    def is_weak(self) -> bool:
        """True when the enrolment is thin enough that scores may drift."""
        return self.n_samples < 3 or self.total_seconds < RECOMMENDED_ENROLL_SECONDS

    @property
    def is_incoherent(self) -> bool:
        """True when the enrolment clips disagree with each other.

        Healthy single-session enrolments measure 0.77-0.90 self-consistency on
        LibriSpeech; below ~0.6 usually means one clip has a different voice in
        it, heavy noise, or near-silence. Caveat: this only catches enrolment
        sets that are internally inconsistent. It CANNOT catch a set that is
        internally tight but unrepresentative of how the speaker usually sounds
        — the LibriSpeech 1988/148538 failure mode, where one recording session
        scored 0.90 internally yet 0.19-0.25 against the same speaker's other
        sessions. Only enrolling across multiple sessions defends against that.
        """
        return self.self_consistency is not None and self.self_consistency < 0.6

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "centroid": [float(x) for x in self.centroid],
            "n_samples": self.n_samples,
            "total_seconds": self.total_seconds,
            "self_consistency": self.self_consistency,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> SpeakerProfile:
        sc = d.get("self_consistency")
        return cls(
            name=d["name"],
            centroid=np.asarray(d["centroid"], dtype=np.float32),
            n_samples=int(d["n_samples"]),
            total_seconds=float(d["total_seconds"]),
            self_consistency=float(sc) if sc is not None else None,
            created_at=float(d.get("created_at", 0.0)),
        )


@dataclass
class VerificationResult:
    speaker: str | None
    score: float
    accept: bool
    threshold: float
    duration_s: float
    too_short: bool
    runner_up: str | None = None
    runner_up_score: float | None = None

    @property
    def margin(self) -> float:
        """Distance from the decision boundary. Small margins are the ones
        worth logging — they are where the threshold choice actually bites."""
        return self.score - self.threshold


# ── Registry: enrolment + verification ────────────────────────

class SpeakerRegistry:
    """Enrol speakers from reference audio, then verify/identify new audio.

    JSON-backed so an enrolment survives a restart. Nothing here is wired into
    a live dispatch path — this is a library, same as local_voice.py.
    """

    def __init__(
        self,
        encoder: SpeakerEncoder | None = None,
        path: Path | None = REGISTRY_PATH,
        threshold: float = DEFAULT_THRESHOLD,
    ):
        self.encoder = encoder or SpeakerEncoder()
        self.path = Path(path) if path is not None else None
        self.threshold = threshold
        self.profiles: dict[str, SpeakerProfile] = {}
        if self.path is not None and self.path.exists():
            self.load()

    # ── enrolment ──
    def enroll(
        self,
        name: str,
        samples: list[np.ndarray],
        rate: int = SAMPLE_RATE,
        save: bool = True,
    ) -> SpeakerProfile:
        """Build a profile from several reference utterances.

        Each sample is embedded and L2-normalised, then averaged and
        re-normalised. Averaging in the normalised space keeps one loud or long
        utterance from dominating the centroid.
        """
        if not samples:
            raise ValueError(f"enroll({name!r}): no samples given")

        embeddings, total_s = [], 0.0
        for i, s in enumerate(samples):
            a = _to_float32_mono(s)
            dur = len(a) / rate
            if dur < MIN_SECONDS:
                raise ValueError(
                    f"enroll({name!r}): sample {i} is {dur:.2f}s, below the "
                    f"{MIN_SECONDS}s floor — ECAPA embeddings are unreliable there."
                )
            embeddings.append(self.encoder.embed(a, rate=rate))
            total_s += dur

        stacked = np.stack(embeddings)
        centroid = _l2_normalize(np.mean(stacked, axis=0))

        # Leave-one-out agreement: score each clip against the centroid of the
        # others, so a single odd clip can't hide inside the average it skewed.
        consistency = None
        if len(embeddings) > 1:
            loo = [
                float(np.dot(e, _l2_normalize(np.mean(np.delete(stacked, i, axis=0), axis=0))))
                for i, e in enumerate(embeddings)
            ]
            consistency = float(np.mean(loo))

        profile = SpeakerProfile(
            name=name,
            centroid=centroid,
            n_samples=len(samples),
            total_seconds=total_s,
            self_consistency=consistency,
        )
        self.profiles[name] = profile
        if save:
            self.save()
        return profile

    # ── verification (1:1) ──
    def verify(
        self,
        audio: np.ndarray,
        name: str,
        rate: int = SAMPLE_RATE,
    ) -> VerificationResult:
        """Score `audio` against one enrolled speaker: is this that person?"""
        if name not in self.profiles:
            raise KeyError(f"no enrolled speaker named {name!r}")
        a = _to_float32_mono(audio)
        dur = len(a) / rate
        emb = self.encoder.embed(a, rate=rate)
        score = float(np.dot(emb, self.profiles[name].centroid))
        return VerificationResult(
            speaker=name,
            score=score,
            accept=score >= self.threshold,
            threshold=self.threshold,
            duration_s=dur,
            too_short=dur < MIN_SECONDS,
        )

    # ── identification (1:N) ──
    def identify(self, audio: np.ndarray, rate: int = SAMPLE_RATE) -> VerificationResult:
        """Score `audio` against every enrolled speaker and return the best.

        `accept` still gates on the threshold, so an unknown voice comes back as
        speaker=None rather than being forced onto the nearest enrolled profile.
        The runner-up is reported because a close first/second pair means the
        enrolled voices are hard to tell apart, which is a different failure
        from "nobody matched".
        """
        if not self.profiles:
            raise RuntimeError("no speakers enrolled")
        a = _to_float32_mono(audio)
        dur = len(a) / rate
        emb = self.encoder.embed(a, rate=rate)

        ranked = sorted(
            ((float(np.dot(emb, p.centroid)), n) for n, p in self.profiles.items()),
            reverse=True,
        )
        best_score, best_name = ranked[0]
        accept = best_score >= self.threshold
        return VerificationResult(
            speaker=best_name if accept else None,
            score=best_score,
            accept=accept,
            threshold=self.threshold,
            duration_s=dur,
            too_short=dur < MIN_SECONDS,
            runner_up=ranked[1][1] if len(ranked) > 1 else None,
            runner_up_score=ranked[1][0] if len(ranked) > 1 else None,
        )

    # ── persistence ──
    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "model": self.encoder.source,
            "threshold": self.threshold,
            "profiles": [p.to_dict() for p in self.profiles.values()],
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        tmp.replace(self.path)   # atomic: a crash mid-write can't corrupt the registry

    def load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        payload = json.loads(self.path.read_text())
        self.profiles = {
            d["name"]: SpeakerProfile.from_dict(d) for d in payload.get("profiles", [])
        }

    def remove(self, name: str, save: bool = True) -> bool:
        existed = self.profiles.pop(name, None) is not None
        if existed and save:
            self.save()
        return existed


# ── Threshold calibration helper ──────────────────────────────

def equal_error_threshold(
    same_scores: list[float], diff_scores: list[float]
) -> tuple[float, float]:
    """Return (threshold, eer) where false-accept and false-reject rates cross.

    Used to justify DEFAULT_THRESHOLD from measured data rather than folklore;
    the tests call this so the operating point is re-derivable, not a magic
    number that rots silently.
    """
    if not same_scores or not diff_scores:
        raise ValueError("need both same-speaker and different-speaker scores")
    candidates = sorted(set(same_scores) | set(diff_scores))
    best, best_gap = (candidates[0], 1.0), float("inf")
    for t in candidates:
        frr = sum(s < t for s in same_scores) / len(same_scores)
        far = sum(s >= t for s in diff_scores) / len(diff_scores)
        gap = abs(far - frr)
        if gap < best_gap:
            best_gap, best = gap, (float(t), (far + frr) / 2)
    return best
