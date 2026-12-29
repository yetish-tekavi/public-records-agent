# Audio redaction: evaluation (Checkpoint A7)

Every number below comes from these runs:
- `python -m app.audio.evaluate run --models small.en base.en tiny.en`, on 2026-12-25 UTC. This was
  a Windows CPU run (8 logical CPUs, int8, no CUDA device). The generated report is
  [evaluation/evaluation.md](evaluation/evaluation.md) and the raw results are
  [evaluation/results.json](evaluation/results.json).
- The recognizer-only check `python -m app.audio.evaluate asr --models small.en`
  ([evaluation/asr_benchmark_small.en_cpu.json](evaluation/asr_benchmark_small.en_cpu.json)). It
  reproduced the full run's WER and timing statistics exactly.

No number is estimated, and none is taken from the text-only evaluation.

## Dataset

`data/audio_eval/` holds 10 synthetic calls (`cases.json` → `manifest.json` + `recordings/`).
- Each was rendered word by word with Windows System.Speech, so every word's interval, and every
  sensitive item's interval, is **exact**.
- People, numbers and places are fictional. Phone numbers use the 555-01xx fiction range, and the
  IP address is from the RFC 5737 documentation range.
- Rebuilding is deterministic: `python -m app.audio.evaluate build`, on Windows.

| Case | Condition | Sensitive items (expected action) |
|---|---|---|
| clear_phone | clearly spoken phone number | 1 phone (REDACT) |
| slow_digits | digits spoken slowly, one at a time | 1 phone (REDACT) |
| multiple_pii | number said twice, plus a name | 2 phone (REDACT), 1 name (HUMAN_REVIEW_REQUIRED) |
| background_noise | white noise at 8 dB SNR | 1 phone (REDACT) |
| long_pauses | 3–4× pauses | 1 phone (REDACT) |
| false_positive | work order, ticket and count numbers | none |
| poor_transcription | fast speech at 2 dB SNR | 1 phone (REDACT) |
| missing_policy_evidence | IP address (the corpus has no policy basis) | 1 IP (HUMAN_REVIEW_REQUIRED) |
| inaccurate_timestamps | recognizer timestamps shifted 0.6 s late after transcription (simulated) | 1 phone (REDACT) |
| stereo | dispatcher on the left channel, caller on the right | 1 phone (REDACT) |

## Method

Each recording goes through the real pipeline:
1. faster-whisper transcription;
2. alignment and artifacts;
3. verified import;
4. the four-agent workflow, with real Presidio, real hybrid retrieval and the real QA/ToT rules;
5. a review session;
6. a **simulated reviewer**, who approves every REDACT recommendation and rejects everything
   else;
7. the rendered muted recording, from the in-memory preview.

Because the reviewer adds nothing, these numbers describe the system *before* any human judgement.

Each sensitive item gets one of four outcomes:
- **muted**: fully covered;
- **finalization blocked for reviewer**: uncertain or missing timings, or an unreliable
  transcript; nothing can be exported until a person acts;
- **escalated to reviewer**: the recommendation is HUMAN_REVIEW_REQUIRED;
- **SILENT MISS**: not muted, not blocked and not escalated. This is the failure that matters.

## Results

| Model | WER | PII precision / recall | Silent misses | Muted / blocked / escalated | Excess muted | Escalation correct | Citations valid | Expected provision cited | RTF (CPU int8) |
|---|---|---|---|---|---|---|---|---|---|
| **small.en** | 0.109 | 1.000 / 0.909 | **0** | 4 / 4 / 3 | 4.39 s (3.6% of non-sensitive audio) | 9/10 | 35/35 | 8/8 | 0.31 |
| base.en | 0.112 | 1.000 / 0.818 | 0 | 4 / 3 / 4 | 4.28 s (3.5%) | 7/9 | 25/25 | 7/7 | 0.11 |
| tiny.en | 0.163 | 0.714 / 0.455 | **5** | 1 / 3 / 2 | 0.79 s (0.6%) | 5/5 | 15/15 | 3/3 | 0.12 |

Results that hold for all three models:
- **The muted output passed verification on every case.** Every muted frame is exactly 0 on every
  channel, stereo included, and every other sample is unchanged.
- **No unsupported redactions.** No non-sensitive span received a REDACT recommendation.
- **Secondary transcription.** The redacted audio was re-transcribed as a leak signal, not as
  proof. For small.en a sensitive value was heard again only in cases where the item was
  deliberately left unmuted (blocked or escalated). For base.en, one muted occurrence in
  `multiple_pii` *appears* to leak; that is because the check works by value and the other
  occurrence of the same number was blocked.

### small.en, case by case

| Case | What happened |
|---|---|
| clear_phone | Transcribed exactly. Presidio scored the number **0.40**: the call says "reach me at", with no "phone" context word. Below the 0.6 rule, existing QA calls that AMBIGUOUS, so ToT ran and **escalated to the reviewer**. This is conservative, and it is the existing text behaviour, unchanged |
| slow_digits | Transcribed as "eight five six …". Found only by the new spoken-digit rule (A4), recommended REDACT, but word "eight" had probability 0.41, so the span is **UNCERTAIN → blocked** until the reviewer sets the interval |
| multiple_pii | Both occurrences of the number **muted**. The name escalated (privacy judgement) |
| background_noise | **Muted** |
| long_pauses | **Muted**. WER 0.19 (filler words), but the number was exact |
| false_positive | No findings; nothing muted |
| poor_transcription | WER 0.86; the number was not recognised at all. Before the A7 fix this was a **silent miss**. Now 67% of words are below probability 0.5, so the **whole transcript is flagged** and export is blocked until a person listens |
| missing_policy_evidence | IP address detected; no policy basis was retrieved → **HUMAN_REVIEW_REQUIRED** |
| inaccurate_timestamps | Blocked as UNCERTAIN, but because of low recognizer probability (0.30 on "732"), not because of the shift. Its timestamp-only coverage is 0.88: had the span looked GOOD, 12% of the number would have stayed audible (see limitations) |
| stereo | The number was split across two recognizer segments ("five five one five / five five zero…"). The spoken-digit rule joined it into one finding, which was **UNCERTAIN → blocked** |

### Timestamp accuracy and the padding decision

The comparison covers 172 words that small.en recognised exactly, measured against the exact
ground truth.

| | median | p95 | max |
|---|---|---|---|
| Start error (absolute) | 0.169 s | 0.679 s | 0.884 s |
| End error (absolute) | 0.102 s | 0.279 s | 0.484 s |
| Padding needed at the start, so the word is not clipped | 0.000 s | 0.010 s | 0.202 s |
| Padding needed at the end | 0.099 s | 0.279 s | 0.484 s |

The recognizer tends to place a word's start too early, which is harmless because it only adds
muting, and its end too early as well, which would clip the word.

**Decision:** recognizer padding was raised from 0.25 s, the provisional A4 value, to **0.5 s per
side**.
- 0.25 s would have clipped the end of 5% of words (p95 0.28 s).
- 0.5 s covers the largest measured end error (0.48 s).
- With 0.5 s, every unshifted PII interval had a timestamp-only coverage of 1.0. The cost is
  3.6% of non-sensitive audio muted.
- **Caveat:** the value was chosen on the same 10 recordings, so it is not independently
  validated.

base.en had a word placed 2.4 s off, which would defeat any reasonable padding. That case was
blocked, and it is one reason base.en is not the default.

### Unreliable-transcript threshold

The share of words below probability 0.5:
- poor_transcription: **0.67**;
- every other case: 0.00 to 0.13.

The threshold, 25%, sits between the two. It is also tuned on this set.

### Model choice and WhisperX

- **small.en is the default.**
  - It is the only model with zero silent misses, the best recall, and correct transcription of
    every clearly spoken number.
  - It is about 3× slower than base.en on CPU (RTF 0.31 vs 0.11), but still faster than real
    time. A Colab T4 is much faster; see "GPU run" below.
- **tiny.en is unsafe here.** It silently missed 5 phone numbers by mis-transcribing them.
- **WhisperX is not added.**
  - With 0.5 s padding, faster-whisper's own word timestamps covered every unshifted PII interval
    in full.
  - Unreliable timings are caught by the per-word probability and duration checks, and fall back
    to a reviewer.
  - Forced alignment (wav2vec2) would add PyTorch and a second model for a gain this data does not
    show.
  - **Revisit on real recordings,** where timing errors may be larger.

## GPU run (Colab, 2026-12-29)

`small.en`, float16, on a Tesla T4, at commit `6257daa`. Evidence:
[evidence/colab_gpu_20261229/](evidence/colab_gpu_20261229/). Only recognition ran on the GPU. The
transcripts were then replayed locally through import, the four-agent workflow and the simulated
reviewer (`pipeline_replay.json`), without the secondary transcription check.

| Same 10 recordings | CPU int8 | GPU float16 |
|---|---|---|
| Transcription time for 165.8 s of audio (recognizer-only benchmark) | 47.33 s | 2.25 s |
| Real-time factor | 0.285 | 0.014 |
| WER (pooled) | 0.109 | 0.119 |
| Sensitive values heard exactly | 10/11 | 9/11 |
| Word end error, p95 / max | 0.279 / 0.484 s | 0.287 / 0.484 s |

The first pass over all 12 recordings (226.1 s), which includes GPU warm-up, took 6.92 s (real-time
factor 0.031). The model loaded in 6.1 s.

**GPU and CPU transcripts are not identical, and the difference exposed a silent miss.** The GPU
wrote the IP address in `missing_policy_evidence` as "two zero three point zero point one one three
point four five"; the CPU wrote `203.0.113.45`. Presidio does not recognise the spoken form, and the
spoken-digit rule covered only phone numbers, so nothing was detected, flagged or blocked.

**Fix:** `app/audio/spoken.py` now reports four or more number groups joined by "point" or "dot" as an
`IP_ADDRESS`, and the repeated-value check uses the same rule.

| GPU transcripts through the pipeline | Before the fix | After the fix |
|---|---|---|
| Silent misses | **1** | 0 |
| Muted / blocked / escalated | 3 / 5 / 2 | 3 / 5 / 3 |
| PII false positives | 0 | 0 |

One occurrence in `multiple_pii` that was muted on CPU is blocked on GPU, because its recognizer
probability was 0.49, just under the 0.5 limit.

The updated notebook was then re-run from merged `main` (`386d600`) on a T4. Transcripts, WER and timing
errors were the same; the recognizer-only benchmark took 2.29 s (real-time factor 0.014). Evidence:
[evidence/colab_gpu_20261229_main/](evidence/colab_gpu_20261229_main/).

## Limitations of this evaluation

- **Ten synthetic recordings from one TTS engine.** This is not evidence about real callers,
  accents, telephone audio or overlapping speech. Both thresholds were set on this data.
- **The simulated reviewer approves recommendations and nothing more.** Real reviewers would
  resolve the blocked and escalated items, so coverage after review is not measured.
- **A uniform timestamp shift is not detectable.** The checks look at word probability and
  duration, and a shift keeps both plausible. In the shifted case the item was blocked only
  because of a coincidental low probability. Defences are the padding and a reviewer listening to
  the preview. A future check could look for speech energy at mute boundaries.
- **Other values spoken in words can still be missed.** The spoken rules cover phone numbers and IP
  addresses only. Social Security, account and similar numbers read out as words are not covered.
- **Per-case latency is a single measurement,** on one CPU with other processes running.
- **The GPU figures come from two Colab sessions on the same recordings.** The spoken IP rule was written after seeing that
  run's miss, so its result on the same recording is a regression check, not independent validation.
