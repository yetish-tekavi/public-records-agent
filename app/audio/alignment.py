"""Word-level alignment between a recording and its transcript, and span-to-time mapping.

An audio record is a transcript (the record text every agent already works on) plus a recording and
an alignment file that gives, for each spoken word, its character span in the transcript and its time
range in the recording. Approved redactions are character spans of the transcript; this module turns
them into time intervals of the recording.

The mapping fails closed: if any character of a redaction span that could be spoken (anything but
whitespace and pause punctuation) is not covered by an aligned word, the span cannot be located in the audio and finalization is blocked rather than guessed.

Alignment files are JSON (``<recording stem>.alignment.json``, next to the recording). Any source that
produces word timings can write one: the synthetic recordings here come from Windows speech synthesis
(``app.audio.synth``), and a speech recognizer with word timestamps could produce the same format.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_PADDING_S = 0.05
# Characters that are never spoken on their own, so they need no alignment. Symbols such as @ $ % # are
# spoken ("at", "dollars") and are deliberately not listed: an unaligned symbol blocks finalization.
UNSPOKEN = frozenset(" \t\r\n.,;:!?\"'()[]-\u2013\u2014\u2026\u2018\u2019\u201c\u201d")


class AlignedWord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    start: int = Field(ge=0)  # character offsets into the transcript (record text)
    end: int = Field(gt=0)
    start_s: float = Field(ge=0)  # seconds into the recording
    end_s: float = Field(gt=0)
    probability: float | None = None  # the recognizer's word probability, as reported; None for exact (synthesized) timings

    @model_validator(mode="after")
    def _check(self) -> AlignedWord:
        if self.end - self.start != len(self.text):
            raise ValueError(f"word {self.text!r}: span length {self.end - self.start} does not match text length {len(self.text)}")
        if self.end_s <= self.start_s:
            raise ValueError(f"word {self.text!r}: end time {self.end_s} is not after start time {self.start_s}")
        return self


class UnalignedWord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    start: int
    end: int
    reason: str


class AudioAlignment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: str
    audio_file: str  # file name of the recording, in the same folder as the alignment file
    audio_sha256: str
    transcript_sha256: str
    sample_rate: int = Field(gt=0)
    duration_s: float = Field(gt=0)
    aligner: str = Field(min_length=1)
    words: list[AlignedWord]
    exact: bool = False  # True only when timings are known by construction (synthesized audio), never for recognition
    padding_s: float | None = Field(default=None, ge=0)  # interval padding for this alignment; None = DEFAULT_PADDING_S
    source_transcription_sha256: str | None = None  # the transcription JSON these timings came from, if any
    unaligned: list[UnalignedWord] = Field(default_factory=list)  # transcript words without usable timestamps



class AudioInterval(BaseModel):
    """A time range of the recording to replace, with the transcript spans it came from."""

    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)
    char_start: int
    char_end: int
    finding_ids: list[str] = Field(default_factory=list)


class AlignmentError(ValueError):
    """The alignment does not match the transcript or recording, or a span cannot be located in the audio."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def alignment_path_for(audio_path: Path) -> Path:
    return audio_path.with_name(audio_path.stem + ".alignment.json")


def load_alignment(path: Path) -> AudioAlignment:
    return AudioAlignment.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))


def validate_alignment(alignment: AudioAlignment, transcript: str, audio_bytes: bytes | None = None) -> list[str]:
    """Every aligned word must point at its own text in this transcript, in order, inside the recording."""
    errors = []
    if alignment.transcript_sha256 != sha256_bytes(transcript.encode("utf-8")):
        errors.append("the alignment was made for a different transcript (transcript hash mismatch)")
    if audio_bytes is not None and alignment.audio_sha256 != sha256_bytes(audio_bytes):
        errors.append("the recording no longer matches the aligned version (audio hash mismatch)")
    previous_end = 0
    for w in alignment.words:
        if w.end > len(transcript) or transcript[w.start : w.end] != w.text:
            errors.append(f"aligned word {w.text!r} does not match the transcript at [{w.start}:{w.end}]")
        if w.start < previous_end:
            errors.append(f"aligned word {w.text!r} at [{w.start}:{w.end}] overlaps or precedes the previous word")
        if w.end_s > alignment.duration_s + 1e-6:
            errors.append(f"aligned word {w.text!r} ends at {w.end_s}s, after the recording ends ({alignment.duration_s}s)")
        previous_end = w.end
    return errors


def span_to_interval(alignment: AudioAlignment, start: int, end: int, transcript: str,
                     finding_ids: list[str] | None = None, padding_s: float = DEFAULT_PADDING_S) -> AudioInterval:
    """The time range covering every word that overlaps the character span [start, end), padded and clipped.

    Raises AlignmentError if a character of the span that could be spoken is not covered by any aligned word.
    """
    words = [w for w in alignment.words if w.start < end and w.end > start]
    covered = set()
    for w in words:
        covered.update(range(max(w.start, start), min(w.end, end)))
    missing = [i for i in range(start, end) if i not in covered and transcript[i] not in UNSPOKEN]
    if not words or missing:
        raise AlignmentError(f"span [{start}:{end}] {transcript[start:end]!r} is not fully covered by aligned words, "
                             "so it cannot be located in the recording")
    return AudioInterval(start_s=max(0.0, min(w.start_s for w in words) - padding_s),
                         end_s=min(alignment.duration_s, max(w.end_s for w in words) + padding_s),
                         char_start=start, char_end=end, finding_ids=list(finding_ids or []))


def spans_to_intervals(alignment: AudioAlignment, spans, transcript: str,
                       padding_s: float = DEFAULT_PADDING_S) -> tuple[list[AudioInterval], list[str]]:
    """Map redaction spans (anything with start, end, finding_ids) to intervals; return (intervals, errors)."""
    intervals, errors = [], []
    for s in spans:
        try:
            intervals.append(span_to_interval(alignment, s.start, s.end, transcript, s.finding_ids, padding_s))
        except AlignmentError as exc:
            errors.append(str(exc))
    return intervals, errors


# --- alignment quality --------------------------------------------------------------------------

MIN_WORD_PROBABILITY = 0.5  # below this the recognizer itself was unsure of the word
MAX_SECONDS_PER_CHAR = 0.6  # a word lasting longer than 0.5 s + 0.6 s per spoken character is implausible
MIN_WORD_SECONDS = 0.03
# A recognizer transcript in which more than this share of words fall below MIN_WORD_PROBABILITY is treated
# as unreliable as a whole: PII may have been misheard and never detected, so a person must listen to it.
MAX_LOW_PROBABILITY_SHARE = 0.25


class SpanAlignment(BaseModel):
    """How well a transcript span is located in the recording.

    GOOD: every spoken character is covered by words with plausible timestamps (exact for synthesized audio).
    UNCERTAIN: covered, but a word has a low recognizer probability or an implausible duration; a reviewer
      must confirm or set the interval before it is used.
    MISSING: part of the span has no timestamps; no interval is produced at all.
    """

    char_start: int
    char_end: int
    quality: Literal["GOOD", "UNCERTAIN", "MISSING"]
    interval: AudioInterval | None = None
    reasons: list[str] = Field(default_factory=list)


def assess_span(alignment: AudioAlignment, start: int, end: int, transcript: str,
                finding_ids: list[str] | None = None) -> SpanAlignment:
    padding = DEFAULT_PADDING_S if alignment.padding_s is None else alignment.padding_s
    unaligned = [u for u in alignment.unaligned if u.start < end and u.end > start]
    try:
        interval = span_to_interval(alignment, start, end, transcript, finding_ids, padding)
    except AlignmentError:
        interval = None
    if interval is None or unaligned:
        reasons = [f"no timestamps for {u.text!r} ({u.reason})" for u in unaligned] or [
            "part of the span is not covered by any aligned word"]
        return SpanAlignment(char_start=start, char_end=end, quality="MISSING", reasons=reasons)
    reasons = []
    if not alignment.exact:
        for w in (w for w in alignment.words if w.start < end and w.end > start):
            spoken = sum(1 for c in w.text if c not in UNSPOKEN)
            duration = w.end_s - w.start_s
            if w.probability is not None and w.probability < MIN_WORD_PROBABILITY:
                reasons.append(f"recognizer probability {w.probability:.2f} for {w.text!r} is below {MIN_WORD_PROBABILITY}")
            if duration > 0.5 + MAX_SECONDS_PER_CHAR * spoken:
                reasons.append(f"{w.text!r} lasts {duration:.2f} s, implausibly long for {spoken} spoken character(s)")
            if duration < MIN_WORD_SECONDS:
                reasons.append(f"{w.text!r} lasts {duration:.3f} s, implausibly short")
    return SpanAlignment(char_start=start, char_end=end, quality="UNCERTAIN" if reasons else "GOOD", interval=interval,
                         reasons=reasons)


def transcript_reliability(alignment: AudioAlignment) -> list[str]:
    """Reasons the whole recognizer transcript is unreliable (empty for exact timings or a confident transcript)."""
    if alignment.exact:
        return []
    probabilities = [w.probability for w in alignment.words if w.probability is not None]
    if not probabilities:
        return []
    low = sum(p < MIN_WORD_PROBABILITY for p in probabilities) / len(probabilities)
    if low > MAX_LOW_PROBABILITY_SHARE:
        return [f"the recognizer was unsure of {low:.0%} of the words (probability below {MIN_WORD_PROBABILITY}; "
                f"limit {MAX_LOW_PROBABILITY_SHARE:.0%}), so sensitive details may have been misheard and not detected"]
    return []
