"""Audio pipeline: recording -> transcription -> word alignment -> transcript record, as portable artifacts.

Two halves, so recognition can run anywhere (this machine's CPU, or a Colab GPU) and review always runs here:

* ``process_recording`` (local or Colab) validates a synthetic WAV, transcribes it, derives the word
  alignment and a draft record, and writes them with a manifest of SHA-256 hashes into one artifact folder.
  It is resumable: a finished transcription for the same audio is reused after a restart or disconnect.
* ``import_artifacts`` (local) checks every hash, checks that the transcription was made from *this*
  recording, re-derives the alignment and record from the transcription with the local code (the shipped
  derived files must match exactly), stores a read-only copy of the original audio, and adds the record and a
  synthetic request to a dataset the reviewer app can open.

Only recordings explicitly declared synthetic are processed (``synthetic=True``); real recordings are out of
scope for this project.

    python -m app.audio.pipeline transcribe data/audio_eval/recordings/clear_phone.wav --record-id TEST-711 --synthetic
    python -m app.audio.pipeline import outputs/audio_artifacts/TEST-711 --audio data/audio_eval/recordings/clear_phone.wav --synthetic
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.audio.alignment import AlignedWord, AudioAlignment, UnalignedWord, alignment_path_for, sha256_bytes
from app.audio.ingest import DEFAULT_LIMITS, AudioLimits, store_original, validate_wav
from app.audio.transcription import (
    FasterWhisperTranscriber, ModelInfo, Transcriber, TranscriberConfig, TranscriptionResult, load_result, save_result,
)

ARTIFACT_SCHEMA = "pra-audio-artifacts/1"
# Recognizer word timestamps are approximate; intervals derived from them get wider padding than exact
# synthesized timings. Measured on the A7 set with small.en (docs/audio_redaction/evaluation.md): words
# end up to 0.48 s after the recognizer says (p95 0.28 s) and start at most 0.20 s before, so 0.5 s per side.
ASR_PADDING_S = 0.5
DEFAULT_ARTIFACT_DIR = Path("outputs") / "audio_artifacts"
DEFAULT_IMPORT_DATASET = Path("outputs") / "audio_dataset"


class ArtifactManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = ARTIFACT_SCHEMA
    record_id: str
    source_file: str
    source_sha256: str
    files: dict[str, str]  # artifact file name -> sha256
    model: ModelInfo
    timings_s: dict[str, float] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    resumed: bool = False
    created_at: str
    environment: dict[str, str] = Field(default_factory=dict)


class PipelineError(ValueError):
    pass


def alignment_from_transcription(result: TranscriptionResult, record_id: str, audio_file: str,
                                 transcription_sha256: str | None = None) -> AudioAlignment:
    """Word alignment from recognizer word timestamps. Words without usable timestamps are listed, not guessed."""
    text, spans = result.transcript_with_spans()
    duration = result.audio.duration_s
    words, unaligned = [], []
    for start, end, w in spans:
        reason = None
        if w.start_s is None or w.end_s is None:
            reason = "no timestamp from the recognizer"
        elif w.end_s <= w.start_s:
            reason = f"zero or negative duration ({w.start_s:.3f}-{w.end_s:.3f} s)"
        elif w.start_s >= duration:
            reason = f"starts after the recording ends ({w.start_s:.3f} s)"
        if reason:
            unaligned.append(UnalignedWord(text=text[start:end], start=start, end=end, reason=reason))
        else:
            words.append(AlignedWord(text=text[start:end], start=start, end=end, start_s=round(max(0.0, w.start_s), 4),
                                     end_s=round(min(duration, w.end_s), 4), probability=w.probability))
    m = result.model
    return AudioAlignment(record_id=record_id, audio_file=audio_file, audio_sha256=result.source_sha256,
                          transcript_sha256=sha256_bytes(text.encode("utf-8")), sample_rate=result.audio.sample_rate,
                          duration_s=duration, aligner=f"{m.backend} {m.backend_version} {m.model} word timestamps ({m.device}, {m.compute_type})",
                          words=words, exact=False, padding_s=ASR_PADDING_S, source_transcription_sha256=transcription_sha256,
                          unaligned=unaligned)


def record_document(record_id: str, title: str, record_date: date, audio_file: str, transcript: str) -> str:
    if not transcript.strip():
        raise PipelineError("the transcript is empty; there is nothing to review (was any speech recognised?)")
    return (f"Record ID: {record_id}\nRecord Type: audio_transcript\nTitle: {title}\nRecord Date: {record_date.isoformat()}\n"
            f"Synthetic: yes\nAudio File: recordings/{audio_file}\n\n{transcript}\n")


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _environment() -> dict[str, str]:
    env = {"colab": "yes" if "COLAB_RELEASE_TAG" in os.environ or "COLAB_GPU" in os.environ else "no"}
    if os.environ.get("COLAB_RELEASE_TAG"):
        env["colab_release"] = os.environ["COLAB_RELEASE_TAG"]
    return env


def process_recording(audio_path: Path, out_dir: Path, record_id: str, *, synthetic: bool,
                      transcriber: Transcriber | None = None, title: str | None = None, record_date: date | None = None,
                      limits: AudioLimits = DEFAULT_LIMITS, resume: bool = True) -> tuple[Path, ArtifactManifest]:
    """Transcribe and align one recording into ``out_dir/<record_id>/``. Returns (artifact folder, manifest)."""
    if not synthetic:
        raise PipelineError("only synthetic recordings may be processed in this project (pass synthetic=True only for synthetic audio)")
    audio_path = Path(audio_path)
    info = validate_wav(audio_path, limits)
    folder = Path(out_dir) / record_id
    folder.mkdir(parents=True, exist_ok=True)
    transcription_path = folder / "transcription.json"

    resumed = False
    result = None
    if resume and transcription_path.exists():
        try:
            previous = load_result(transcription_path)
            if previous.source_sha256 == info.sha256:
                result, resumed = previous, True
        except Exception:
            result = None  # an unreadable partial file is redone
    if result is None:
        result = (transcriber or FasterWhisperTranscriber()).transcribe(audio_path, limits)
        _write_atomic(transcription_path, (result.model_dump_json(indent=1) + "\n").encode("utf-8"))

    transcription_sha = sha256_bytes(transcription_path.read_bytes())
    alignment = alignment_from_transcription(result, record_id, audio_path.name, transcription_sha)
    transcript = result.text
    files = {
        "alignment.json": (alignment.model_dump_json(indent=1) + "\n").encode("utf-8"),
        "record.txt": record_document(record_id, title or f"Synthetic call recording {audio_path.stem}",
                                      record_date or date.today(), audio_path.name, transcript).encode("utf-8"),
    }
    for name, data in files.items():
        _write_atomic(folder / name, data)
    manifest = ArtifactManifest(
        record_id=record_id, source_file=audio_path.name, source_sha256=info.sha256,
        files={"transcription.json": transcription_sha} | {n: sha256_bytes(d) for n, d in files.items()},
        model=result.model, timings_s=result.timings_s, warnings=result.warnings, resumed=resumed,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), environment=_environment(),
    )
    _write_atomic(folder / "manifest.json", (manifest.model_dump_json(indent=1) + "\n").encode("utf-8"))
    return folder, manifest


def import_artifacts(artifact_dir: Path, audio_path: Path, dataset_dir: Path, *, synthetic: bool,
                     limits: AudioLimits = DEFAULT_LIMITS) -> Path:
    """Verify an artifact folder against the local recording and add it to ``dataset_dir``. Returns the record path."""
    if not synthetic:
        raise PipelineError("only synthetic recordings may be imported in this project")
    artifact_dir, audio_path, dataset_dir = Path(artifact_dir), Path(audio_path), Path(dataset_dir)
    manifest = ArtifactManifest.model_validate(json.loads((artifact_dir / "manifest.json").read_text(encoding="utf-8")))
    if manifest.schema_version != ARTIFACT_SCHEMA:
        raise PipelineError(f"unsupported artifact schema {manifest.schema_version!r}")
    for name, digest in manifest.files.items():
        path = artifact_dir / name
        if not path.exists() or sha256_bytes(path.read_bytes()) != digest:
            raise PipelineError(f"{name} is missing or does not match the manifest hash")
    info = validate_wav(audio_path, limits)
    result = load_result(artifact_dir / "transcription.json")
    if info.sha256 != manifest.source_sha256 or info.sha256 != result.source_sha256:
        raise PipelineError("the transcription was made from a different recording (audio hash mismatch)")

    alignment = alignment_from_transcription(result, manifest.record_id, audio_path.name, manifest.files["transcription.json"])
    if (alignment.model_dump_json(indent=1) + "\n").encode("utf-8") != (artifact_dir / "alignment.json").read_bytes():
        raise PipelineError("alignment.json does not match what this code derives from transcription.json (different code version?)")
    record_text = (artifact_dir / "record.txt").read_text(encoding="utf-8")
    if result.text not in record_text or f"Record ID: {manifest.record_id}\n" not in record_text:
        raise PipelineError("record.txt does not match transcription.json")

    stored, _ = store_original(audio_path, dataset_dir / "recordings", limits)
    number = manifest.record_id.split("-")[-1]
    targets = {
        dataset_dir / "synthetic_records" / f"record_{number}.txt": record_text.encode("utf-8"),
        alignment_path_for(stored): (alignment.model_dump_json(indent=1) + "\n").encode("utf-8"),
        dataset_dir / "synthetic_requests" / f"request_{number}.txt": (
            f"Request ID: OPRA-TEST-{number}\nRecord ID: {manifest.record_id}\nDate Received: {date.today().isoformat()}\n"
            f"Requester: Synthetic Audio Requester\nSynthetic: yes\n\nI request a copy of the audio recording {manifest.source_file}.\n"
        ).encode("utf-8"),
    }
    for path, data in targets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.read_bytes() != data:
            raise PipelineError(f"{path} already exists with different content; refusing to overwrite")
        _write_atomic(path, data)
    return dataset_dir / "synthetic_records" / f"record_{number}.txt"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    t = sub.add_parser("transcribe", help="transcribe and align one synthetic WAV into an artifact folder")
    t.add_argument("audio", type=Path)
    t.add_argument("--record-id", required=True, help="TEST-NNN")
    t.add_argument("--out", type=Path, default=DEFAULT_ARTIFACT_DIR)
    t.add_argument("--model", default=TranscriberConfig().model)
    t.add_argument("--device", default="auto")
    t.add_argument("--title")
    t.add_argument("--synthetic", action="store_true", help="required: confirms the recording is synthetic")
    i = sub.add_parser("import", help="verify an artifact folder and add it to a dataset for review")
    i.add_argument("artifacts", type=Path)
    i.add_argument("--audio", type=Path, required=True, help="the local copy of the recording that was transcribed")
    i.add_argument("--dataset", type=Path, default=DEFAULT_IMPORT_DATASET)
    i.add_argument("--synthetic", action="store_true", help="required: confirms the recording is synthetic")
    args = parser.parse_args()
    if args.command == "transcribe":
        folder, manifest = process_recording(args.audio, args.out, args.record_id, synthetic=args.synthetic, title=args.title,
                                             transcriber=FasterWhisperTranscriber(TranscriberConfig(model=args.model, device=args.device)))
        print(f"wrote {folder} ({'resumed' if manifest.resumed else 'transcribed'}; model {manifest.model.model} on {manifest.model.device})")
        for w in manifest.warnings:
            print(f"warning: {w}")
    else:
        print(f"imported {import_artifacts(args.artifacts, args.audio, args.dataset, synthetic=args.synthetic)}")


if __name__ == "__main__":
    main()
