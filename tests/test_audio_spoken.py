"""Checkpoint A4: spoken PII, alignment quality, reviewer-set intervals, and finalization safety."""

from __future__ import annotations

import io
import wave
from array import array
from pathlib import Path

import pytest

from app.audio.alignment import AlignedWord, AudioInterval, UnalignedWord, assess_span, load_alignment
from app.audio.pipeline import alignment_from_transcription
from app.audio.redact_audio import apply_audio_redactions
from app.audio.spoken import detect_spoken_numbers, digit_runs, span_digits, unplanned_repeats
from app.audio.transcription import FasterWhisperTranscriber, TranscriberConfig
from app.data_loader import load_record
from app.review.session import ReviewError, ReviewSession
from tests.audio_support import FakeSegment, FakeWhisperModel, FakeWord
from tests.m5_support import isolated_outputs  # noqa: F401  (fixture)
from tests.test_audio_redaction import RECORD_701, RECORDINGS, audio_session, make_wav, samples_of  # noqa: F401


# --- spoken numbers ---------------------------------------------------------------------------


@pytest.mark.parametrize("spoken, digits", [
    ("609-555-0173", "6095550173"),
    ("609-5550173", "6095550173"),
    ("6, 0, 9, 5, 5, 5, 0, 1, 7, 3", "6095550173"),
    ("six oh nine, five five five, zero one seven three", "6095550173"),
    ("Six. Oh. Nine. 555-0173", "6095550173"),
])
def test_spoken_numbers_normalize_to_the_same_digits(spoken, digits):
    runs = digit_runs(f"Call me at {spoken} please.")
    assert len(runs) == 1 and runs[0][2] == digits
    assert span_digits(spoken) == digits


def test_isolated_number_words_are_not_digit_runs():
    assert digit_runs("Room one, please.") == []
    # Short runs are tracked (for repeat checks) but are never reported as phone numbers.
    text = "I need one form and oh, two copies."
    assert digit_runs(text) == [(20, 27, "02")]
    assert detect_spoken_numbers(text, "TEST-900", []) == []


def test_spoken_phone_numbers_become_findings_with_rule_scores():
    text = "Callback is six oh nine five five five zero one seven three. Extension line 555 0199."
    findings = detect_spoken_numbers(text, "TEST-900", [])
    phone, local = findings
    assert text[phone.start:phone.end] == "six oh nine five five five zero one seven three"
    assert phone.category.value == "PHONE_NUMBER" and phone.confidence == 0.6 and phone.finding_id == "TEST-900-S01"
    assert "10-digits" in phone.detector
    assert text[local.start:local.end] == "555 0199" and local.confidence == 0.45  # below the policy minimum: a human decides


@pytest.mark.parametrize("spoken", [
    "two zero three point zero point\none one three point four five",  # Colab GPU transcript of missing_policy_evidence
    "two oh three dot zero dot one thirteen dot forty-five",
    "203 point 0 point 113 point 45",
])
def test_spoken_ip_address_becomes_one_finding(spoken):
    text = f"kiosk shows IP address {spoken} on the error screen"
    [f] = detect_spoken_numbers(text, "TEST-900", [])
    assert f.category.value == "IP_ADDRESS" and f.text == spoken and f.detector.endswith("ip-address")


@pytest.mark.parametrize("text", [
    "It is two point five miles, then one point three more.",
    "Section 4.1.2.3 applies.",
    "One. Two. Three. Four. Ready.",
    "The point is one of the four forms.",
])
def test_ordinary_decimals_and_counts_are_not_ip_addresses(text):
    assert detect_spoken_numbers(text, "TEST-900", []) == []


def test_repeated_ip_address_in_another_form_blocks_until_planned():
    text = "It is 203.0.113.45. Again, two zero three point zero point one one three point four five."
    start = text.index("203")
    problems = unplanned_repeats(text, [(start, start + 12)])
    assert len(problems) == 1 and "two zero three" in problems[0]


def test_spoken_numbers_defer_to_existing_findings():
    text = "Call 609-555-0173 now."
    existing = detect_spoken_numbers(text, "TEST-900", [])
    assert detect_spoken_numbers(text, "TEST-900", existing) == []


def test_repeated_pii_in_another_written_form_blocks_until_planned():
    text = "My number is 609-555-0173. Again, that's six oh nine five five five zero one seven three."
    first = (text.index("609"), text.index("609") + 12)
    problems = unplanned_repeats(text, [first])
    assert len(problems) == 1 and "six oh nine" in problems[0]
    second = digit_runs(text)[1][:2]
    assert unplanned_repeats(text, [first, second]) == []


# --- alignment quality ------------------------------------------------------------------------


def asr_alignment(probability: float = 0.9, number_end: float = 2.2):
    """A recognizer-style (non-exact) alignment over a short transcript, built through the real pipeline code."""
    segments = [FakeSegment(0.0, 3.0, " Call 609-555-0173 now.", [
        FakeWord(" Call", 0.2, 0.5), FakeWord(" 609-555-0173", 0.6, number_end, probability), FakeWord(" now.", 2.3, 2.6)])]
    path = Path(__file__).parent / "_a4_tmp.wav"
    path.write_bytes(make_wav(3.0, rate=16000))
    try:
        result = FasterWhisperTranscriber(TranscriberConfig(model="small.en", device="cpu", compute_type="int8"),
                                          model=FakeWhisperModel(segments)).transcribe(path)
    finally:
        path.unlink()
    alignment = alignment_from_transcription(result, "TEST-900", "x.wav")
    text = result.text
    return alignment, text, text.index("609"), text.index("609") + 12


def test_confident_recognizer_timestamps_are_good_and_padded():
    alignment, text, s, e = asr_alignment()
    a = assess_span(alignment, s, e, text, ["F"])
    assert a.quality == "GOOD" and a.reasons == []
    assert (a.interval.start_s, a.interval.end_s) == (pytest.approx(0.1), pytest.approx(2.7))  # 0.5 s ASR padding


def test_low_recognizer_probability_is_uncertain():
    alignment, text, s, e = asr_alignment(probability=0.2)
    a = assess_span(alignment, s, e, text)
    assert a.quality == "UNCERTAIN" and "probability 0.20" in a.reasons[0]


def test_implausible_word_duration_is_uncertain():
    alignment, text, s, e = asr_alignment(number_end=2.9)  # fine
    assert assess_span(alignment, s, e, text).quality == "GOOD"
    long_word = alignment.model_copy(update={"words": [w if "609" not in w.text else w.model_copy(update={"end_s": 9.5})
                                                        for w in alignment.words], "duration_s": 10.0})
    a = assess_span(long_word, s, e, text)
    assert a.quality == "UNCERTAIN" and "implausibly long" in a.reasons[0]


def test_missing_timestamps_never_produce_an_interval():
    alignment, text, s, e = asr_alignment()
    word = next(w for w in alignment.words if "609" in w.text)
    missing = alignment.model_copy(update={
        "words": [w for w in alignment.words if w is not word],
        "unaligned": [UnalignedWord(text=word.text, start=word.start, end=word.end, reason="no timestamp from the recognizer")]})
    a = assess_span(missing, s, e, text)
    assert a.quality == "MISSING" and a.interval is None and "no timestamp" in a.reasons[0]
    uncovered = alignment.model_copy(update={"words": [w for w in alignment.words if w is not word]})
    b = assess_span(uncovered, s, e, text)
    assert b.quality == "MISSING" and b.interval is None


def test_recognizer_words_without_timestamps_are_listed_not_guessed():
    segments = [FakeSegment(0.0, 3.0, " Call 609-555-0173 now.", [
        FakeWord(" Call", 0.2, 0.5), FakeWord(" 609-555-0173", None, None), FakeWord(" now.", 2.3, 2.3)])]
    path = Path(__file__).parent / "_a4_tmp2.wav"
    path.write_bytes(make_wav(3.0, rate=16000))
    try:
        result = FasterWhisperTranscriber(TranscriberConfig(device="cpu", compute_type="int8"),
                                          model=FakeWhisperModel(segments)).transcribe(path)
    finally:
        path.unlink()
    alignment = alignment_from_transcription(result, "TEST-900", "x.wav")
    assert [w.text for w in alignment.words] == ["Call"]
    assert [(u.text, u.reason.split(" (")[0]) for u in alignment.unaligned] == [
        ("609-555-0173", "no timestamp from the recognizer"), ("now.", "zero or negative duration")]


# --- review session -----------------------------------------------------------------------------


def degrade(session: ReviewSession, finding_id: str, how: str) -> None:
    """Replace the session's exact alignment with a recognizer-style one whose words under a finding are degraded."""
    f = session.item(finding_id).finding
    words = []
    unaligned = []
    for w in session.audio.alignment.words:
        inside = w.start < f.end and w.end > f.start
        if inside and how == "uncertain":
            words.append(w.model_copy(update={"probability": 0.2}))
        elif inside and how == "missing":
            unaligned.append(UnalignedWord(text=w.text, start=w.start, end=w.end, reason="no timestamp from the recognizer"))
        else:
            words.append(w.model_copy(update={"probability": 0.95}))
    alignment = session.audio.alignment.model_copy(update={"words": words, "unaligned": unaligned, "exact": False,
                                                           "padding_s": 0.25})
    session.audio = session.audio.model_copy(update={"alignment": alignment})


def approve_phone_reject_rest(session: ReviewSession) -> str:
    phone = next(it.finding for it in session.items if it.finding.category.value == "PHONE_NUMBER")
    session.approve(phone.finding_id, "A4 Tester")
    for s in session.states():
        if s.finding_id != phone.finding_id:
            session.reject(s.finding_id, "A4 Tester", "not sensitive in this test")
    return phone.finding_id


@pytest.mark.parametrize("how, phrase", [("uncertain", "timestamps are uncertain"), ("missing", "set the audio interval manually")])
def test_unreliable_timestamps_block_finalization(audio_session, isolated_outputs, how, phrase):
    session = audio_session("OPRA-TEST-701")
    phone = approve_phone_reject_rest(session)
    degrade(session, phone, how)
    assert session.audio_intervals() == []  # nothing precise-looking is generated for the phone number
    blockers = session.finalization_blockers("A4 Tester", True)
    assert any(phrase in b and phone in b for b in blockers), blockers
    result = session.finalize("A4 Tester", authorize=True)
    assert not result.finalized and not list(isolated_outputs.glob("**/*.wav"))
    view = next(v for v in session.audio_findings() if v.finding_id == phone)
    assert view.alignment_quality == how.upper() and view.interval is None and view.interval_source is None


def test_reviewer_interval_resolves_uncertainty_and_is_used_exactly(audio_session, isolated_outputs):
    session = audio_session("OPRA-TEST-701")
    phone = approve_phone_reject_rest(session)
    degrade(session, phone, "missing")
    event = session.set_audio_interval(phone, "A4 Tester", 20.8, 24.95, "listened; number spoken 20.8-24.95 s")
    assert event.action == "AUDIO_INTERVAL_SET" and event.payload["proposed"]["quality"] == "MISSING"
    [interval] = session.audio_intervals()
    assert (interval.start_s, interval.end_s) == (20.8, 24.95)  # no padding added to a reviewer's interval
    view = next(v for v in session.audio_findings() if v.finding_id == phone)
    assert view.interval == (20.8, 24.95) and view.interval_source == "reviewer"
    events_before = len(session.events)
    preview = session.preview_audio()
    assert preview.valid and preview.applied[0].start_s == 20.8
    assert not list(isolated_outputs.glob("**/*.wav")) and len(session.events) == events_before  # preview writes and logs nothing
    result = session.finalize("A4 Tester", authorize=True)
    assert result.finalized, result.reasons
    out, rate, channels = samples_of(Path(result.audio_derivative_path).read_bytes())
    original, _, _ = samples_of((RECORDINGS / "record_701.wav").read_bytes())
    lo, hi = int(20.8 * rate) * channels, int(24.95 * rate) * channels
    assert out[:lo - channels] == original[:lo - channels] and out[hi + channels:] == original[hi + channels:]
    assert out[lo + channels:hi - channels] != original[lo + channels:hi - channels]


@pytest.mark.parametrize("start, end, message", [
    (-1.0, 2.0, "must satisfy"), (5.0, 5.0, "must satisfy"), (6.0, 5.0, "must satisfy"), (0.0, 9999.0, "must satisfy")])
def test_reviewer_interval_bounds_are_validated(audio_session, start, end, message):
    session = audio_session("OPRA-TEST-701")
    phone = session.items[0].finding.finding_id
    with pytest.raises(ReviewError, match=message):
        session.set_audio_interval(phone, "A4 Tester", start, end, "test")


def test_reviewer_interval_requires_reason_reviewer_and_known_target(audio_session):
    session = audio_session("OPRA-TEST-701")
    phone = session.items[0].finding.finding_id
    with pytest.raises(ReviewError, match="reason"):
        session.set_audio_interval(phone, "A4 Tester", 1.0, 2.0, " ")
    with pytest.raises(ReviewError, match="reviewer"):
        session.set_audio_interval(phone, "", 1.0, 2.0, "x")
    with pytest.raises(ReviewError, match="unknown"):
        session.set_audio_interval("NOPE", "A4 Tester", 1.0, 2.0, "x")


def test_every_planned_finding_is_bounded_or_flagged(audio_session):
    """A4 acceptance: approved findings map to bounded intervals, or are flagged and block finalization."""
    for request_id in ("OPRA-TEST-701", "OPRA-TEST-702"):
        session = audio_session(request_id)
        for it in session.items:
            if session.item_state(it.finding.finding_id).recommendation.action.value == "REDACT":
                session.approve(it.finding.finding_id, "A4 Tester")
        planned = {f for s in session.redaction_plan() for f in s.finding_ids}
        blockers = session.audio_plan()[1]
        duration = session.audio.alignment.duration_s
        for view in session.audio_findings():
            if view.finding_id not in planned:
                continue
            assert view.transcription_source and view.review_status
            if view.interval:
                assert 0 <= view.interval[0] < view.interval[1] <= duration
            else:
                assert any(view.finding_id in b for b in blockers)


def test_overlapping_intervals_merge_and_mute_every_channel():
    wav = make_wav(2.0, rate=8000, channels=2)
    out = apply_audio_redactions(wav, [AudioInterval(start_s=0.2, end_s=0.8, char_start=0, char_end=1, finding_ids=["A"]),
                                       AudioInterval(start_s=0.6, end_s=1.1, char_start=2, char_end=3, finding_ids=["B"])],
                                 mode="silence")
    assert out.valid and len(out.applied) == 1
    samples, rate, channels = samples_of(out.data)
    original, _, _ = samples_of(wav)
    applied = out.applied[0]
    lo, hi = round(applied.start_s * rate) * channels, round(applied.end_s * rate) * channels
    assert applied.start_s <= 0.2 and applied.end_s >= 1.1
    assert set(samples[lo:hi]) == {0}
    assert samples[:lo] == original[:lo] and samples[hi:] == original[hi:]


# --- whole-transcript reliability ------------------------------------------------------------------


def test_unreliable_transcript_blocks_until_a_reviewer_listens(audio_session, isolated_outputs):
    from app.audio.alignment import transcript_reliability

    session = audio_session("OPRA-TEST-701")
    phone = approve_phone_reject_rest(session)
    words = session.audio.alignment.words
    # Recognizer-style alignment where 40% of words are low-probability, but not the phone number itself.
    shaky = [w.model_copy(update={"probability": 0.3 if i % 5 in (1, 3) and w.text != "609-555-0173" else 0.9})
             for i, w in enumerate(words)]
    session.audio = session.audio.model_copy(update={"alignment": session.audio.alignment.model_copy(
        update={"words": shaky, "exact": False, "padding_s": 0.5})})
    [reason] = transcript_reliability(session.audio.alignment)
    assert "unsure of 40% of the words" in reason
    blockers = session.finalization_blockers("A4 Tester", True)
    assert any("listen to the whole recording" in b for b in blockers)
    assert session.audio_intervals()  # the phone number itself is still planned
    with pytest.raises(ReviewError, match="note"):
        session.confirm_transcript_review("A4 Tester", "")
    event = session.confirm_transcript_review("A4 Tester", "listened to all 60 s; nothing else sensitive")
    assert event.action == "AUDIO_TRANSCRIPT_CONFIRMED" and event.payload["flagged"] == [reason]
    assert not any("listen to the whole recording" in b for b in session.finalization_blockers("A4 Tester", True))
    assert session.finalize("A4 Tester", authorize=True).finalized


def test_confident_and_exact_transcripts_are_not_flagged(audio_session):
    from app.audio.alignment import transcript_reliability

    session = audio_session("OPRA-TEST-701")
    assert transcript_reliability(session.audio.alignment) == []  # exact synthetic timings
    with pytest.raises(ReviewError, match="not flagged"):
        session.confirm_transcript_review("A4 Tester", "nothing to confirm")
    alignment, _, _, _ = asr_alignment()
    assert transcript_reliability(alignment) == []
