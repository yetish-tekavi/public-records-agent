"""Checkpoint A2: transcription service (mocked backend) and a real synthetic-audio integration test."""

from __future__ import annotations

import io
import json
import wave
from array import array

import pytest

from app.audio.alignment import load_alignment
from app.audio.ingest import AudioValidationError
from app.audio.transcription import (
    SCHEMA_VERSION, FasterWhisperTranscriber, TranscriberConfig, TranscriptionError, load_result, save_result,
)
from app.data_loader import PROJECT_ROOT
from tests.audio_support import ASR_MODEL, FakeSegment, FakeWhisperModel, asr_available, words

RECORDING_701 = PROJECT_ROOT / "data" / "audio" / "recordings" / "record_701.wav"


def silent_wav(path, seconds=1.0, rate=16000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array("h", [0] * int(seconds * rate)).tobytes())
    return path


SEGMENTS = [
    FakeSegment(0.0, 2.0, " Can I get a callback number?", words((" Can", 0.0, 0.3), (" I", 0.3, 0.4), (" get", 0.4, 0.6),
                                                                  (" a", 0.6, 0.7), (" callback", 0.7, 1.2), (" number?", 1.2, 2.0))),
    FakeSegment(2.5, 6.0, " My number is 609-555-0173.", words((" My", 2.5, 2.7), (" number", 2.7, 3.1), (" is", 3.1, 3.3),
                                                                (" 609", 3.4, 4.0), ("-555", 4.0, 4.8), ("-0173.", 4.8, 6.0))),
]


def test_result_schema_and_transcript_spans(tmp_path):
    fake = FakeWhisperModel(SEGMENTS)
    result = FasterWhisperTranscriber(TranscriberConfig(model="fake"), model=fake).transcribe(silent_wav(tmp_path / "a.wav"))
    assert result.schema_version == SCHEMA_VERSION and result.model.backend == "faster-whisper"
    assert result.source_sha256 == result.audio.sha256 and result.audio.duration_s == 1.0
    text, spans = result.transcript_with_spans()
    assert text == "Can I get a callback number?\nMy number is 609-555-0173."
    for start, end, w in spans:
        assert text[start:end] == w.text.strip()
    phone = [text[s:e] for s, e, _ in spans if any(c.isdigit() for c in text[s:e])]
    assert phone == ["609", "-555", "-0173."]
    assert fake.calls[0]["word_timestamps"] is True and fake.calls[0]["language"] == "en" and fake.calls[0]["samples"] == 16000


def test_reported_values_are_stored_and_missing_values_stay_missing(tmp_path):
    seg = FakeSegment(0.0, 1.0, " Hello there", words((" Hello", 0.0, 0.4), (" there", None, None)))
    seg.words[1].probability = None
    result = FasterWhisperTranscriber(model=FakeWhisperModel([seg])).transcribe(silent_wav(tmp_path / "a.wav"))
    w = result.segments[0].words
    assert (w[0].probability, w[1].start_s, w[1].probability) == (0.9, None, None)
    assert result.segments[0].avg_logprob == -0.2


def test_empty_audio_gives_an_empty_transcript_with_a_warning(tmp_path):
    result = FasterWhisperTranscriber(model=FakeWhisperModel([])).transcribe(silent_wav(tmp_path / "a.wav"))
    assert result.text == "" and "no speech" in result.warnings[0]


def test_segment_without_word_timestamps_is_flagged(tmp_path):
    result = FasterWhisperTranscriber(model=FakeWhisperModel([FakeSegment(0, 1, " Hello", [])])).transcribe(silent_wav(tmp_path / "a.wav"))
    text, spans = result.transcript_with_spans()
    assert text == "Hello" and spans == [] and any("no word timestamps" in w for w in result.warnings)


def test_backend_errors_are_reported_not_hidden(tmp_path):
    t = FasterWhisperTranscriber(model=FakeWhisperModel(error=RuntimeError("CUDA out of memory")))
    with pytest.raises(TranscriptionError, match="CUDA out of memory"):
        t.transcribe(silent_wav(tmp_path / "a.wav"))


def test_invalid_audio_is_rejected_before_transcription(tmp_path):
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"RIFF\x00\x00\x00\x00WAVEjunk" * 4)
    fake = FakeWhisperModel(SEGMENTS)
    with pytest.raises(AudioValidationError):
        FasterWhisperTranscriber(model=fake).transcribe(bad)
    assert fake.calls == []


def test_result_round_trips_and_rejects_unknown_schema(tmp_path):
    result = FasterWhisperTranscriber(model=FakeWhisperModel(SEGMENTS)).transcribe(silent_wav(tmp_path / "a.wav"))
    path = save_result(result, tmp_path / "out" / "t.json")
    assert load_result(path) == result
    data = json.loads(path.read_text())
    data["schema_version"] = "other/9"
    path.write_text(json.dumps(data))
    with pytest.raises(TranscriptionError, match="unsupported schema"):
        load_result(path)


@pytest.mark.asr_model
@pytest.mark.skipif(not asr_available(), reason=f"faster-whisper or the cached {ASR_MODEL} model is not available")
def test_real_model_transcribes_the_synthetic_phone_number_with_usable_timestamps():
    result = FasterWhisperTranscriber(TranscriberConfig(model=ASR_MODEL, device="cpu")).transcribe(RECORDING_701)
    text, spans = result.transcript_with_spans()
    assert "609-555-0173" in text.replace(" ", "")
    truth = next(w for w in load_alignment(RECORDING_701.with_name("record_701.alignment.json")).words if w.text == "609-555-0173")
    digit_words = [w for s, e, w in spans if any(c.isdigit() for c in text[s:e])]
    assert digit_words and all(w.start_s is not None and w.end_s is not None for w in digit_words)
    start, end = min(w.start_s for w in digit_words), max(w.end_s for w in digit_words)
    # Usable: the recognised number overlaps the true interval and its edges are within 1.5 s of the truth.
    assert start < truth.end_s and end > truth.start_s
    assert abs(start - truth.start_s) < 1.5 and abs(end - truth.end_s) < 1.5
    assert result.model.device == "cpu" and result.timings_s["transcribe"] > 0
