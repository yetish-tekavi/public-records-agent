"""Generate synthetic recordings with exact word timings (Windows only), for demos, tests and evaluation.

    python -m app.audio.synth data/audio/synthetic_records/record_701.txt [more records ...]

Each body line has the form ``Speaker: utterance``. Every word is spoken **separately** by the built-in
Windows speech synthesizer (System.Speech: offline, no cost), trimmed to its audible samples and placed at
a known offset. A word's time range is therefore exact by construction: all of its sound lies inside the
range and nothing else does. (An earlier version read word times from the synthesizer's progress events;
those were found to run up to ~1.2 s ahead of the audio, see docs/audio_redaction/baseline.md.)

Speaker labels are not spoken. Dispatcher lines use one voice and everyone else another. Options support
the evaluation set: per-line speaking rate, pause scaling, deterministic background noise at a given SNR,
and stereo with each speaker on their own channel.

Output: 16-bit PCM WAV (8 kHz by default, telephone quality) at the record's ``Audio File`` path, with
``<stem>.alignment.json`` beside it. Generated files are committed so nothing else needs the synthesizer.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import tempfile
import wave
from array import array
from dataclasses import dataclass, field
from pathlib import Path

from app.audio.alignment import AlignedWord, AudioAlignment, alignment_path_for, sha256_bytes
from app.data_loader import load_record

SAMPLE_RATE = 8000
VOICES = {"dispatcher": "Microsoft David Desktop"}
DEFAULT_VOICE = "Microsoft Zira Desktop"
SILENCE_THRESHOLD = 200  # of 32767
WORD_GAP_S = 0.07
COMMA_GAP_S = 0.25
SENTENCE_GAP_S = 0.45
LINE_GAP_S = 0.6
LEAD_IN_S = 0.3
ALIGNER = "windows-system-speech per-word synthesis (exact word boundaries by construction)"
EDGE_PUNCTUATION = ".,;:!?\"'()[]"

PS_SCRIPT = r"""
param([string]$InPath, [string]$OutDir)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
# Not wrapped in @(): Windows PowerShell 5.1 emits a JSON array as one object, and @() would nest it.
$items = Get-Content -Raw -Encoding UTF8 $InPath | ConvertFrom-Json
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(__RATE__, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$installed = @((New-Object System.Speech.Synthesis.SpeechSynthesizer).GetInstalledVoices() | ForEach-Object { $_.VoiceInfo.Name })
$synths = @{}
for ($i = 0; $i -lt $items.Count; $i++) {
  $key = "$($items[$i].voice)|$($items[$i].rate)"
  if (-not $synths.ContainsKey($key)) {
    $s = New-Object System.Speech.Synthesis.SpeechSynthesizer
    if ($installed -contains $items[$i].voice) { $s.SelectVoice($items[$i].voice) }
    $s.Rate = [int]$items[$i].rate
    $synths[$key] = $s
  }
  $s = $synths[$key]
  $s.SetOutputToWaveFile((Join-Path $OutDir ("w_{0}.wav" -f $i)), $fmt)
  $s.Speak([string]$items[$i].text)
  $s.SetOutputToNull()
}
foreach ($s in $synths.Values) { $s.Dispose() }
"""


@dataclass
class ScriptLine:
    speaker: str
    text: str
    rate: int = 0  # System.Speech rate, -10 (slow) .. 10 (fast)
    pause_scale: float = 1.0  # multiplies the gaps after this line's words


@dataclass
class RenderOptions:
    sample_rate: int = SAMPLE_RATE
    noise_snr_db: float | None = None  # white noise relative to speech RMS; None = clean
    noise_seed: int = 0
    stereo: bool = False  # dispatcher on the left channel, everyone else on the right


@dataclass
class Rendered:
    body: str
    wav: bytes
    words: list[AlignedWord]
    duration_s: float
    speakers: list[str] = field(default_factory=list)


def body_of(lines: list[ScriptLine]) -> str:
    return "\n".join(f"{line.speaker}: {line.text}" for line in lines)


def parse_body(body: str) -> list[ScriptLine]:
    lines = []
    for line in body.split("\n"):
        speaker, sep, rest = line.partition(": ")
        if line.strip():
            if not sep:
                raise ValueError(f"line is not 'Speaker: utterance': {line!r}")
            lines.append(ScriptLine(speaker.strip(), rest))
    return lines


def tokens(text: str) -> list[tuple[int, int, str]]:
    """(start, end, trailing punctuation) for each word; edge punctuation is not part of the word span."""
    out = []
    for m in re.finditer(r"\S+", text):
        start, end = m.start(), m.end()
        while start < end and text[start] in EDGE_PUNCTUATION:
            start += 1
        trail = ""
        while end > start and text[end - 1] in EDGE_PUNCTUATION:
            trail = text[end - 1] + trail
            end -= 1
        if end > start:
            out.append((start, end, trail))
    return out


def _speak_all(items: list[dict], rate: int, tmpdir: Path) -> list[array]:
    (tmpdir / "in.json").write_text(json.dumps(items), encoding="utf-8")
    (tmpdir / "synth.ps1").write_text(PS_SCRIPT.replace("__RATE__", str(rate)), encoding="utf-8-sig")
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                    str(tmpdir / "synth.ps1"), str(tmpdir / "in.json"), str(tmpdir)], check=True)
    out = []
    for i in range(len(items)):
        with wave.open(str(tmpdir / f"w_{i}.wav"), "rb") as w:
            assert (w.getframerate(), w.getsampwidth(), w.getnchannels()) == (rate, 2, 1)
            a = array("h")
            a.frombytes(w.readframes(w.getnframes()))
        out.append(a)
    return out


def _trim(samples: array) -> array:
    loud = [i for i, v in enumerate(samples) if abs(v) > SILENCE_THRESHOLD]
    return samples[loud[0] : loud[-1] + 1] if loud else array("h")


def render(lines: list[ScriptLine], options: RenderOptions | None = None) -> Rendered:
    """Speak every word separately and assemble the recording; word ranges index ``body_of(lines)``."""
    options = options or RenderOptions()
    rate = options.sample_rate
    body = body_of(lines)
    plan = []  # (line index, body start, body end, trailing punctuation)
    offset = 0
    for li, line in enumerate(lines):
        utter = offset + len(line.speaker) + 2
        plan += [(li, utter + s, utter + e, trail) for s, e, trail in tokens(line.text)]
        offset += len(line.speaker) + 2 + len(line.text) + 1
    items = [{"text": body[s:e], "voice": VOICES.get(lines[li].speaker.lower(), DEFAULT_VOICE), "rate": lines[li].rate}
             for li, s, e, _ in plan]
    with tempfile.TemporaryDirectory() as tmp:
        clips = [_trim(c) for c in _speak_all(items, rate, Path(tmp))]

    words, placed = [], []  # placed: (start frame, clip, channel)
    cursor = int(LEAD_IN_S * rate)
    for k, ((li, s, e, trail), clip) in enumerate(zip(plan, clips)):
        if not clip:
            raise RuntimeError(f"the synthesizer produced no audible sound for {body[s:e]!r}")
        channel = 0 if lines[li].speaker.lower() == "dispatcher" else 1
        placed.append((cursor, clip, channel))
        words.append(AlignedWord(text=body[s:e], start=s, end=e, start_s=round(cursor / rate, 4),
                                 end_s=round((cursor + len(clip)) / rate, 4)))
        last_in_line = k + 1 == len(plan) or plan[k + 1][0] != li
        gap = (LINE_GAP_S if last_in_line
               else SENTENCE_GAP_S if any(c in trail for c in ".?!") else COMMA_GAP_S if trail else WORD_GAP_S)
        cursor += len(clip) + int(gap * lines[li].pause_scale * rate)
    total = cursor + int(LEAD_IN_S * rate)
    left = array("h", [0]) * total
    right = array("h", [0]) * total
    for start, clip, channel in placed:
        target = right if (options.stereo and channel == 1) else left
        target[start : start + len(clip)] = clip
    channels = [left, right] if options.stereo else [left]
    if options.noise_snr_db is not None:
        channels = _add_noise(channels, words, rate, options)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(len(channels))
        w.setsampwidth(2)
        w.setframerate(rate)
        if len(channels) == 2:
            frames = array("h", [0]) * (2 * total)
            frames[0::2], frames[1::2] = channels
            w.writeframes(frames.tobytes())
        else:
            w.writeframes(channels[0].tobytes())
    return Rendered(body=body, wav=buffer.getvalue(), words=words, duration_s=round(total / rate, 4),
                    speakers=sorted({line.speaker for line in lines}))


def _add_noise(channels: list[array], words, rate: int, options: RenderOptions) -> list[array]:
    """Deterministic white noise at ``noise_snr_db`` below the RMS of the speech (measured inside word ranges)."""
    import numpy as np

    rng = np.random.default_rng(options.noise_seed)
    signals = [np.frombuffer(c.tobytes(), dtype="<i2").astype(np.float64) for c in channels]
    speech = np.concatenate([s[int(w.start_s * rate) : int(w.end_s * rate)] for s in signals for w in words])
    speech_rms = float(np.sqrt(np.mean(speech[np.abs(speech) > 0] ** 2)))
    noise_rms = speech_rms / (10 ** (options.noise_snr_db / 20))
    return [array("h", np.clip(np.round(s + rng.normal(0, noise_rms, len(s))), -32768, 32767).astype("<i2").tobytes())
            for s in signals]


def alignment_for(record_id: str, audio_name: str, rendered: Rendered, sample_rate: int = SAMPLE_RATE) -> AudioAlignment:
    return AudioAlignment(record_id=record_id, audio_file=audio_name, audio_sha256=sha256_bytes(rendered.wav),
                          transcript_sha256=sha256_bytes(rendered.body.encode("utf-8")), sample_rate=sample_rate,
                          duration_s=rendered.duration_s, aligner=ALIGNER, words=rendered.words, exact=True)


def synthesize(record_path: Path, options: RenderOptions | None = None) -> tuple[Path, Path]:
    record = load_record(record_path)
    if not record.audio_file:
        raise ValueError(f"{record_path}: no 'Audio File' header")
    rendered = render(parse_body(record.text), options)
    if rendered.body != record.text:
        raise ValueError(f"{record_path}: the body is not in 'Speaker: utterance' form, one line per utterance")
    audio_path = record_path.parent.parent / record.audio_file
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    audio_path.write_bytes(rendered.wav)
    alignment_path = alignment_path_for(audio_path)
    alignment_path.write_text(alignment_for(record.record_id, audio_path.name, rendered).model_dump_json(indent=1) + "\n",
                              encoding="utf-8")
    return audio_path, alignment_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("records", nargs="+", type=Path)
    for path in parser.parse_args().records:
        audio_path, alignment_path = synthesize(path)
        print(f"wrote {audio_path} and {alignment_path.name}")


if __name__ == "__main__":
    main()
