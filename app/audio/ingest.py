"""Validated audio ingestion: the only way audio enters the system.

Accepted input is uncompressed 16-bit PCM WAV, mono or stereo. Other formats are refused rather than
converted: converting would need an external decoder (ffmpeg/PyAV) whose output we could not verify,
and the redaction step must operate on the exact samples a reviewer heard.

Every check fails with an ``AudioValidationError`` carrying a stable ``code`` and a plain message.
Originals are never modified: ``store_original`` copies them, verifies the copy by SHA-256 and marks it
read-only. Scratch work happens in ``working_directory()``, which removes only what it created.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shutil
import stat
import sys
import tempfile
import wave
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class AudioLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_bytes: int = Field(default=50 * 1024 * 1024, gt=0)
    min_duration_s: float = Field(default=0.1, ge=0)
    max_duration_s: float = Field(default=600.0, gt=0)
    sample_rates: frozenset[int] = frozenset({8000, 11025, 16000, 22050, 24000, 32000, 44100, 48000})
    channels: frozenset[int] = frozenset({1, 2})


DEFAULT_LIMITS = AudioLimits()


class AudioInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha256: str
    size_bytes: int
    format: str = "wav/pcm_s16le"
    sample_rate: int
    channels: int
    sample_width: int
    frames: int
    duration_s: float


class AudioValidationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_wav_bytes(data: bytes, limits: AudioLimits = DEFAULT_LIMITS) -> AudioInfo:
    """Check container, encoding, integrity and limits. Returns the facts every later step relies on."""
    if len(data) > limits.max_bytes:
        raise AudioValidationError("TOO_LARGE", f"{len(data)} bytes exceeds the {limits.max_bytes}-byte limit")
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise AudioValidationError("NOT_WAV", "not a RIFF/WAVE file (only uncompressed WAV is accepted)")
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            params = w.getparams()
            raw = w.readframes(params.nframes)
    except (wave.Error, EOFError, RuntimeError) as exc:  # RuntimeError: the stdlib's chunk reader on a malformed chunk table
        raise AudioValidationError("CORRUPT", f"unreadable WAV ({type(exc).__name__}: {exc})") from exc
    if params.comptype != "NONE" or params.sampwidth != 2:
        raise AudioValidationError("UNSUPPORTED_ENCODING",
                                   f"only 16-bit PCM is accepted (got {params.sampwidth * 8}-bit, {params.comptype})")
    if params.nchannels not in limits.channels:
        raise AudioValidationError("UNSUPPORTED_CHANNELS", f"{params.nchannels} channels (accepted: {sorted(limits.channels)})")
    if params.framerate not in limits.sample_rates:
        raise AudioValidationError("UNSUPPORTED_SAMPLE_RATE", f"{params.framerate} Hz (accepted: {sorted(limits.sample_rates)})")
    expected = params.nframes * params.nchannels * params.sampwidth
    if len(raw) != expected:
        raise AudioValidationError("TRUNCATED", f"header declares {expected} bytes of audio but the file holds {len(raw)}")
    duration = params.nframes / params.framerate
    if duration < limits.min_duration_s:
        raise AudioValidationError("TOO_SHORT", f"{duration:.3f} s is shorter than {limits.min_duration_s} s")
    if duration > limits.max_duration_s:
        raise AudioValidationError("TOO_LONG", f"{duration:.1f} s exceeds the {limits.max_duration_s} s limit")
    return AudioInfo(sha256=sha256_bytes(data), size_bytes=len(data), sample_rate=params.framerate, channels=params.nchannels,
                     sample_width=params.sampwidth, frames=params.nframes, duration_s=round(duration, 6))


def validate_wav(path: Path, limits: AudioLimits = DEFAULT_LIMITS) -> AudioInfo:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise AudioValidationError("NOT_A_FILE", f"{path} is not a regular file")
    if path.stat().st_size > limits.max_bytes:  # refuse before reading a huge file into memory
        raise AudioValidationError("TOO_LARGE", f"{path.stat().st_size} bytes exceeds the {limits.max_bytes}-byte limit")
    return validate_wav_bytes(path.read_bytes(), limits)


def store_original(source: Path, dest_dir: Path, limits: AudioLimits = DEFAULT_LIMITS) -> tuple[Path, AudioInfo]:
    """Validate, copy into ``dest_dir`` (never overwriting a different file), verify the copy, mark it read-only."""
    info = validate_wav(source, limits)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / Path(source).name
    if dest.exists():
        if sha256_bytes(dest.read_bytes()) != info.sha256:
            raise AudioValidationError("EXISTS", f"{dest} already exists with different content; refusing to overwrite")
        return dest, info
    shutil.copyfile(source, dest)
    if sha256_bytes(dest.read_bytes()) != info.sha256:
        dest.unlink()
        raise AudioValidationError("COPY_MISMATCH", f"copy of {source} does not match the original")
    os.chmod(dest, stat.S_IREAD)
    return dest, info


@contextlib.contextmanager
def working_directory(prefix: str = "pra-audio-") -> Iterator[Path]:
    """A fresh temporary directory, removed afterwards even on error (read-only files included)."""
    path = Path(tempfile.mkdtemp(prefix=prefix))

    def _force(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    try:
        yield path
    finally:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_force)
        else:  # pragma: no cover - Python 3.11
            shutil.rmtree(path, onerror=_force)


def decode_for_asr(data: bytes, target_rate: int = 16000):
    """Validated WAV bytes to mono float32 samples at ``target_rate`` (what Whisper models expect).

    Channels are averaged and the signal is resampled by linear interpolation. This copy is used only
    for recognition; redaction always works on the original samples.
    """
    import numpy as np

    validate_wav_bytes(data, AudioLimits(max_bytes=max(len(data), 1), max_duration_s=10**9))
    with wave.open(io.BytesIO(data), "rb") as w:
        rate, channels = w.getframerate(), w.getnchannels()
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
    mono = samples.reshape(-1, channels).mean(axis=1)
    if rate == target_rate:
        return mono.astype(np.float32)
    duration = len(mono) / rate
    t_out = np.arange(int(round(duration * target_rate))) / target_rate
    return np.interp(t_out, np.arange(len(mono)) / rate, mono).astype(np.float32)
