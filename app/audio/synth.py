"""Generate a synthetic recording and its word alignment from a synthetic call transcript (Windows only).

    python -m app.audio.synth data/audio/synthetic_records/record_701.txt [more records ...]

Each body line has the form ``Speaker: utterance``. Every utterance is spoken with the built-in Windows
speech synthesizer (System.Speech, offline, no cost), Dispatcher lines in one voice and everyone else in
another; speaker labels are not spoken. The synthesizer reports where each word starts in the audio, so
the alignment is exact rather than recognised. A word is taken to end where the next word starts (or,
for the last word of a line, 0.1 s after the line's last audible sample), which errs toward covering the pause after it: redaction can run slightly
long, never short.

The recording is written to the record's ``Audio File`` header path (relative to the dataset folder) as
8 kHz 16-bit mono PCM, telephone quality, with ``<stem>.alignment.json`` beside it. Both are committed
so the rest of the system (and the tests) never need the synthesizer.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import tempfile
import wave
from array import array
from pathlib import Path

from app.audio.alignment import AlignedWord, AudioAlignment, sha256_bytes
from app.data_loader import load_record, read_text

SAMPLE_RATE = 8000
LINE_GAP_S = 0.35
SILENCE_THRESHOLD = 300  # of 32767
TAIL_MARGIN_S = 0.1
VOICES = {"dispatcher": "Microsoft David Desktop"}
DEFAULT_VOICE = "Microsoft Zira Desktop"
ALIGNER = "windows-system-speech synthesis (word start times reported by the synthesizer; word end = next word start or end of sound)"

PS_SCRIPT = r"""
param([string]$InPath, [string]$OutDir)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
# Not wrapped in @(): Windows PowerShell 5.1 emits a JSON array as one object, and @() would nest it.
$items = Get-Content -Raw -Encoding UTF8 $InPath | ConvertFrom-Json
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(__RATE__, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$installed = @((New-Object System.Speech.Synthesis.SpeechSynthesizer).GetInstalledVoices() | ForEach-Object { $_.VoiceInfo.Name })
$result = New-Object System.Collections.ArrayList
for ($i = 0; $i -lt $items.Count; $i++) {
  $s = New-Object System.Speech.Synthesis.SpeechSynthesizer
  if ($installed -contains $items[$i].voice) { $s.SelectVoice($items[$i].voice) }
  $wav = Join-Path $OutDir ("line_{0}.wav" -f $i)
  $s.SetOutputToWaveFile($wav, $fmt)
  $events = New-Object System.Collections.ArrayList
  $s.add_SpeakProgress({ param($o, $e) [void]$events.Add(@{ pos = $e.CharacterPosition; count = $e.CharacterCount; ms = $e.AudioPosition.TotalMilliseconds; text = $e.Text }) })
  $s.Speak($items[$i].text)
  $voice = $s.Voice.Name
  $s.Dispose()
  [void]$result.Add(@{ wav = $wav; voice = $voice; events = $events.ToArray() })
}
ConvertTo-Json -InputObject $result.ToArray() -Depth 6 | Set-Content -Encoding UTF8 (Join-Path $OutDir 'events.json')
"""


def last_audible(pcm: bytes) -> int:
    """Frame index just past the last sample above the silence threshold, plus a safety margin.

    The synthesizer pads each utterance with silence; the last word of a line ends where the sound ends.
    """
    samples = array("h")
    samples.frombytes(pcm)
    last = max((i for i, v in enumerate(samples) if abs(v) > SILENCE_THRESHOLD), default=len(samples) - 1)
    return min(len(samples), last + 1 + int(TAIL_MARGIN_S * SAMPLE_RATE))


def utterances(body: str) -> list[tuple[int, str, str]]:
    """(offset of the utterance in the body, speaker, utterance) for each non-empty line."""
    out, offset = [], 0
    for line in body.split("\n"):
        speaker, sep, rest = line.partition(": ")
        if line.strip():
            if not sep:
                raise ValueError(f"line is not 'Speaker: utterance': {line!r}")
            out.append((offset + len(speaker) + len(sep), speaker.strip(), rest))
        offset += len(line) + 1
    return out


def synthesize(record_path: Path) -> tuple[Path, Path]:
    record = load_record(record_path)
    if not record.audio_file:
        raise ValueError(f"{record_path}: no 'Audio File' header")
    body = record.text
    lines = utterances(body)
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        (tmpdir / "in.json").write_text(json.dumps([{"text": text, "voice": VOICES.get(speaker.lower(), DEFAULT_VOICE)}
                                                    for _, speaker, text in lines]), encoding="utf-8")
        (tmpdir / "synth.ps1").write_text(PS_SCRIPT.replace("__RATE__", str(SAMPLE_RATE)), encoding="utf-8-sig")
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                        str(tmpdir / "synth.ps1"), str(tmpdir / "in.json"), str(tmpdir)], check=True)
        results = json.loads(read_text(tmpdir / "events.json"))
        results = results if isinstance(results, list) else [results]

        frames, words, cursor = bytearray(), [], 0  # cursor in frames
        gap = bytes(2 * int(LINE_GAP_S * SAMPLE_RATE))
        if len(results) != len(lines):
            raise RuntimeError(f"synthesizer returned {len(results)} line(s) for {len(lines)} utterance(s)")
        for (offset, _, text), res in zip(lines, results):
            with wave.open(res["wav"], "rb") as w:
                assert (w.getframerate(), w.getsampwidth(), w.getnchannels()) == (SAMPLE_RATE, 2, 1)
                line_frames = w.readframes(w.getnframes())
            n = len(line_frames) // 2
            events = res["events"] if isinstance(res["events"], list) else [res["events"]]
            starts: dict[int, tuple[int, float]] = {}
            for e in events:  # a word read in several parts (e.g. a phone number) reports several times; keep the first
                pos, count = int(e["pos"]), int(e["count"])
                if text[pos : pos + count] != e["text"]:
                    raise RuntimeError(f"synthesizer reported {e['text']!r} at {pos} but the utterance has {text[pos:pos + count]!r}")
                starts.setdefault(pos, (count, float(e["ms"]) / 1000))
            ordered = sorted(starts.items())
            line_start_s, line_end_s = cursor / SAMPLE_RATE, (cursor + last_audible(line_frames)) / SAMPLE_RATE
            for k, (pos, (count, t)) in enumerate(ordered):
                end_s = line_start_s + ordered[k + 1][1][1] if k + 1 < len(ordered) else line_end_s
                start = offset + pos
                words.append(AlignedWord(text=body[start : start + count], start=start, end=start + count,
                                         start_s=round(line_start_s + t, 4), end_s=round(end_s, 4)))
            frames += line_frames + gap
            cursor += n + len(gap) // 2

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(bytes(frames))
    audio = buffer.getvalue()
    audio_path = record_path.parent.parent / record.audio_file
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    audio_path.write_bytes(audio)
    alignment = AudioAlignment(record_id=record.record_id, audio_file=audio_path.name, audio_sha256=sha256_bytes(audio),
                               transcript_sha256=sha256_bytes(body.encode("utf-8")), sample_rate=SAMPLE_RATE,
                               duration_s=round(cursor / SAMPLE_RATE, 4), aligner=ALIGNER, words=words)
    alignment_path = audio_path.with_name(audio_path.stem + ".alignment.json")
    alignment_path.write_text(alignment.model_dump_json(indent=1) + "\n", encoding="utf-8")
    return audio_path, alignment_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("records", nargs="+", type=Path)
    for path in parser.parse_args().records:
        audio_path, alignment_path = synthesize(path)
        print(f"wrote {audio_path} and {alignment_path.name}")


if __name__ == "__main__":
    main()
