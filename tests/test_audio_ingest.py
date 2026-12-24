"""Checkpoint A1: validated audio ingestion."""

from __future__ import annotations

import io
import math
import os
import stat
import wave
from array import array

import pytest

from app.audio.ingest import (
    AudioLimits, AudioValidationError, decode_for_asr, sha256_bytes, store_original, validate_wav, validate_wav_bytes,
    working_directory,
)


def wav_bytes(seconds=1.0, rate=8000, channels=1, sampwidth=2, comptype_patch=None) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(sampwidth)
        w.setframerate(rate)
        n = int(seconds * rate)
        if sampwidth == 2:
            frames = array("h")
            for i in range(n):
                frames.extend([int(8000 * math.sin(2 * math.pi * 440 * i / rate))] * channels)
            w.writeframes(frames.tobytes())
        else:
            w.writeframes(bytes(n * channels * sampwidth))
    return buffer.getvalue()


def code_of(data, limits=AudioLimits()):
    with pytest.raises(AudioValidationError) as exc:
        validate_wav_bytes(data, limits)
    return exc.value.code


def test_valid_mono_and_stereo_are_accepted():
    mono = validate_wav_bytes(wav_bytes())
    assert (mono.sample_rate, mono.channels, mono.frames, mono.duration_s) == (8000, 1, 8000, 1.0)
    assert mono.sha256 == sha256_bytes(wav_bytes())
    assert validate_wav_bytes(wav_bytes(rate=16000, channels=2)).channels == 2


def test_corrupt_and_unsupported_inputs_are_rejected_with_codes():
    good = wav_bytes()
    assert code_of(b"ID3\x04 not audio" * 10) == "NOT_WAV"
    assert code_of(good[:200]) == "TRUNCATED"
    assert code_of(good[:12] + b"junkjunk" + good[20:]) == "CORRUPT"
    assert code_of(wav_bytes(sampwidth=1)) == "UNSUPPORTED_ENCODING"
    assert code_of(wav_bytes(channels=3)) == "UNSUPPORTED_CHANNELS"
    assert code_of(wav_bytes(rate=12345)) == "UNSUPPORTED_SAMPLE_RATE"


def test_limits_are_configurable():
    data = wav_bytes(seconds=2.0)
    assert code_of(data, AudioLimits(max_duration_s=1.5)) == "TOO_LONG"
    assert code_of(wav_bytes(seconds=0.05)) == "TOO_SHORT"
    assert code_of(data, AudioLimits(max_bytes=1000)) == "TOO_LARGE"
    assert validate_wav_bytes(data, AudioLimits(max_duration_s=3)).duration_s == 2.0


def test_store_original_copies_verifies_and_never_touches_the_source(tmp_path):
    src = tmp_path / "in" / "call.wav"
    src.parent.mkdir()
    src.write_bytes(wav_bytes())
    before = src.read_bytes()
    dest, info = store_original(src, tmp_path / "store")
    assert dest.read_bytes() == before and src.read_bytes() == before
    assert info.sha256 == sha256_bytes(before)
    assert not os.access(dest, os.W_OK)  # read-only copy
    assert store_original(src, tmp_path / "store")[0] == dest  # identical re-import is a no-op


def test_store_original_refuses_to_overwrite_different_content(tmp_path):
    a, b = tmp_path / "a" / "call.wav", tmp_path / "b" / "call.wav"
    for p, secs in ((a, 1.0), (b, 2.0)):
        p.parent.mkdir()
        p.write_bytes(wav_bytes(seconds=secs))
    store_original(a, tmp_path / "store")
    with pytest.raises(AudioValidationError, match="EXISTS"):
        store_original(b, tmp_path / "store")


def test_validate_wav_rejects_non_files(tmp_path):
    with pytest.raises(AudioValidationError, match="NOT_A_FILE"):
        validate_wav(tmp_path)


def test_working_directory_is_removed_even_after_errors_and_with_read_only_files():
    with pytest.raises(RuntimeError):
        with working_directory() as wd:
            f = wd / "x.wav"
            f.write_bytes(b"data")
            os.chmod(f, stat.S_IREAD)
            raise RuntimeError("boom")
    assert not wd.exists()


def test_decode_for_asr_returns_mono_16k_float():
    samples = decode_for_asr(wav_bytes(seconds=1.0, rate=8000, channels=2))
    assert samples.dtype.name == "float32" and len(samples) == 16000
    assert abs(float(samples.max()) - 8000 / 32768) < 0.01
