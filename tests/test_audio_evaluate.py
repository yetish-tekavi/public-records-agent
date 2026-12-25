"""Checkpoint A7: evaluation dataset integrity and metric definitions."""

from __future__ import annotations

import json

import pytest

from app.audio.alignment import AlignedWord, AudioInterval, sha256_bytes
from app.audio.evaluate import (
    EVAL_DIR, MANIFEST, _outcome, covered, norm_tokens, stats, union_length, verify_render, word_error_rate, word_timing_errors,
)
from app.audio.redact_audio import apply_audio_redactions
from tests.test_audio_redaction import make_wav

MANIFEST_DATA = json.loads(MANIFEST.read_text(encoding="utf-8"))
REQUIRED_CONDITIONS = {"clear_phone", "slow_digits", "multiple_pii", "background_noise", "long_pauses", "false_positive",
                       "poor_transcription", "missing_policy_evidence", "inaccurate_timestamps", "stereo"}


def test_manifest_covers_every_required_condition():
    assert {c["id"] for c in MANIFEST_DATA["cases"]} == REQUIRED_CONDITIONS
    assert {c["channels"] for c in MANIFEST_DATA["cases"]} == {1, 2}
    assert any(c["render"].get("noise_snr_db") for c in MANIFEST_DATA["cases"])
    assert any(not c["sensitive"] for c in MANIFEST_DATA["cases"])  # a case with nothing to redact


@pytest.mark.parametrize("case", MANIFEST_DATA["cases"], ids=lambda c: c["id"])
def test_manifest_matches_recordings_and_exact_word_timings(case):
    audio = (EVAL_DIR / case["audio"]).read_bytes()
    assert sha256_bytes(audio) == case["audio_sha256"]
    words = [AlignedWord.model_validate(w) for w in case["words"]]
    assert all(case["reference_body"][w.start:w.end] == w.text for w in words)
    assert all(a.end_s <= b.start_s for a, b in zip(words, words[1:]))  # words never overlap
    for item in case["sensitive"]:
        assert case["reference_body"][item["char_start"]:item["char_end"]] == item["text"]
        inside = [w for w in words if w.start < item["char_end"] and w.end > item["char_start"]]
        assert (item["start_s"], item["end_s"]) == (inside[0].start_s, inside[-1].end_s)
        assert item["expected_action"] in {"REDACT", "HUMAN_REVIEW_REQUIRED"}


def test_normalized_tokens_treat_digit_forms_alike():
    assert norm_tokens("Call 609-555-0173.") == norm_tokens("call six oh nine five five five zero one seven three")
    assert word_error_rate("My number is 609-555-0173", "my number is six oh nine five five five zero one seven three")["wer"] == 0.0


def test_word_error_rate_counts_substitutions_deletions_insertions():
    r = word_error_rate("the crew will check the light", "a crew will check light today")
    assert r["edits"] == 3 and r["reference_tokens"] == 6 and r["wer"] == 0.5
    assert word_error_rate("one two", "")["wer"] == 1.0


def test_word_timing_errors_only_for_correctly_recognized_words():
    def aligned(items):
        out, pos = [], 0
        for t, s, e in items:
            out.append(AlignedWord(text=t, start=pos, end=pos + len(t), start_s=s, end_s=e))
            pos += len(t) + 1
        return out

    ref = aligned([("call", 0.0, 0.5), ("me", 0.6, 0.8), ("today", 1.0, 1.6)])
    hyp = aligned([("Call", 0.1, 0.45), ("we", 0.6, 0.8), ("today.", 0.9, 1.5)])
    errs = word_timing_errors(ref, hyp)
    assert [(e["word"], e["start_err"], e["end_err"]) for e in errs] == [("call", 0.1, -0.05), ("today", -0.1, -0.1)]


def test_interval_arithmetic():
    assert union_length([(0, 1), (0.5, 2), (3, 4)]) == pytest.approx(3.0)
    assert covered([(0, 1), (0.5, 2)], (1.5, 3)) == pytest.approx(0.5)
    assert stats([]) is None and stats([1.0, 3.0])["median"] == 2.0


def test_render_verification_detects_unmuted_and_altered_samples():
    wav = make_wav(1.0, channels=2)
    out = apply_audio_redactions(wav, [AudioInterval(start_s=0.2, end_s=0.4, char_start=0, char_end=1, finding_ids=["A"])], mode="silence")
    good = verify_render(wav, out.data, out.applied)
    assert good == {"channels": 2, "all_channels_muted": True, "outside_unchanged": True, "same_length": True}
    tone = apply_audio_redactions(wav, [AudioInterval(start_s=0.2, end_s=0.4, char_start=0, char_end=1, finding_ids=["A"])], mode="tone")
    assert verify_render(wav, tone.data, tone.applied)["all_channels_muted"] is False
    shifted = apply_audio_redactions(wav, [AudioInterval(start_s=0.5, end_s=0.7, char_start=0, char_end=1, finding_ids=["A"])], mode="silence")
    assert verify_render(wav, shifted.data, out.applied)["outside_unchanged"] is False


@pytest.mark.parametrize("item, blockers, expected", [
    ({"expected_action": "REDACT", "coverage": 1.0, "matched": "F1"}, [], "muted"),
    ({"expected_action": "REDACT", "coverage": 0.0, "matched": "F1", "actual_action": "REDACT"}, ["audio: F1: timestamps are uncertain"],
     "finalization blocked for reviewer"),
    ({"expected_action": "REDACT", "coverage": 0.0, "matched": None}, ["audio: the recognizer was unsure ...; listen to the whole recording, ..."],
     "finalization blocked for reviewer"),
    ({"expected_action": "REDACT", "coverage": 0.0, "matched": "F1", "actual_action": "HUMAN_REVIEW_REQUIRED"}, [], "escalated to reviewer"),
    ({"expected_action": "REDACT", "coverage": 0.0, "matched": None}, [], "SILENT MISS"),
    ({"expected_action": "REDACT", "coverage": 0.6, "matched": "F1"}, [], "partially muted"),
    ({"expected_action": "HUMAN_REVIEW_REQUIRED", "coverage": 0.0, "matched": "F2", "actual_action": "HUMAN_REVIEW_REQUIRED"}, [],
     "escalated to reviewer"),
])
def test_item_outcomes(item, blockers, expected):
    assert _outcome(item, blockers) == expected
