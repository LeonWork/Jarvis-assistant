"""Unit tests for the Moonshine greedy-decode repetition guard.

These test the pure helpers (_strip_repetition_loop, _decode_max_len) directly —
no model load, no audio, no venv gating — so they run everywhere and pin the
exact failure mode seen live:

    "what day is it it's it's it's it's…"   (a token cycle running to max_len)

The end-to-end audio proof (real speech that actually loops in Moonshine base)
lives in tests/test_local_voice.py, gated behind .venv-voice.
"""
from __future__ import annotations

from voice.local_voice import _decode_max_len, _strip_repetition_loop


# ── _strip_repetition_loop ────────────────────────────────────

def test_unigram_loop_collapses_to_one():
    # "no no no no no no" -> "no"
    ids = [1, 40] + [77] * 20 + [2]
    out = _strip_repetition_loop(ids)
    assert out == [1, 40, 77]


def test_bigram_loop_collapses_to_one_cycle():
    # real content [10,11,12] then "it's"=[90,91] looping
    ids = [1, 10, 11, 12] + [90, 91] * 15
    out = _strip_repetition_loop(ids)
    assert out == [1, 10, 11, 12, 90, 91]


def test_trigram_loop_collapses():
    # "try to X" cycle
    ids = [1, 5] + [30, 31, 32] * 12
    out = _strip_repetition_loop(ids)
    assert out == [1, 5, 30, 31, 32]


def test_no_loop_left_untouched():
    ids = [1, 10, 11, 12, 13, 14, 2]
    assert _strip_repetition_loop(ids) == ids


def test_legit_double_and_triple_repeat_preserved():
    # "bye bye" and "no no no" are below the 4-rep threshold — must survive
    assert _strip_repetition_loop([1, 55, 55, 2]) == [1, 55, 55, 2]
    assert _strip_repetition_loop([1, 77, 77, 77, 2]) == [1, 77, 77, 77, 2]


def test_earliest_loop_wins_over_later_content():
    # a loop that starts early is cut at its onset, keeping one copy
    ids = [1, 9] + [50] * 10 + [60, 61]
    assert _strip_repetition_loop(ids) == [1, 9, 50]


def test_four_reps_is_the_threshold():
    # exactly 4 repeats collapses; 3 does not
    assert _strip_repetition_loop([1, 7, 7, 7, 7]) == [1, 7]
    assert _strip_repetition_loop([1, 7, 7, 7]) == [1, 7, 7, 7]


def test_empty_and_singleton_safe():
    assert _strip_repetition_loop([]) == []
    assert _strip_repetition_loop([1]) == [1]
    assert _strip_repetition_loop([1, 2]) == [1, 2]


# ── _decode_max_len ───────────────────────────────────────────

def test_max_len_never_below_floor():
    assert _decode_max_len(0.0) == 16
    assert _decode_max_len(-1.0) == 16  # defensive: never below the floor


def test_max_len_scales_with_duration():
    # 2s of speech -> generous but bounded (far below the old fixed 192)
    assert _decode_max_len(2.0) == 46
    assert _decode_max_len(1.0) == 31


def test_max_len_capped_at_192():
    assert _decode_max_len(60.0) == 192
    assert _decode_max_len(19.0) == 192


def test_max_len_clears_worst_case_clean_rate():
    # worst measured clean speech was ~8.9 tok/s; the cap must exceed the tokens
    # any real utterance of that duration would produce, at every duration.
    for seconds in (0.2, 0.5, 0.6, 0.9, 1.2, 1.6, 2.0, 3.0, 5.0):
        assert _decode_max_len(seconds) >= seconds * 8.9 + 3
