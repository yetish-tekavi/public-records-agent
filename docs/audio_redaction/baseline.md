# Audio redaction: baseline assessment

Branch `feature/audio-redaction-colab`, created from `origin/main` at `f7c56ba` on 2026-12-24. It
includes commit `16d0a38`, which carries over the earlier, previously uncommitted audio-redaction
work from `feature/audio-redaction`.

This was verified by running code, not by reading the README.

## Test baseline

`python -m pytest` (Windows, Python 3.14.7) gave **336 passed, 0 failed, 0 skipped** in 182 s.
The full log is in `evidence/baseline_pytest.txt`.
- 314 of those tests are the existing suite on `main`. The same 314 also passed on GitHub Actions
  (Ubuntu) on the unmerged `chore/ai-dev-workflow` branch.
- 22 come from the carried-over audio work.

## Verified functionality (by tests and runs)

| Area | Status | Evidence |
|---|---|---|
| Four agents: Orchestrator, Record Analysis, Policy Research, Compliance QA | Rule-based and deterministic; no LLM chooses steps | `tests/test_m4_workflow.py`, `tests/test_m4_scenarios.py` |
| LangGraph workflow with an evidence decision (CLEAR, MISSING, AMBIGUOUS or CONFLICTING) and `interrupt()` for human review | Working | `tests/test_m4_workflow.py` |
| MCP stdio server with 4 read-only tools | Working | `tests/test_mcp_integration.py` |
| Hybrid BM25 plus ChromaDB retrieval over 5 nj.gov documents | Working with the embedding model cached | `tests/test_policy_*.py` |
| Selective, bounded Tree of Thought | Working | `tests/test_m4_tot.py` |
| Streamlit review: approve, reject, modify, re-evaluate, manual redactions, finalization blockers, hash-chained audit | Working | `tests/test_m5_*.py`, `tests/test_m6_manual_redaction.py` |
| Deterministic text redaction | Working | `tests/test_m5_redact.py` |
| Audio redaction foundation (carried over): word-alignment mapping, 16-bit WAV tone redaction validated per sample, joint text and audio finalization | Working **with the alignment problem below** | `tests/test_audio_redaction.py` |

## Defects found during the baseline

1. **The synthetic recordings' word timings were wrong by up to about 1.2 s.**
   - The earlier recordings took word times from the Windows synthesizer's `SpeakProgress` events.
   - An energy analysis of `record_701.wav` shows that the phone number is actually spoken from
     about 15.0 s to 18.8 s. The events placed it at 13.79 s, and placed "my personal phone number
     is" inside a 0.3 s window.
   - The earlier tests passed only because the bleep started early and ran to the end of the
     sound. That over-covered the preceding words.
   - A word in the middle of a line could have been only partly covered.
   - The earlier claim that this alignment was "exact" was wrong.
   - Fix (checkpoint A1/A7): synthesize each word separately and join them, so every boundary is
     exact by construction.
2. **A fresh install breaks semantic retrieval.**
   - `tokenizers` 1.0 removed `Tokenizer.enable_truncation`, which chromadb 1.5.9 calls.
   - The last tested version, 0.23.3, is now pinned in `requirements.txt`. The same fix is on the
     `chore/ai-dev-workflow` branch.
3. **`faster-whisper` 1.2.1 cannot decode files with `av` 19.** It fails with
   `TypeError: open() got an unexpected keyword argument 'metadata_errors'`. The transcription
   service therefore decodes the already-validated WAV itself and passes the samples to the model.

## First speech-recognition measurement

`faster-whisper` 1.2.1 with int8 on CPU (no CUDA device on this machine), on `record_701.wav`
(24.5 s):

| Model | Load | Transcribe | Phone number as transcribed |
|---|---|---|---|
| tiny.en | 1.4 s | 1.9 s | `609-55-0173` (wrong) |
| base.en | 16.4 s (first download) | 4.4 s | `609-5550173` (digits right, grouping wrong) |
| small.en | 37.0 s (first download) | 8.4 s | `609-555-0173` (exact) |

Model choice is benchmarked properly in checkpoint A7.

## Missing features (before this branch)

- No audio validation or ingestion limits; only 16-bit PCM was checked, at redaction time.
- No speech recognition; transcripts were hand-written.
- No detection of spoken numbers. "six oh nine ..." is not detected.
- No alignment-quality assessment: uncertain timestamps could yield precise-looking intervals.
- No reviewer editing of audio intervals and no redaction preview.
- No audio evaluation. The text-only Milestone 6 metrics do not apply to audio.
- No Colab path.

## Proposed changes

Checkpoints A1 to A8, as specified:
- reusable services under `app/audio/` (ingest, transcription, spoken PII, alignment quality,
  pipeline, evaluation);
- audio transcripts entering the existing four-agent workflow through the existing `detect_pii`
  tool;
- review-layer interval editing and preview;
- an optional Colab notebook that calls the same modules.

Progress is tracked in `progress.md`.
