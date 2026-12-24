"""Shared helpers for audio tests: fake ASR backend and real-model availability checks."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass, field
from pathlib import Path

HF_CACHE = Path.home() / ".cache" / "huggingface" / "hub"
ASR_MODEL = "small.en"


def asr_available(model: str = ASR_MODEL) -> bool:
    return (importlib.util.find_spec("faster_whisper") is not None
            and (HF_CACHE / f"models--Systran--faster-whisper-{model}").exists())


@dataclass
class FakeWord:
    word: str
    start: float | None
    end: float | None
    probability: float | None = 0.9


@dataclass
class FakeSegment:
    start: float
    end: float
    text: str
    words: list[FakeWord] = field(default_factory=list)
    avg_logprob: float = -0.2
    no_speech_prob: float = 0.01


@dataclass
class FakeInfo:
    language: str = "en"
    language_probability: float = 1.0


class FakeWhisperModel:
    """Mimics faster_whisper.WhisperModel.transcribe for unit tests (scripted segments, no model)."""

    def __init__(self, segments: list[FakeSegment] | None = None, error: Exception | None = None) -> None:
        self.segments = segments or []
        self.error = error
        self.calls = []

    def transcribe(self, audio, **kwargs):
        self.calls.append(kwargs | {"samples": len(audio)})
        if self.error:
            def failing():
                raise self.error
                yield  # pragma: no cover
            return failing(), FakeInfo()
        return iter(self.segments), FakeInfo()


def words(*items: tuple[str, float | None, float | None]) -> list[FakeWord]:
    return [FakeWord(w, s, e) for w, s, e in items]
