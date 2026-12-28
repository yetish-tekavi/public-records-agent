"""Speech transcription service: a small interface, a faster-whisper backend, and a JSON result schema.

Design rules:

* Input is always a validated WAV (``app.audio.ingest``); the result records the source SHA-256 so it can
  never be attached to a different recording.
* Only values the model actually reports are stored. ``probability`` (per word) and ``avg_logprob`` /
  ``no_speech_prob`` (per segment) are faster-whisper's own outputs, or ``None`` when unavailable. Nothing
  here is a calibrated confidence, and nothing is filled in.
* The transcript text that every later step indexes is built deterministically from the result
  (``transcript_with_spans``), so character offsets and word timestamps stay in step.
* Heavy dependencies are imported lazily: this module imports with only numpy and pydantic, which keeps
  the Colab notebook's install small. No network access happens except the backend's first model download.

The backend is optional (``requirements-audio.txt``). Colab uses the same class with ``device="cuda"``.
"""

from __future__ import annotations

import json
import platform
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.audio.ingest import DEFAULT_LIMITS, AudioInfo, AudioLimits, decode_for_asr, validate_wav

SCHEMA_VERSION = "pra-transcription/1"


class TranscribedWord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str  # as emitted by the model, including any leading space
    start_s: float | None = None
    end_s: float | None = None
    probability: float | None = None  # the model's word probability, as reported; not a calibrated confidence


class TranscriptSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    start_s: float
    end_s: float
    text: str
    words: list[TranscribedWord] = Field(default_factory=list)
    avg_logprob: float | None = None
    no_speech_prob: float | None = None


class ModelInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backend: str
    backend_version: str | None = None
    model: str
    device: str
    compute_type: str
    language: str
    beam_size: int
    vad_filter: bool
    word_timestamps: bool
    runtime: dict[str, Any] = Field(default_factory=dict)  # python, platform, CUDA device count, ...


class TranscriptionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = SCHEMA_VERSION
    source_file: str
    source_sha256: str
    audio: AudioInfo
    model: ModelInfo
    language: str
    language_probability: float | None = None
    segments: list[TranscriptSegment]
    timings_s: dict[str, float] = Field(default_factory=dict)  # measured wall-clock: model_load, transcribe
    created_at: str
    warnings: list[str] = Field(default_factory=list)

    def transcript_with_spans(self) -> tuple[str, list[tuple[int, int, TranscribedWord]]]:
        """The transcript text (one line per segment) and each word's character span in it.

        Word spans exclude surrounding whitespace. A segment without word entries contributes its text
        but no spans, so its characters will have no timestamps (and alignment will say so).
        """
        lines, spans, offset = [], [], 0
        for seg in self.segments:
            if seg.words:
                line, cursor = "", offset
                for w in seg.words:
                    piece = w.text if line else w.text.lstrip()
                    stripped = piece.strip()
                    if stripped:
                        lead = len(piece) - len(piece.lstrip())
                        start = cursor + lead
                        spans.append((start, start + len(stripped), w))
                    line += piece
                    cursor += len(piece)
                line = line.rstrip()
            else:
                line = seg.text.strip()
            if not line:
                continue
            lines.append(line)
            offset += len(line) + 1
        return "\n".join(lines), spans

    @property
    def text(self) -> str:
        return self.transcript_with_spans()[0]


class TranscriptionError(RuntimeError):
    """The backend failed; the message says why. Never replaced by a partial or invented transcript."""


class Transcriber(Protocol):
    def transcribe(self, path: Path, limits: AudioLimits = DEFAULT_LIMITS) -> TranscriptionResult: ...


class TranscriberConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = "small.en"  # chosen by benchmark, see docs/audio_redaction/evaluation.md
    device: str = "auto"  # auto | cpu | cuda
    compute_type: str = "auto"  # auto = float16 on CUDA, int8 on CPU
    language: str = "en"
    beam_size: int = Field(default=5, ge=1)
    vad_filter: bool = False
    word_timestamps: bool = True
    cpu_threads: int = Field(default=0, ge=0)
    download_root: str | None = None


def _resolve_device(config: TranscriberConfig) -> tuple[str, str]:
    import ctranslate2

    device = config.device
    if device == "auto":
        device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
    compute = config.compute_type
    if compute == "auto":
        compute = "float16" if device == "cuda" else "int8"
    return device, compute


class FasterWhisperTranscriber:
    """faster-whisper (CTranslate2 Whisper). ``model`` may be injected for tests; otherwise loaded lazily."""

    def __init__(self, config: TranscriberConfig | None = None, model: Any | None = None) -> None:
        self.config = config or TranscriberConfig()
        self._model = model
        self._device, self._compute = ("injected", "injected") if model is not None else (None, None)
        self._load_s = 0.0

    def _ensure_model(self) -> Any:
        if self._model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise TranscriptionError("faster-whisper is not installed (pip install -r requirements-audio.txt)") from exc
            self._device, self._compute = _resolve_device(self.config)
            start = time.perf_counter()
            try:
                self._model = WhisperModel(self.config.model, device=self._device, compute_type=self._compute,
                                           cpu_threads=self.config.cpu_threads, download_root=self.config.download_root)
            except Exception as exc:  # download failure, unsupported device, missing CUDA libraries
                raise TranscriptionError(f"could not load model {self.config.model!r} on {self._device}: {exc}") from exc
            self._load_s = time.perf_counter() - start
        return self._model

    def model_info(self) -> ModelInfo:
        try:
            import faster_whisper

            version = faster_whisper.__version__
        except ImportError:
            version = None
        runtime: dict[str, Any] = {"python": platform.python_version(), "platform": platform.platform()}
        try:
            import ctranslate2

            runtime |= {"ctranslate2": ctranslate2.__version__, "cuda_device_count": ctranslate2.get_cuda_device_count()}
        except ImportError:
            pass
        c = self.config
        return ModelInfo(backend="faster-whisper", backend_version=version, model=c.model, device=self._device or c.device,
                         compute_type=self._compute or c.compute_type, language=c.language, beam_size=c.beam_size,
                         vad_filter=c.vad_filter, word_timestamps=c.word_timestamps, runtime=runtime)

    def transcribe(self, path: Path, limits: AudioLimits = DEFAULT_LIMITS) -> TranscriptionResult:
        path = Path(path)
        info = validate_wav(path, limits)
        samples = decode_for_asr(path.read_bytes())
        model = self._ensure_model()
        c = self.config
        start = time.perf_counter()
        try:
            segments_iter, details = model.transcribe(samples, language=c.language, beam_size=c.beam_size,
                                                      word_timestamps=c.word_timestamps, vad_filter=c.vad_filter)
            raw_segments = list(segments_iter)  # the generator does the work; failures surface here
        except Exception as exc:
            raise TranscriptionError(f"transcription failed: {exc}") from exc
        elapsed = time.perf_counter() - start
        segments = [
            TranscriptSegment(
                index=i, start_s=float(s.start), end_s=float(s.end), text=s.text,
                words=[TranscribedWord(text=w.word, start_s=_num(w.start), end_s=_num(w.end), probability=_num(w.probability))
                       for w in (s.words or [])],
                avg_logprob=_num(getattr(s, "avg_logprob", None)), no_speech_prob=_num(getattr(s, "no_speech_prob", None)),
            )
            for i, s in enumerate(raw_segments)
        ]
        warnings = []
        if not any(seg.text.strip() for seg in segments):
            warnings.append("no speech was recognised in this recording")
        if c.word_timestamps and any(seg.text.strip() and not seg.words for seg in segments):
            warnings.append("some segments have no word timestamps")
        return TranscriptionResult(
            source_file=path.name, source_sha256=info.sha256, audio=info, model=self.model_info(),
            language=getattr(details, "language", c.language) or c.language,
            language_probability=_num(getattr(details, "language_probability", None)),
            segments=segments, timings_s={"model_load": round(self._load_s, 3), "transcribe": round(elapsed, 3)},
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), warnings=warnings,
        )


def _num(value: Any) -> float | None:
    return None if value is None else float(value)


def save_result(result: TranscriptionResult, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.model_dump_json(indent=1) + "\n", encoding="utf-8")
    return path


def load_result(path: Path) -> TranscriptionResult:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema_version") != SCHEMA_VERSION:
        raise TranscriptionError(f"{path}: unsupported schema {data.get('schema_version')!r} (expected {SCHEMA_VERSION})")
    return TranscriptionResult.model_validate(data)
