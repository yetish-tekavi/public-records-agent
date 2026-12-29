# Audio redaction: progress

Statuses:
- **PASS**: implemented, with tests run and passing.
- **FAIL**: tests ran and failed.
- **BLOCKED**: needs something outside this environment.
- **NOT TESTED**: implemented but not executed.

No status is based on reading the code alone.

| Checkpoint | Status | Evidence |
|---|---|---|
| Baseline | PASS | 336 passed, 0 failed (`evidence/baseline_pytest.txt`); see `baseline.md` |
| A1 Audio ingestion | PASS | `tests/test_audio_ingest.py`: 8 passed. `tests/test_audio_redaction.py`: 22 passed on the regenerated recordings |
| A2 Transcription | PASS | `tests/test_audio_transcription.py`: 8 passed, 7 with a mocked backend and 1 real `small.en` CPU run on `record_701.wav` |
| A3 Colab integration | PASS (CPU and GPU) | Every notebook cell was executed locally on CPU (`evidence/notebook_local_cpu_run.txt`): transcription, artifacts, resume after restart, and import back. `tests/test_audio_pipeline.py`: 8 passed. `tests/test_audio_notebook.py`: 3 passed. **Colab T4 run on 2026-12-29:** `evidence/colab_gpu_20261229/`; see "GPU follow-up" |
| A4 Spoken PII and alignment | PASS | `tests/test_audio_spoken.py`: 24 passed. Full suite: 387 passed, 0 failed |
| A5 Four-agent integration | PASS | `tests/test_audio_agents.py`: 4 passed. Full suite: 391 passed, 0 failed. Real end-to-end CPU run: `evidence/a5_end_to_end_cpu_run.txt` |
| A6 Human review and muting | PASS | `tests/test_audio_redaction.py`: 23 passed, including 2 Streamlit `AppTest` runs of the real app. Full suite: 392 passed, 0 failed |
| A7 Audio QA and evaluation | PASS | 3-model run on 10 cases (`evaluation/results.json`, `evaluation/evaluation.md`, narrative `evaluation.md`). `tests/test_audio_evaluate.py`: 23 passed. Full suite: 417 passed, 0 failed. Notebook re-executed locally: `evidence/notebook_local_cpu_run_a7.txt`. GPU: recognizer measured on a T4 and transcripts replayed through the pipeline; see "GPU follow-up" |
| A8 Regression and pull request | PASS (regression, docs). PR #1 was merged on 2026-12-28, as a regular PR rather than a draft | `evidence/a8_regression.txt`: 417 passed, 0 failed, 0 skipped, by area; audio suite without extras 101 passed, 2 skipped; text evaluation identical to committed results on all 44 runs. No CI ran on the PR |

## A1: Audio ingestion

- **`app/audio/ingest.py`** validates uncompressed 16-bit PCM WAV, mono or stereo:
  - configurable size, duration, sample-rate and channel limits (`AudioLimits`);
  - integrity checks that give stable error codes (`NOT_WAV`, `CORRUPT`, `TRUNCATED`,
    `UNSUPPORTED_*`, `TOO_*`, `NOT_A_FILE`, `EXISTS`, `COPY_MISMATCH`);
  - a SHA-256 hash of the source.
- `store_original` copies the file, verifies the copy by hash, marks it read-only, and refuses to
  overwrite different content.
- `working_directory()` removes its scratch folder even after an error, including read-only files.
- **Other formats (MP3, M4A and so on) are refused, not converted.** Conversion would need an
  external decoder whose output we cannot verify, and redaction must operate on the samples the
  reviewer heard.
- `decode_for_asr` makes a mono 16 kHz float copy, used for recognition only.
- **Synthetic recording generator corrected (`app/audio/synth.py`).**
  - It now synthesizes each word separately, so word boundaries are exact by construction.
  - Check: in both committed recordings, the largest sample outside the aligned word ranges is
    **0**, meaning every sound lies inside a word range.
  - The earlier progress-event timings were off by up to about 1.2 s (see `baseline.md`).
  - The generator also adds speech-rate, pause-scale, deterministic-noise and stereo options for A7.

## A2: Transcription

- **`app/audio/transcription.py`** provides:
  - a `Transcriber` interface;
  - `FasterWhisperTranscriber`, with explicit model, language, device, compute type, beam size,
    VAD and word-timestamp settings, recorded in the `ModelInfo` metadata alongside version, Python
    and CUDA device count;
  - the JSON schema `pra-transcription/1`: segments, words with start and end times, the source
    SHA-256, and measured timings.
- **Stored values come only from the model.** Word `probability` and segment `avg_logprob` /
  `no_speech_prob` are as the model reported them, or `None`. Nothing is called a confidence and
  nothing is filled in.
- **Edge cases:**
  - empty speech gives an empty transcript with a warning;
  - a segment with no word timestamps is flagged;
  - backend failures raise `TranscriptionError` and never return a partial transcript;
  - invalid audio is rejected before the model runs.
- **Decoding:** the WAV is decoded by `app.audio.ingest.decode_for_asr`, because `av` 19 is
  incompatible with faster-whisper 1.2.1's own decoder.
- **Acceptance (real run):** `small.en` (int8, CPU) transcribes `record_701.wav` with
  `609-555-0173` exact, and the number's word timestamps overlap the true interval within the
  test's 1.5 s edge tolerance. Exact timing errors are measured in A7.
- **Dependencies:** optional, in `requirements-audio.txt`. Real-model tests are marked `asr_model`
  and skip when faster-whisper or the cached model is absent; they never download.

## A3: Google Colab integration

- **`app/audio/pipeline.py`** (used by the notebook and the command line):
  - `process_recording` writes `transcription.json`, `alignment.json`, `record.txt` and a manifest
    of SHA-256 hashes.
  - It is resumable: a finished transcription for the same audio hash is reused.
  - It refuses non-synthetic input.
  - Words without usable timestamps are listed in `unaligned`, never guessed.
- **`import_artifacts`** brings Colab results back into the application. It:
  - verifies every hash;
  - verifies that the transcription came from the exact local recording;
  - re-derives the alignment with the local code, which must match byte for byte;
  - stores a read-only copy of the audio;
  - adds the record and a synthetic request to `outputs/audio_dataset`, which the app opens
    without needing ground truth (`load_request_record_pairs`).
- **`notebooks/audio_redaction_colab.ipynb`** holds no business logic. Its cells cover the
  environment and GPU check, the repository (cloned on the correct branch in Colab), pinned
  installs, model loading, input selection with an optional upload, resumable processing,
  benchmark and metadata, and a zip download. It also has instructions for returning the
  artifacts.
- **Local CPU execution, recorded:** `small.en` int8 transcribed 60.3 s of audio in 19.6 s (real-time
  factor 0.33) after a 3.9 s load from cache. A second run reused both transcriptions, and the import
  succeeded.
- **GPU: done on 2026-12-29** (see "GPU follow-up"). The original instructions were: there is no CUDA device here, and Colab requires a signed-in
  browser session.
  1. Open
     `https://colab.research.google.com/github/yetish-tekavi/public-records-agent/blob/feature/audio-redaction-colab/notebooks/audio_redaction_colab.ipynb`
     (this works once the branch is pushed).
  2. Choose Runtime → Change runtime type → T4 GPU, then Run all.
  3. Expected output: `pra_audio_artifacts_<time>.zip` containing `artifacts/TEST-8NN/{transcription,alignment,manifest}.json`,
     `record.txt`, `run_metadata.json` (showing the GPU name) and `benchmark.json` (showing
     `"device": "cuda"`).
  4. Send back `benchmark.json` and `run_metadata.json`.
- **WhisperX was not installed.** It would add PyTorch and wav2vec2 alignment models, which are
  large. A7 measures faster-whisper's boundary error against exact ground truth to decide whether
  WhisperX is needed.

## A4: Spoken PII and timestamp alignment

- **Detection reuses the existing detector.** `app/audio/spoken.py` adds one deterministic rule for
  machine transcripts, which write numbers inconsistently (`609-555-0173`, `609-5550173`,
  `six oh nine five five five ...`).
  - Runs of 10 digits (or 11 starting with 1) become `PHONE_NUMBER` with rule score 0.6.
  - Runs of exactly 7 digits get rule score 0.45. That is below the policy minimum, so a human must
    confirm them.
  - Spans already found by Presidio are left alone. Scores are fixed rule scores, not probabilities.
  - It is wired into the Record Analysis Agent in A5.
- **Repeated PII:** `unplanned_repeats` finds any other place that spells the same digits as a span
  being redacted, in any written form. Each one blocks finalization until it is in the plan too.
- **Alignment quality (`assess_span`).** Every planned span is rated:
  - `GOOD`: all words have timestamps.
  - `UNCERTAIN`: for recognizer timestamps only, when a word's recognizer probability is below 0.5,
    or its duration is implausible (over 0.5 s + 0.6 s per spoken character, or under 0.03 s).
  - `MISSING`: a word has no usable timestamp, or part of the span is not covered by any word.
- **No precise-looking guesses.** `UNCERTAIN` and `MISSING` spans produce **no** mute interval and
  block finalization with an explicit reason, until a reviewer sets the interval with
  `set_audio_interval`.
  - That call needs a reviewer, a reason, a known finding or reviewer-redaction id, and
    0 ≤ start < end ≤ duration.
  - It is stored as an append-only, hash-chained `AUDIO_INTERVAL_SET` event that also records the
    computed proposal.
  - A reviewer interval is used exactly as given, with no padding added.
- **Padding.** Exact synthetic timings get 0.05 s on each side. Recognizer timings get 0.25 s,
  provisional until A7 measures the actual boundary error.
- **Merging:** overlapping intervals are merged before rendering. Every channel is replaced.
- **Per-finding view (`ReviewSession.audio_findings`).** Each finding or reviewer redaction shows:
  - finding id and category;
  - transcript character span and text;
  - computed and effective interval, and where the interval came from;
  - alignment quality and reasons;
  - source transcription (its SHA-256, or the aligner for exact timings);
  - policy evidence citations;
  - review status.
- **Preview:** `preview_audio()` renders the redacted recording in memory only, with nothing written
  or logged.
- **Tests (24):**
  - spoken-number normalization in five written forms;
  - repeated PII in a different form;
  - low-probability (simulated noisy) and implausible-duration words;
  - words missing timestamps, both from fake recognizer output and from removed alignment words;
  - blocked finalization for `UNCERTAIN` and `MISSING`;
  - a reviewer interval resolving the block, with exact sample checks on the rendered output;
  - interval bounds and input validation;
  - overlapping intervals merged and muted on both stereo channels;
  - the acceptance check over records 701 and 702: every approved finding is bounded or flagged.
- **Not yet tested here:** noise on real recognizer output. A7 measures that on rendered noisy audio.

## A5: Four-agent integration

- **No new agent and no new workflow node.** Recognizer transcripts are ordinary records of type
  `audio_transcript`. They pass through the same LangGraph graph: Orchestrator, then Record
  Analysis, Policy Research, evidence merge, Compliance & QA, the evidence decision, and finally
  ToT or the standard path.
- **The one change is in the `detect_pii` tool (`ToolService`).** For `audio_transcript` records it
  adds the deterministic spoken-digit rule from A4 after the existing detector. The result's
  `detector` field names both.
  - Free text and all other record types are unchanged. A test asserts that `detect_pii` returns
    exactly what the detector returns, for every Milestone 4 and `call_transcript` record.
  - The MCP tool description says so. Because the MCP server wraps the same `ToolService`, the rule
    also applies over MCP.
  - The agents themselves remain rule-based, as before; no LLM was added.
- **Policy decides, not the speech model.**
  - With retrieved evidence, the recommendation cites the retrieved exemption 20 text, and still
    requires human approval.
  - With no retrieved evidence, the workflow makes its one targeted retry, then returns
    `HUMAN_REVIEW_REQUIRED` with no citations (test
    `test_spoken_pii_without_policy_evidence_goes_to_a_human`).
- **ToT stays selective.** It ran only when QA reported AMBIGUOUS or CONFLICTING evidence, which
  happened in none of the audio cases.
- **The audio is linked to the review.** The review session attaches the imported recording and its
  recognizer alignment. Each finding shows alignment quality and its interval, finalization stays
  blocked until a human decides, and after approval both the text and audio derivatives are
  written.
- **Real end-to-end run on CPU, recorded** (`evidence/a5_end_to_end_cpu_run.txt`):
  - `small.en` int8 transcribed `record_701.wav` in 13.8 s.
  - The recording was imported.
  - Real Presidio found `609-555-0173` (score 0.75).
  - Real hybrid retrieval and the four agents recommended REDACT, citing OPRA exemption 20, in
    1.8 s. QA was CLEAR and ToT did not run.
  - The proposed interval, 20.49–24.95 s, quality GOOD, covers the exact spoken range of
    20.94–24.85 s.
  - Finalization was blocked pending review.
- **Limitation:** the recognizer does not output speaker labels, so imported transcripts have no
  `Dispatcher:` / `Caller:` prefixes. Diarization was out of scope.

## A6: Human review and muting

- **Muting replaces the bleep tone as the default.** The derivative recording has planned intervals
  set to zero on **every channel**.
  - Overlapping intervals are merged and bounds are validated, with sample-level checks before
    anything is written.
  - The tone mode is still available in `app.audio.redact_audio`.
  - The original recording is never modified. Its hash is checked at finalization, and a test
    compares bytes before and after.
- **Streamlit (`app/review_app.py`): the new "Audio review" section shows:**
  - the original recording player (existing);
  - the transcript with PII highlighted (existing), plus a **timestamped transcript** that gives
    each line's spoken time range and lists any words without timestamps;
  - a **proposed mute intervals** table with, for each finding: alignment quality, computed
    interval, the interval that will actually be muted, its source (alignment or reviewer), review
    status, uncertainty reasons and the number of policy evidence items;
  - the policy citations, which stay in each finding card as before;
  - unresolved audio problems, such as an uncertain or missing span or an unplanned repeat, each
    flagged with ⚠️;
  - a **"Set or correct a mute interval"** form, which needs a reviewer name and a reason and calls
    `set_audio_interval`;
  - **Preview redacted audio**, rendered in memory only and labelled *not authorized and not
    saved*. A test checks that it writes no file and logs no event. The preview is discarded after
    any later action.
- **Existing actions are unchanged:** approve, reject, modify, request policy re-evaluation, and
  explicit authorization at finalization. Finalization still requires every finding to be decided,
  every escalation acknowledged, the authorization box ticked, and no audio blockers.
- **Imported recordings:** the sidebar now lists any dataset without ground truth, through
  `load_request_record_pairs`. "Imported recordings (audio pipeline)" appears once
  `outputs/audio_dataset` exists.
- **Audit:** the JSON report gains an `audio_review` section with:
  - alignment provenance (aligner, exact or not, padding, source transcription hash, words without
    timestamps);
  - every finding's audio view;
  - every reviewer-set interval with its reviewer, reason, the proposal it replaced, sequence
    number and time;
  - the final plan and anything unresolved.

  The `AUDIO_INTERVAL_SET` events are also part of the hash chain.
- **Tests:**
  - The existing UI test now expects "muted on every channel".
  - The finalization test checks that the muted samples are exactly 0, and checks the audit
    section.
  - A new `AppTest` covers: a degraded alignment shown as *missing* with no interval; the preview
    writing nothing; setting an interval through the form; that interval appearing as
    reviewer-sourced; and finalization still blocked.

## A7: Audio QA and evaluation

- **Dataset (`data/audio_eval/`):** 10 synthetic calls covering every required condition:
  clearly spoken number, slow digits, multiple occurrences, noise, long pauses, false positives,
  poor transcription, missing policy evidence, inaccurate timestamps (simulated) and stereo.
  - The manifest holds exact ground-truth intervals, because each word was synthesized separately.
  - The rebuild is verified deterministic: same manifest, same audio hashes.
- **Evaluator (`app/audio/evaluate.py`).** It runs the full pipeline with the real components and
  measures:
  - WER;
  - PII precision and recall;
  - word and span timestamp error;
  - redaction coverage and excess muting;
  - citation validity and whether the expected provision is cited;
  - escalation correctness;
  - finalization blockers;
  - sample-level verification on every channel;
  - a secondary re-transcription of the redacted audio;
  - latency and runtime.

  `asr` is a recognizer-only benchmark that the Colab notebook also runs (new cell `8b`).
- **Results (small.en, CPU):**
  - WER 0.109; PII precision 1.000, recall 0.909.
  - **0 silent misses.** 4 items muted, 4 blocked for the reviewer, 3 escalated.
  - 35/35 citations valid; escalation correct 9/10, and the one miss is a conservative escalation.
  - Rendered output verified on every case.
  - tiny.en silently missed 5 numbers; base.en was faster but had a 2.4 s timing outlier.
  - Details are in `evaluation.md`.
- **Fixes made because of the evaluation:**
  1. **Recognizer padding raised from 0.25 s to 0.5 s.** Measured word-end error was p95 0.28 s,
     max 0.48 s.
  2. **New whole-transcript reliability check.** The poor-transcription case was a **silent miss**
     in the first run (the number was never recognised).
     - A transcript with more than 25% of words below probability 0.5 now blocks finalization
       until a reviewer listens and confirms, with a note (`AUDIO_TRANSCRIPT_CONFIRMED`).
     - The UI has a confirmation control.
     - Two new tests cover it.
  - Both thresholds were set on this data; this is stated as a limitation.
- **WhisperX not added.** With 0.5 s padding, faster-whisper's word timestamps covered every
  unshifted PII interval in full. The reasoning is in `evaluation.md`.
- **Known gap:** a uniform timestamp shift is not detected by the quality checks. It is documented,
  with a possible boundary-energy check for the future.

## A8: Regression and pull request

- **Regression by area** (`evidence/a8_regression.txt`; the counts add up to the full suite):

  | Area | Result |
  |---|---|
  | Audio (new) | 103 passed |
  | Text redaction | 27 passed |
  | MCP and tool service | 22 passed |
  | Policy retrieval | 79 passed |
  | Multi-agent orchestration | 43 passed |
  | ToT | 21 passed |
  | Safety and authorization | 63 passed |
  | Other | 59 passed |
  | **Full suite** | **417 passed, 0 failed, 0 skipped** |

- **Without the optional audio extras:** with faster-whisper, ctranslate2 and av blocked, which
  simulates a CI install without them, the audio tests give 101 passed and 2 skipped (the
  real-model tests).
- **Text behaviour is unchanged.** `python -m app.evaluation.run --tag a8check` reproduced the
  committed Milestone 6 metrics and all 44 run records exactly, apart from timing fields:
  precision 1.000, recall 0.895, end-to-end 22/22, safety 16/16, ToT activation 7/0/0/14. The
  temporary output files were deleted afterwards.
- **Not executed:**
  - the Colab GPU run, which needs the user;
  - GitHub Actions CI on this branch: `main` has no CI workflow, and the setup branch
    `chore/ai-dev-workflow` is not merged.
- **Line endings:** four existing files (`app/mcp_server.py`, `app/review/report.py`,
  `app/review/session.py`, `app/review_app.py`) had been committed with CRLF on this branch, which
  turned their diffs into whole-file rewrites. They were converted back to LF to match `main`, so
  the PR diff shows only real changes.
- **Documentation:**
  - `README.md`: capability table, architecture note, audio section, test count, data table,
    layout and limitations;
  - `docs/audio_redaction/README.md`: pipeline, safety rules, run and Colab steps, limitations;
  - `requirements-audio.txt`: no longer claims GPU verification.
- **Draft PR: blocked at the time; PR #1 has since been merged.** The `gh` CLI is not installed and there is no GitHub token here. The
  branch is pushed; open the draft PR from
  `https://github.com/yetish-tekavi/public-records-agent/compare/main...feature/audio-redaction-colab?expand=1`
  using the prepared description.

## GPU follow-up (2026-12-29)

- **Colab GPU run completed by the user:** Tesla T4, `small.en` float16, all 12 recordings, commit
  `6257daa`. Evidence is in `evidence/colab_gpu_20261229/`; the comparison with CPU is in
  `evaluation.md`.
- **All 12 artifact folders were accepted by `import_artifacts`** on the local machine (hashes, source
  audio and re-derived alignment all matched).
- **Notebook failure found and fixed.** Step 7 first failed with `libcublas.so.12 is not found`, because
  Colab no longer includes the CUDA 12 libraries. The run succeeded with an extra cell that installs and
  loads them; step 4 now does this.
- **Updated notebook verified on Colab (PASS):** re-run from merged `main` (`386d600`) on a T4. All 12
  recordings were transcribed afresh (226.1 s of audio in 5.56 s), with the same transcripts as the first
  run. All 12 were accepted by `import_artifacts`, and replaying them gave 0 silent misses and 0 false
  positives. Evidence: `evidence/colab_gpu_20261229_main/`.
- **Silent miss found and fixed.** The GPU transcript spelled an IP address in words and nothing detected
  it. `app/audio/spoken.py` now covers that form, and replaying the GPU transcripts gives 0 silent misses.
- The notebook now clones `main`, since the feature branch is merged.
- **Full suite after these changes:** 425 passed, 0 failed (run as four parallel shards).
