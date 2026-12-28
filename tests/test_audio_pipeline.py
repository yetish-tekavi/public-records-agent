"""Pipeline: transcription -> alignment -> record artifacts, resume after interruption, verified import."""

from __future__ import annotations

import json
import os
import shutil
import wave
from array import array
from datetime import date

import pytest

from app.audio.alignment import load_alignment, validate_alignment
from app.audio.pipeline import PipelineError, alignment_from_transcription, import_artifacts, process_recording
from app.audio.transcription import FasterWhisperTranscriber, TranscriberConfig
from app.data_loader import PROJECT_ROOT, load_record, load_request_record_pairs
from tests.audio_support import ASR_MODEL, FakeSegment, FakeWhisperModel, asr_available, words

SEGMENTS = [FakeSegment(0.2, 2.8, " My number is 609-555-0173.", words(
    (" My", 0.2, 0.4), (" number", 0.4, 0.8), (" is", 0.8, 1.0), (" 609", 1.1, 1.6), ("-555", 1.6, 2.1), ("-0173.", 2.1, 2.8)))]


def make_wav(path, seconds=3.0, rate=8000, value=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array("h", [value] * int(seconds * rate)).tobytes())
    return path


def fake(segments=SEGMENTS):
    return FasterWhisperTranscriber(TranscriberConfig(model="fake"), model=FakeWhisperModel(segments))


def test_only_synthetic_recordings_are_processed(tmp_path):
    with pytest.raises(PipelineError, match="synthetic"):
        process_recording(make_wav(tmp_path / "a.wav"), tmp_path / "out", "TEST-750", synthetic=False, transcriber=fake())


def test_artifacts_are_consistent_and_hashed(tmp_path):
    folder, manifest = process_recording(make_wav(tmp_path / "a.wav"), tmp_path / "out", "TEST-750", synthetic=True,
                                         transcriber=fake(), record_date=date(2026, 12, 24))
    assert set(manifest.files) == {"transcription.json", "alignment.json", "record.txt"}
    record = (folder / "record.txt").read_text(encoding="utf-8")
    assert "Record Type: audio_transcript" in record and "Synthetic: yes" in record and record.endswith("My number is 609-555-0173.\n")
    alignment = load_alignment(folder / "alignment.json")
    transcript = "My number is 609-555-0173."
    assert validate_alignment(alignment, transcript) == []
    assert not alignment.exact and alignment.padding_s == 0.5
    assert [w.text for w in alignment.words][-3:] == ["609", "-555", "-0173."]


def test_words_without_usable_timestamps_are_listed_not_guessed(tmp_path):
    segs = [FakeSegment(0, 2, " Call 609 now", words((" Call", 0.0, 0.3), (" 609", None, None), (" now", 0.9, 0.9)))]
    folder, _ = process_recording(make_wav(tmp_path / "a.wav"), tmp_path / "out", "TEST-751", synthetic=True, transcriber=fake(segs))
    alignment = load_alignment(folder / "alignment.json")
    assert [w.text for w in alignment.words] == ["Call"]
    assert [(u.text, u.reason.split(" (")[0]) for u in alignment.unaligned] == [("609", "no timestamp from the recognizer"),
                                                                              ("now", "zero or negative duration")]


def test_empty_transcript_produces_no_record(tmp_path):
    with pytest.raises(PipelineError, match="empty"):
        process_recording(make_wav(tmp_path / "a.wav"), tmp_path / "out", "TEST-752", synthetic=True, transcriber=fake([]))


def test_resume_reuses_a_finished_transcription_for_the_same_audio(tmp_path):
    audio = make_wav(tmp_path / "a.wav")
    process_recording(audio, tmp_path / "out", "TEST-753", synthetic=True, transcriber=fake())
    model = FakeWhisperModel(SEGMENTS)
    _, manifest = process_recording(audio, tmp_path / "out", "TEST-753", synthetic=True,
                                    transcriber=FasterWhisperTranscriber(model=model))
    assert manifest.resumed and model.calls == []
    # Different audio under the same id is transcribed again, never mixed up.
    _, manifest = process_recording(make_wav(tmp_path / "b.wav", value=5), tmp_path / "out", "TEST-753", synthetic=True,
                                    transcriber=FasterWhisperTranscriber(model=model))
    assert not manifest.resumed and len(model.calls) == 1


def test_import_verifies_hashes_and_creates_a_reviewable_dataset(tmp_path):
    audio = make_wav(tmp_path / "src" / "call.wav")
    folder, _ = process_recording(audio, tmp_path / "out", "TEST-754", synthetic=True, transcriber=fake())
    record_path = import_artifacts(folder, audio, tmp_path / "dataset", synthetic=True)
    record = load_record(record_path)
    assert record.record_type.value == "audio_transcript" and record.audio_file == "recordings/call.wav"
    stored = tmp_path / "dataset" / "recordings" / "call.wav"
    assert stored.read_bytes() == audio.read_bytes() and not os.access(stored, os.W_OK)
    [(request, paired)] = load_request_record_pairs(tmp_path / "dataset")
    assert request.request_id == "OPRA-TEST-754" and paired.record_id == "TEST-754"
    assert import_artifacts(folder, audio, tmp_path / "dataset", synthetic=True) == record_path  # idempotent


def test_import_rejects_tampered_or_mismatched_artifacts(tmp_path):
    audio = make_wav(tmp_path / "src" / "call.wav")
    folder, _ = process_recording(audio, tmp_path / "out", "TEST-755", synthetic=True, transcriber=fake())
    other = make_wav(tmp_path / "src" / "other.wav", value=7)
    with pytest.raises(PipelineError, match="different recording"):
        import_artifacts(folder, other, tmp_path / "ds1", synthetic=True)
    tampered = tmp_path / "tampered"
    shutil.copytree(folder, tampered)
    data = json.loads((tampered / "transcription.json").read_text())
    data["segments"][0]["words"][3]["start_s"] = 0.0
    (tampered / "transcription.json").write_text(json.dumps(data))
    with pytest.raises(PipelineError, match="does not match the manifest"):
        import_artifacts(tampered, audio, tmp_path / "ds2", synthetic=True)


@pytest.mark.asr_model
@pytest.mark.skipif(not asr_available(), reason=f"faster-whisper or the cached {ASR_MODEL} model is not available")
def test_real_pipeline_on_the_synthetic_phone_call(tmp_path):
    audio = PROJECT_ROOT / "data" / "audio" / "recordings" / "record_701.wav"
    folder, manifest = process_recording(audio, tmp_path / "out", "TEST-760", synthetic=True,
                                         transcriber=FasterWhisperTranscriber(TranscriberConfig(model=ASR_MODEL, device="cpu")))
    alignment = load_alignment(folder / "alignment.json")
    assert alignment.unaligned == [] and manifest.model.model == ASR_MODEL
    assert any("0173" in w.text for w in alignment.words)
    result_text = (folder / "record.txt").read_text(encoding="utf-8")
    assert alignment_from_transcription is not None and "Record Type: audio_transcript" in result_text
