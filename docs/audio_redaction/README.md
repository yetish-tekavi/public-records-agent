# Audio redaction with Colab-assisted transcription

This feature extends the Public Records Compliance Assistant to synthetic call recordings. It
transcribes and aligns the audio, finds spoken PII, applies the existing policy review, gets human
approval, and writes a deterministic muted copy of the recording, with a full audit trail.

- It is an extension, not a rewrite. The same four agents, LangGraph workflow, MCP tools, retrieval,
  selective ToT and review session handle a transcript exactly as they handle any other record.
- **Synthetic recordings only.** The pipeline refuses input that is not marked synthetic. Nothing
  is published or transmitted.

| Document | What it holds |
|---|---|
| [baseline.md](baseline.md) | What existed before this branch, verified by running it, and the defects found |
| [progress.md](progress.md) | Checkpoints A1 to A8 with status and evidence |
| [evaluation.md](evaluation.md) | A7 evaluation: what was measured and what it means |
| [evaluation/evaluation.md](evaluation/evaluation.md), [evaluation/results.json](evaluation/results.json) | Generated report and raw per-case results |
| [../../notebooks/audio_redaction_colab.ipynb](../../notebooks/audio_redaction_colab.ipynb) | Colab notebook (GPU transcription) |

## Pipeline

```
 WAV ──► validate (A1) ──► transcribe (A2) ──► word timestamps ──► record + alignment artifacts (A3)
          ingest.py         transcription.py     pipeline.py          import: hashes verified, alignment re-derived
                                                                          │
                                                                          ▼
 Orchestrator ─► Record Analysis (detect_pii + spoken-digit rule, A4/A5) ─► Policy Research (search_policy)
             ─► Compliance & QA ─► evidence decision ─► standard path │ selective ToT (only AMBIGUOUS/CONFLICTING)
                                                                          │
                                                                          ▼  interrupt(): human review (A6)
 Review session: per-finding alignment quality GOOD / UNCERTAIN / MISSING, mute intervals, reviewer-set intervals,
                 whole-transcript reliability check, in-memory preview, explicit authorization
                                                                          │
                                                                          ▼
 finalize: text derivative + muted WAV (every channel), both or neither; sample-level verification; hash-chained audit
```

| Component | Module | Notes |
|---|---|---|
| Ingestion | `app/audio/ingest.py` | 16-bit PCM WAV, mono or stereo. Size, duration, rate and channel limits; SHA-256; stored originals are read-only |
| Transcription | `app/audio/transcription.py` | `Transcriber` interface; `FasterWhisperTranscriber` (CPU int8, or CUDA in Colab); JSON schema `pra-transcription/1`; model values only, no invented confidences |
| Alignment and artifacts | `app/audio/pipeline.py` | Words without usable timestamps are listed, not guessed. Resumable. `import` refuses anything whose hashes or re-derived alignment do not match |
| Spoken PII | `app/audio/spoken.py` | Deterministic rule for phone numbers and IP addresses spoken as words, for `audio_transcript` records; repeated values in any written form |
| Alignment quality | `app/audio/alignment.py` | `assess_span` rates each span; `transcript_reliability` flags a transcript the recognizer was unsure of |
| Review and muting | `app/review/session.py`, `app/audio/redact_audio.py` | `audio_plan`, `set_audio_interval`, `confirm_transcript_review`, `audio_findings`, `preview_audio`; mute on every channel |
| Reviewer UI | `app/review_app.py` | "Audio review" section |
| Evaluation | `app/audio/evaluate.py`, `data/audio_eval/` | Exact ground truth; full-pipeline and recognizer-only benchmarks |

## Safety rules

- **No precise-looking guesses.** A span whose timestamps are uncertain (low recognizer
  probability, or an implausible duration) or missing gets **no** mute interval. It blocks
  finalization until a reviewer listens and sets the interval.
  - The reviewer's interval is used exactly as given and logged with their reason.
- **An unreliable transcript blocks export.** If more than 25% of words fall below probability 0.5,
  PII may have been misheard and never detected. A reviewer must listen to the whole recording and
  confirm, with a note, before anything can be exported.
- **Detection is not a legal decision.** Recommendations rest on retrieved OPRA/GRC text. With no
  retrieved basis the result is `HUMAN_REVIEW_REQUIRED`. Scores, recognizer probabilities and ToT
  scores never count as approval.
- **Originals are immutable.** The muted copy is a separate file, verified sample by sample: every
  muted frame is zero on every channel, and every other sample is identical to the original. It is
  written together with the text derivative or not at all.
- **Everything is logged.** Interval changes, transcript confirmations, decisions and finalization
  are append-only, hash-chained events, and the audit report has an `audio_review` section.

## Running it

```bash
pip install -r requirements.txt -r requirements-audio.txt      # audio extras: faster-whisper, ctranslate2, av (pinned)

# Transcribe and align a synthetic recording on CPU, then import it for review
python -m app.audio.pipeline transcribe data/audio/recordings/record_701.wav --record-id TEST-801 --synthetic
python -m app.audio.pipeline import outputs/audio_artifacts/TEST-801 --audio data/audio/recordings/record_701.wav --synthetic
streamlit run app/review_app.py      # dataset "Imported recordings (audio pipeline)" or "Audio recordings"

# Evaluation (A7)
python -m app.audio.evaluate build                                 # Windows only: re-render data/audio_eval (deterministic)
python -m app.audio.evaluate run --models small.en base.en tiny.en # full pipeline; writes docs/audio_redaction/evaluation/
python -m app.audio.evaluate asr --models small.en                 # recognizer-only accuracy and speed

python -m pytest tests/test_audio_*.py                             # audio tests (real-model tests skip if the model is not cached)
```

Run `python -m app.audio.pipeline --help` for every option. Models are downloaded from Hugging
Face on first use; tests never download.

## Google Colab (optional GPU transcription)

The application never depends on Colab. Colab is an optional batch environment that runs the same
repository modules on a GPU.

1. Open
   <https://colab.research.google.com/github/yetish-tekavi/public-records-agent/blob/main/notebooks/audio_redaction_colab.ipynb>.
2. Choose **Runtime → Change runtime type → T4 GPU**, then **Runtime → Run all**. The cells run
   in order:
   1. environment and GPU check;
   2. settings;
   3. clone the branch;
   4. pinned installs, plus the CUDA 12 libraries on a GPU (about 1.3 GB; Colab no longer includes them);
   5. load the model;
   6. choose recordings (the committed synthetic sets, or upload your own synthetic WAV with
      `UPLOAD = True`);
   7. transcribe and align (resumable);
   8. run metadata and speed benchmark;
   9. accuracy against the exact ground truth (`8b`);
   10. zip the outputs;
   11. instructions for returning them.
3. **After a disconnect or restart,** run all again from the top. Finished transcriptions are reused
   only if Colab reconnects you to the same machine.
4. **Expected outputs** in `pra_audio_artifacts_<time>.zip`:
   - `artifacts/TEST-8NN/{transcription.json, alignment.json, record.txt, manifest.json}`
   - `run_metadata.json`, which includes the GPU name
   - `benchmark.json` (`"device": "cuda"`)
   - `asr_benchmark.json`
5. **Bring the results back.** Unzip into `outputs/` (git-ignored), then run
   `python -m app.audio.pipeline import <folder> --audio <the same local WAV> --synthetic`.
6. **CPU fallback:** set `DEVICE = "cpu"`. `small.en` needs about 2 GB of RAM.

Never commit `outputs/`, uploaded audio, credentials, or anything from a mounted Drive.

## Limitations

- **Synthetic speech only.** The evaluation set uses one family of synthetic voices. Results do not
  describe real callers, accents, telephone codecs or crosstalk.
- **Thresholds were set on this data.** The padding (0.5 s) and the unreliable-transcript threshold
  (25% of words below 0.5) were chosen from the A7 measurements on the same 10 recordings. They are
  not validated on independent data.
- **Uniform timestamp offsets go undetected.** A whole transcript shifted in time keeps plausible
  word durations, so the quality checks cannot catch it. Padding and a reviewer listening to the
  preview are the only defences. See `evaluation.md`.
- **No speaker diarization.** Imported transcripts have no `Dispatcher:` / `Caller:` labels.
- **WAV only.** MP3 and other formats are refused rather than converted.
- **Values spoken in words.** Only phone numbers and IP addresses are recognised in that form.
- **GPU and CPU transcripts can differ.** GPU transcription was verified on a Colab T4 on 2026-12-29;
  see [evaluation.md](evaluation.md). The notebook's own CUDA install step has not been re-run on Colab
  since it was added.
