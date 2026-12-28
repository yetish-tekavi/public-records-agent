"""Audio redaction: alignment validation, span-to-time mapping, WAV bleeping, and review-session integration."""

from __future__ import annotations

import asyncio
import io
import math
import shutil
import wave
from array import array
from pathlib import Path

import pytest

from app.audio.alignment import (
    UNSPOKEN, AlignedWord, AlignmentError, AudioAlignment, AudioInterval, load_alignment, sha256_bytes, span_to_interval,
    spans_to_intervals, validate_alignment,
)
from app.audio.redact_audio import apply_audio_redactions
from app.data_loader import PROJECT_ROOT, load_record, load_review_cases
from app.review.redact import RedactionSpan
from app.review.report import build_audit_report
from app.review.session import ReviewError, ReviewSession, attach_audio
from app.workflows.runner import start
from tests.m5_support import isolated_outputs, make_orchestrator  # noqa: F401  (fixture)

AUDIO_DATA = PROJECT_ROOT / "data" / "audio"
RECORDINGS = AUDIO_DATA / "recordings"
RECORD_701 = AUDIO_DATA / "synthetic_records" / "record_701.txt"
RECORD_702 = AUDIO_DATA / "synthetic_records" / "record_702.txt"


def samples_of(wav_bytes: bytes) -> tuple[array, int, int]:
    with wave.open(io.BytesIO(wav_bytes)) as w:
        a = array("h")
        a.frombytes(w.readframes(w.getnframes()))
        return a, w.getframerate(), w.getnchannels()


def make_wav(seconds: float = 2.0, rate: int = 8000, channels: int = 1, sampwidth: int = 2) -> bytes:
    """A deterministic 300 Hz test signal (no speech involved)."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(sampwidth)
        w.setframerate(rate)
        if sampwidth == 2:
            frames = array("h")
            for i in range(int(seconds * rate)):
                frames.extend([int(10000 * math.sin(2 * math.pi * 300 * i / rate))] * channels)
            w.writeframes(frames.tobytes())
        else:
            w.writeframes(bytes(int(seconds * rate) * channels * sampwidth))
    return buffer.getvalue()


# --- committed synthetic recordings -------------------------------------------------------


@pytest.mark.parametrize("record", [RECORD_701, RECORD_702])
def test_committed_alignments_match_their_transcripts_and_recordings(record):
    rec = load_record(record)
    audio_path = AUDIO_DATA / rec.audio_file
    alignment = load_alignment(audio_path.with_name(audio_path.stem + ".alignment.json"))
    assert alignment.record_id == rec.record_id
    assert validate_alignment(alignment, rec.text, audio_path.read_bytes()) == []
    # Every spoken character of the transcript is aligned (speaker labels are not spoken).
    spoken = {i for w in alignment.words for i in range(w.start, w.end)}
    for offset, line in zip((0, *[i + 1 for i, c in enumerate(rec.text) if c == "\n"]), rec.text.split("\n")):
        utterance_start = offset + line.index(": ") + 2
        unaligned = [rec.text[i] for i in range(utterance_start, offset + len(line)) if i not in spoken]
        assert set(unaligned) <= UNSPOKEN, unaligned


def test_phone_number_maps_to_the_time_it_is_spoken():
    rec = load_record(RECORD_701)
    alignment = load_alignment(RECORDINGS / "record_701.alignment.json")
    start = rec.text.index("609-555-0173")
    word = next(w for w in alignment.words if w.text == "609-555-0173")
    iv = span_to_interval(alignment, start, start + 12, rec.text, ["F1"])
    assert iv.start_s == pytest.approx(word.start_s - 0.05) and iv.end_s == pytest.approx(word.end_s + 0.05)
    assert iv.finding_ids == ["F1"]


def test_multi_word_span_covers_every_word_and_the_gap():
    rec = load_record(RECORD_702)
    alignment = load_alignment(RECORDINGS / "record_702.alignment.json")
    start = rec.text.index("Marisol Quintero,")  # trailing comma is not spoken, so it needs no alignment
    iv = span_to_interval(alignment, start, start + len("Marisol Quintero,"), rec.text, padding_s=0)
    first = next(w for w in alignment.words if w.text == "Marisol")
    last = next(w for w in alignment.words if w.text == "Quintero")
    assert (iv.start_s, iv.end_s) == (first.start_s, last.end_s)


def test_span_that_is_not_spoken_cannot_be_located():
    rec = load_record(RECORD_701)
    alignment = load_alignment(RECORDINGS / "record_701.alignment.json")
    start = rec.text.index("Caller")  # speaker label: in the transcript, never spoken
    with pytest.raises(AlignmentError, match="not fully covered"):
        span_to_interval(alignment, start, start + 6, rec.text)
    intervals, errors = spans_to_intervals(alignment, [RedactionSpan(start=start, end=start + 6, expected_text="Caller", replacement="[X]")], rec.text)
    assert intervals == [] and len(errors) == 1


def test_alignment_for_a_different_transcript_or_recording_is_rejected():
    rec = load_record(RECORD_701)
    alignment = load_alignment(RECORDINGS / "record_701.alignment.json")
    edited = rec.text.replace("609-555-0173", "609-555-0199")
    errors = validate_alignment(alignment, edited, b"not the recording")
    assert any("transcript hash mismatch" in e for e in errors)
    assert any("audio hash mismatch" in e for e in errors)
    assert any("'609-555-0173' does not match" in e for e in errors)


def test_padding_is_clipped_to_the_recording():
    alignment = AudioAlignment(record_id="TEST-999", audio_file="x.wav", audio_sha256="0", transcript_sha256=sha256_bytes(b"hi there"),
                               sample_rate=8000, duration_s=1.0, aligner="test",
                               words=[AlignedWord(text="hi", start=0, end=2, start_s=0.0, end_s=0.4),
                                      AlignedWord(text="there", start=3, end=8, start_s=0.4, end_s=1.0)])
    iv = span_to_interval(alignment, 0, 8, "hi there", padding_s=0.2)
    assert (iv.start_s, iv.end_s) == (0.0, 1.0)


# --- deterministic WAV redaction ------------------------------------------------------------


def iv(start_s, end_s, ids=("F",)):
    return AudioInterval(start_s=start_s, end_s=end_s, char_start=0, char_end=1, finding_ids=list(ids))


@pytest.mark.parametrize("mode", ["tone", "silence"])
def test_only_the_interval_changes(mode):
    wav = make_wav()
    out = apply_audio_redactions(wav, [iv(0.5, 1.0)], mode=mode)
    assert out.valid, out.errors
    before, rate, _ = samples_of(wav)
    after, _, _ = samples_of(out.data)
    assert len(after) == len(before)
    a, b = int(0.5 * rate), int(1.0 * rate)
    assert after[:a] == before[:a] and after[b:] == before[b:]
    assert after[a:b] != before[a:b]
    if mode == "silence":
        assert set(after[a:b]) == {0}
    else:
        assert max(map(abs, after[a:b])) == int(32767 * 0.25)
    assert out.output_sha256 == sha256_bytes(out.data) and out.original_sha256 == sha256_bytes(wav)
    assert [(x.start_frame, x.end_frame) for x in out.applied] == [(a, b)]


def test_overlapping_intervals_merge_and_output_is_deterministic():
    wav = make_wav()
    first = apply_audio_redactions(wav, [iv(0.2, 0.6, ["A"]), iv(0.5, 0.9, ["B"]), iv(1.5, 1.6, ["C"])])
    second = apply_audio_redactions(wav, [iv(1.5, 1.6, ["C"]), iv(0.5, 0.9, ["B"]), iv(0.2, 0.6, ["A"])])
    assert first.valid and first.data == second.data
    assert [(x.start_s, x.end_s, x.finding_ids) for x in first.applied] == [(0.2, 0.9, ["A", "B"]), (1.5, 1.6, ["C"])]


def test_stereo_recordings_bleep_every_channel():
    wav = make_wav(channels=2)
    out = apply_audio_redactions(wav, [iv(0.5, 1.0)], mode="silence")
    after, rate, channels = samples_of(out.data)
    assert out.valid and channels == 2
    assert set(after[int(0.5 * rate) * 2 : int(1.0 * rate) * 2]) == {0}


def test_unsupported_or_changed_recordings_are_refused():
    assert "16-bit PCM" in apply_audio_redactions(make_wav(sampwidth=1), [iv(0.1, 0.2)]).errors[0]
    assert "not a readable WAV" in apply_audio_redactions(b"RIFF....garbage", [iv(0.1, 0.2)]).errors[0]
    wav = make_wav()
    changed = apply_audio_redactions(wav, [iv(0.1, 0.2)], expected_sha256="0" * 64)
    assert not changed.valid and changed.data == b"" and "hash mismatch" in changed.errors[0]
    outside = apply_audio_redactions(wav, [iv(5.0, 6.0)])
    assert not outside.valid and "outside the recording" in outside.errors[0]


def test_no_intervals_returns_the_same_audio():
    wav = make_wav()
    out = apply_audio_redactions(wav, [])
    assert out.valid and samples_of(out.data)[0] == samples_of(wav)[0]


# --- review session integration ---------------------------------------------------------------


@pytest.fixture
def audio_session(policy_chunks):
    def build(request_id: str) -> ReviewSession:
        orchestrator, _ = make_orchestrator(policy_chunks, data_dir=AUDIO_DATA)
        case = {c.request.request_id: c for c in load_review_cases(AUDIO_DATA)}[request_id]
        state = asyncio.run(start(orchestrator, case.request, case.record, thread_id=f"audio-{request_id}")).state
        path = AUDIO_DATA / "synthetic_records" / f"record_{request_id[-3:]}.txt"
        return ReviewSession.from_workflow(state, path, actor="orchestrator")
    return build


def test_session_attaches_the_declared_recording(audio_session):
    session = audio_session("OPRA-TEST-701")
    assert session.audio and Path(session.audio.audio_path).name == "record_701.wav"
    assert session.events[0].payload["source_audio_sha256"] == session.audio.audio_sha256


def test_text_only_records_have_no_audio():
    record = PROJECT_ROOT / "data" / "milestone_4" / "synthetic_records" / "record_201.txt"
    assert attach_audio(record, load_record(record).text) is None


def test_existing_saved_sessions_still_load():
    saved = ReviewSession.load(PROJECT_ROOT / "docs" / "milestone_5" / "scenarios" / "OPRA-TEST-201-fa2f8610.json")
    assert saved.audio is None and saved.finalized


def test_finalization_writes_matching_text_and_audio_derivatives(audio_session, isolated_outputs):
    session = audio_session("OPRA-TEST-701")
    original = (RECORDINGS / "record_701.wav").read_bytes()
    phone = next(it.finding for it in session.items if it.finding.category.value == "PHONE_NUMBER")
    session.approve(phone.finding_id, "Audio Tester")
    for s in session.states():
        if s.finding_id != phone.finding_id:
            session.reject(s.finding_id, "Audio Tester", "not sensitive")

    result = session.finalize("Audio Tester", authorize=True)
    assert result.finalized, result.reasons
    assert "609-555-0173" not in result.redaction.text
    assert Path(result.audio_derivative_path).read_bytes() == result.audio_redaction.data
    assert (RECORDINGS / "record_701.wav").read_bytes() == original  # source recording untouched

    before, rate, _ = samples_of(original)
    after, _, _ = samples_of(result.audio_redaction.data)
    (applied,) = result.audio_redaction.applied
    word = next(w for w in session.audio.alignment.words if w.text == "609-555-0173")
    assert applied.start_frame <= word.start_s * rate and applied.end_frame >= word.end_s * rate
    assert after[: applied.start_frame] == before[: applied.start_frame]
    assert after[applied.end_frame :] == before[applied.end_frame :]
    assert set(after[applied.start_frame : applied.end_frame]) == {0}  # muted
    assert result.audio_redaction.mode == "silence" and applied.finding_ids == [phone.finding_id]

    finalized = session.events[-1]
    assert finalized.action == "FINALIZED" and finalized.payload["audio_derivative_sha256"] == result.audio_derivative_sha256
    assert session.verify_chain()
    report = build_audit_report(session)
    assert report["source"]["audio_sha256"] == session.audio.audio_sha256
    assert report["finalization"]["audio_derivative_sha256"] == result.audio_derivative_sha256
    audio_review = report["audio_review"]
    assert audio_review["alignment"]["exact"] is True and audio_review["current_plan"]["unresolved"] == []
    assert {f["finding_id"]: f["alignment_quality"] for f in audio_review["findings"]}[phone.finding_id] == "GOOD"


def test_reviewer_redaction_of_unspoken_text_blocks_finalization(audio_session, isolated_outputs):
    session = audio_session("OPRA-TEST-701")
    for s in session.states():
        session.reject(s.finding_id, "Audio Tester", "testing")
    start = session.record_text.index("Caller")
    session.add_manual_redaction("Audio Tester", start, start + 6, "OTHER", "label test")
    session.confirm_manual_redaction("MANUAL-01", "Audio Tester")
    result = session.finalize("Audio Tester", authorize=True)
    assert not result.finalized
    assert any(r.startswith("audio:") and "cannot be located in the recording" in r for r in result.reasons)
    assert not (isolated_outputs / "derivatives").exists()  # neither derivative is written


def test_recording_changed_after_analysis_blocks_finalization(audio_session, isolated_outputs):
    session = audio_session("OPRA-TEST-701")
    copy = isolated_outputs / "record_701.wav"
    shutil.copy(RECORDINGS / "record_701.wav", copy)
    session.audio = session.audio.model_copy(update={"audio_path": str(copy)})
    for s in session.states():
        session.reject(s.finding_id, "Audio Tester", "testing")
    copy.write_bytes(copy.read_bytes()[:-2] + b"\x01\x00")
    assert "audio: the recording changed after analysis" in session.finalization_blockers("Audio Tester", True)
    copy.unlink()
    assert any("is missing" in r for r in session.finalization_blockers("Audio Tester", True))


def test_reviewer_modification_on_escalated_finding_is_bleeped(audio_session, isolated_outputs):
    session = audio_session("OPRA-TEST-702")
    dob = next(it.finding for it in session.items if it.finding.category.value == "DATE_OF_BIRTH")
    for s in session.states():
        if s.finding_id == dob.finding_id:
            session.propose_modification(dob.finding_id, "Audio Tester", [RedactionSpan(
                start=dob.start, end=dob.end, expected_text=dob.text, replacement="[REDACTED: DATE_OF_BIRTH]")], "month and day of birth")
            session.confirm_modification(dob.finding_id, "Audio Tester")
        else:
            session.reject(s.finding_id, "Audio Tester", "testing")
    [interval] = session.audio_intervals()
    assert interval.finding_ids == [dob.finding_id]
    result = session.finalize("Audio Tester", authorize=True)
    assert result.finalized and len(result.audio_redaction.applied) == 1


def test_missing_declared_recording_is_an_error(tmp_path):
    folder = tmp_path / "synthetic_records"
    folder.mkdir()
    record = folder / "record_799.txt"
    record.write_text(RECORD_701.read_text(encoding="utf-8").replace("TEST-701", "TEST-799")
                      .replace("recordings/record_701.wav", "recordings/record_799.wav"), encoding="utf-8")
    with pytest.raises(ReviewError, match="missing"):
        attach_audio(record, load_record(record).text)


# --- reviewer interface -----------------------------------------------------------------------


def test_reviewer_app_plays_original_and_redacted_recordings(audio_session, isolated_outputs):
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    session = audio_session("OPRA-TEST-701")
    at = AppTest.from_file(str(PROJECT_ROOT / "app" / "review_app.py"), default_timeout=60)
    at.session_state["session"] = session
    at.session_state["reviewer"] = "UI Reviewer"
    at.run()
    assert not at.exception
    text = "\n".join(str(m.value) for m in [*at.markdown, *at.caption]) + "\n".join(str(d.value) for d in at.dataframe)
    phone = next(it.finding for it in session.items if it.finding.category.value == "PHONE_NUMBER")
    heard = span_to_interval(session.audio.alignment, phone.start, phone.end, session.record_text)
    assert "Original synthetic recording" in text and "record_701.wav" in text
    assert f"**Heard at:** {heard.start_s:.2f}–{heard.end_s:.2f} s" in text
    assert len(at.get("audio")) == 1

    at.button(key=f"approve-{phone.finding_id}").click().run()
    for s in at.session_state["session"].states():
        if s.finding_id != phone.finding_id:
            at.button(key=f"reject-{s.finding_id}").click().run()
    at.checkbox(key="authorize").check().run()
    at.button(key="finalize").click().run()
    assert not at.exception
    assert at.session_state["session"].finalized
    text = "\n".join(str(m.value) for m in at.markdown)
    assert "**Redacted recording**" in text and "1 interval(s) muted on every channel" in text
    assert len(at.get("audio")) == 2


def test_reviewer_app_audio_review_preview_and_interval_editor(audio_session, isolated_outputs):
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    from tests.test_audio_spoken import degrade

    session = audio_session("OPRA-TEST-701")
    phone = next(it.finding for it in session.items if it.finding.category.value == "PHONE_NUMBER")
    session.approve(phone.finding_id, "UI Reviewer")
    degrade(session, phone.finding_id, "missing")  # recognizer lost the number's timestamps
    at = AppTest.from_file(str(PROJECT_ROOT / "app" / "review_app.py"), default_timeout=60)
    at.session_state["session"] = session
    at.session_state["reviewer"] = "UI Reviewer"
    at.run()
    assert not at.exception
    text = "\n".join(str(m.value) for m in [*at.markdown, *at.caption, *at.header])
    assert "Audio review" in text and "Proposed mute intervals" in text
    assert "set the audio interval manually" in text  # explicit flag, no invented interval
    plan = next(d.value for d in at.dataframe if "will mute" in d.value.columns)
    row = plan[plan["finding"] == phone.finding_id].iloc[0]
    assert row["will mute"] == "—" and row["alignment"].endswith("missing") and row["source"] == "needs reviewer"

    # Preview renders in memory only: no file, no event.
    events = len(at.session_state["session"].events)
    at.button(key="preview-audio").click().run()
    assert "**Preview: not authorized and not saved.**" in "\n".join(str(m.value) for m in at.markdown)
    assert len(at.session_state["session"].events) == events and not list(isolated_outputs.glob("**/*.wav"))

    at.selectbox(key="iv-target").select(phone.finding_id).run()
    at.number_input(key=f"iv-start-{phone.finding_id}").set_value(20.8).run()
    at.number_input(key=f"iv-end-{phone.finding_id}").set_value(24.95).run()
    at.text_input(key=f"iv-reason-{phone.finding_id}").input("listened to the recording").run()
    at.button(key="iv-set").click().run()
    assert not at.exception
    updated = at.session_state["session"]
    assert updated.events[-1].action == "AUDIO_INTERVAL_SET" and updated.events[-1].actor == "UI Reviewer"
    assert [(i.start_s, i.end_s) for i in updated.audio_intervals()] == [(20.8, 24.95)]
    view = next(v for v in updated.audio_findings() if v.finding_id == phone.finding_id)
    assert view.interval == (20.8, 24.95) and view.interval_source == "reviewer"
    # Finalization still requires every finding to be decided and explicit authorization.
    at.button(key="finalize").click().run()
    assert not at.session_state["session"].finalized
