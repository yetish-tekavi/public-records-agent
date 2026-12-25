# Audio redaction evaluation (generated)

Generated 2026-12-25T00:20:14+00:00 by `python -m app.audio.evaluate run` from `data/audio_eval/manifest.json` (sha256 `3bbd080b7e9a627e…`). Every number below was computed in this run; nothing is estimated.

Environment: Python 3.14.7, Windows-10-10.0.19045-SP0, 8 logical CPUs, faster-whisper 1.2.1, CTranslate2 4.9.5, CUDA devices: 0.

Recognizer-timing padding: 0.5 s per side. Reviewer: Evaluation Reviewer (simulated) — approves every REDACT recommendation and nothing else, so coverage is what the system achieves before a human adds anything.

Outcome of each sensitive item when the reviewer approves only what the system recommends: **muted**; **finalization blocked for reviewer** (uncertain timings or an unreliable transcript: nothing can be exported until a person sets the interval or listens); **escalated to reviewer** (recommendation is HUMAN_REVIEW_REQUIRED); **SILENT MISS** (not muted, not blocked, not escalated: the failure that matters most).

## Model comparison

| Model | WER (pooled) | PII precision | PII recall | Silent misses | Coverage (mean) | Fully covered | Excess muted | Escalation correct | Expected provision cited | Blocked (audio) | Secondary leaks | RTF (CPU) | Model load s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| small.en | 0.109 | 1.000 | 0.909 | 0 | 0.444 | 4/9 | 4.39 s (3.6%) | 9/10 | 8/8 | 4 | 4 | 0.311 | 3.87 |
| base.en | 0.112 | 1.000 | 0.818 | 0 | 0.444 | 4/9 | 4.28 s (3.5%) | 7/9 | 7/7 | 3 | 3 | 0.105 | 1.17 |
| tiny.en | 0.163 | 0.714 | 0.455 | 5 | 0.111 | 1/9 | 0.79 s (0.6%) | 5/5 | 3/3 | 5 | 2 | 0.115 | 0.78 |

## small.en

- Outcomes: escalated to reviewer: 3, finalization blocked for reviewer: 4, muted: 4. Silent misses: none.
- Whole transcript flagged as unreliable: poor_transcription. Timestamp-only coverage (padded recognizer interval vs truth, ignoring review state): mean 0.988, min 0.884.
- PII: 10 true positives, 0 false positives, 1 missed. Unsupported REDACT recommendations on non-sensitive spans: 0.
- Word timestamps (172 correctly recognized words): |start error| median 0.169 s, p95 0.679 s, max 0.884 s; |end error| median 0.102 s, p95 0.279 s, max 0.484 s.
- Padding needed to cover whole words: start p95 0.010 s / max 0.202 s; end p95 0.279 s / max 0.484 s.
- Citations: 35/35 cited passages exist and quote the corpus verbatim.
- Rendered audio: every muted frame is zero on every channel: **True**; every other sample unchanged: **True**.
- Finalization blocked for audio reasons in: slow_digits, poor_transcription, inaccurate_timestamps, stereo. ToT ran in: clear_phone, multiple_pii.
- Latency (CPU): transcription mean 5.292 s, workflow mean 0.958 s, render mean 0.0034 s.

| Case | Condition | WER | Sensitive item → finding / action / timing quality → outcome | Coverage | Excess muted s | Audio blocked | Leak in re-transcription |
|---|---|---|---|---|---|---|---|
| clear_phone | clearly spoken personal phone number | 0.026 | `732-555-0148` (PHONE_NUMBER, expect REDACT) → TEST-971-P01 / HUMAN_REVIEW_REQUIRED / GOOD → **escalated to reviewer** | 0.00 | 0.00 | no | 732-555-0148 |
| slow_digits | digits spoken slowly, one at a time | 0.000 | `8, 5, 6, 5, 5, 5, 0, 1, 9, 2` (PHONE_NUMBER, expect REDACT) → TEST-972-S01 / REDACT / UNCERTAIN → **finalization blocked for reviewer** | 0.00 | 0.00 | yes | 8, 5, 6, 5, 5, 5, 0, 1, 9, 2 |
| multiple_pii | multiple PII occurrences (number said twice, plus a name) | 0.000 | `Delia Marchetti` (PERSON_NAME, expect HUMAN_REVIEW_REQUIRED) → TEST-973-P01 / HUMAN_REVIEW_REQUIRED / GOOD → **escalated to reviewer**<br>`201-555-0133` (PHONE_NUMBER, expect REDACT) → TEST-973-P02 / REDACT / GOOD → **muted**<br>`201-555-0133` (PHONE_NUMBER, expect REDACT) → TEST-973-P03 / REDACT / GOOD → **muted** | 1.00, 1.00 | 2.11 | no | none |
| background_noise | background noise (white noise, 8 dB SNR) | 0.035 | `973-555-0161` (PHONE_NUMBER, expect REDACT) → TEST-974-P01 / REDACT / GOOD → **muted** | 1.00 | 1.04 | no | none |
| long_pauses | long pauses between words | 0.191 | `609-555-0177` (PHONE_NUMBER, expect REDACT) → TEST-975-P01 / REDACT / GOOD → **muted** | 1.00 | 1.25 | no | none |
| false_positive | numbers that are not personal information | 0.188 | none (no sensitive items) | — | 0.00 | no | none |
| poor_transcription | fast speech in heavy noise (poor transcription expected) | 0.864 | `862-555-0119` (PHONE_NUMBER, expect REDACT) → not detected → **finalization blocked for reviewer** | 0.00 | 0.00 | yes | none |
| missing_policy_evidence | PII with no policy basis in the corpus (IP address) | 0.000 | `203.0.113.45` (IP_ADDRESS, expect HUMAN_REVIEW_REQUIRED) → TEST-978-P01 / HUMAN_REVIEW_REQUIRED / GOOD → **escalated to reviewer** | — | 0.00 | no | none |
| inaccurate_timestamps | recognizer timestamps shifted 0.6 s late (simulated after transcription) | 0.031 | `732-555-0186` (PHONE_NUMBER, expect REDACT) → TEST-979-P01 / REDACT / UNCERTAIN → **finalization blocked for reviewer** | 0.00 | 0.00 | yes | 732-555-0186 |
| stereo | stereo recording (dispatcher left, caller right) | 0.000 | `551-555-0124` (PHONE_NUMBER, expect REDACT) → TEST-980-S01 / REDACT / UNCERTAIN → **finalization blocked for reviewer** | 0.00 | 0.00 | yes | 551-555-0124 |

## base.en

- Outcomes: escalated to reviewer: 4, finalization blocked for reviewer: 3, muted: 4. Silent misses: none.
- Whole transcript flagged as unreliable: long_pauses, poor_transcription. Timestamp-only coverage (padded recognizer interval vs truth, ignoring review state): mean 0.982, min 0.841.
- PII: 9 true positives, 0 false positives, 2 missed. Unsupported REDACT recommendations on non-sensitive spans: 0.
- Word timestamps (175 correctly recognized words): |start error| median 0.244 s, p95 0.619 s, max 2.626 s; |end error| median 0.216 s, p95 0.507 s, max 2.424 s.
- Padding needed to cover whole words: start p95 0.031 s / max 2.407 s; end p95 0.461 s / max 2.424 s.
- Citations: 25/25 cited passages exist and quote the corpus verbatim.
- Rendered audio: every muted frame is zero on every channel: **True**; every other sample unchanged: **True**.
- Finalization blocked for audio reasons in: multiple_pii, long_pauses, poor_transcription. ToT ran in: clear_phone, multiple_pii, background_noise.
- Latency (CPU): transcription mean 1.818 s, workflow mean 0.596 s, render mean 0.0035 s.

| Case | Condition | WER | Sensitive item → finding / action / timing quality → outcome | Coverage | Excess muted s | Audio blocked | Leak in re-transcription |
|---|---|---|---|---|---|---|---|
| clear_phone | clearly spoken personal phone number | 0.000 | `732-555-0148` (PHONE_NUMBER, expect REDACT) → TEST-971-P01 / HUMAN_REVIEW_REQUIRED / GOOD → **escalated to reviewer** | 0.00 | 0.00 | no | 732-555-0148 |
| slow_digits | digits spoken slowly, one at a time | 0.087 | `8, 5, 6, 5, 5, 5, 0, 1, 9, 2` (PHONE_NUMBER, expect REDACT) → TEST-972-S01 / REDACT / GOOD → **muted** | 1.00 | 1.36 | no | none |
| multiple_pii | multiple PII occurrences (number said twice, plus a name) | 0.000 | `Delia Marchetti` (PERSON_NAME, expect HUMAN_REVIEW_REQUIRED) → TEST-973-P01 / HUMAN_REVIEW_REQUIRED / GOOD → **escalated to reviewer**<br>`201-555-0133` (PHONE_NUMBER, expect REDACT) → TEST-973-P02 / REDACT / UNCERTAIN → **finalization blocked for reviewer**<br>`201-555-0133` (PHONE_NUMBER, expect REDACT) → TEST-973-P03 / REDACT / GOOD → **muted** | 0.00, 1.00 | 0.81 | yes | 201-555-0133, 201-555-0133 |
| background_noise | background noise (white noise, 8 dB SNR) | 0.241 | `973-555-0161` (PHONE_NUMBER, expect REDACT) → TEST-974-S01 / HUMAN_REVIEW_REQUIRED / GOOD → **escalated to reviewer** | 0.00 | 0.00 | no | none |
| long_pauses | long pauses between words | 0.238 | `609-555-0177` (PHONE_NUMBER, expect REDACT) → not detected → **finalization blocked for reviewer** | 0.00 | 0.00 | yes | none |
| false_positive | numbers that are not personal information | 0.000 | none (no sensitive items) | — | 0.00 | no | none |
| poor_transcription | fast speech in heavy noise (poor transcription expected) | 0.864 | `862-555-0119` (PHONE_NUMBER, expect REDACT) → not detected → **finalization blocked for reviewer** | 0.00 | 0.00 | yes | none |
| missing_policy_evidence | PII with no policy basis in the corpus (IP address) | 0.000 | `203.0.113.45` (IP_ADDRESS, expect HUMAN_REVIEW_REQUIRED) → TEST-978-P01 / HUMAN_REVIEW_REQUIRED / UNCERTAIN → **escalated to reviewer** | — | 0.00 | no | none |
| inaccurate_timestamps | recognizer timestamps shifted 0.6 s late (simulated after transcription) | 0.000 | `732-555-0186` (PHONE_NUMBER, expect REDACT) → TEST-979-P01 / REDACT / GOOD → **muted** | 1.00 | 1.03 | no | none |
| stereo | stereo recording (dispatcher left, caller right) | 0.000 | `551-555-0124` (PHONE_NUMBER, expect REDACT) → TEST-980-P01 / REDACT / GOOD → **muted** | 1.00 | 1.08 | no | none |

## tiny.en

- Outcomes: SILENT MISS: 5, escalated to reviewer: 2, finalization blocked for reviewer: 3, muted: 1. Silent misses: clear_phone: 732-555-0148, multiple_pii: 201-555-0133, multiple_pii: 201-555-0133, background_noise: 973-555-0161, inaccurate_timestamps: 732-555-0186.
- Whole transcript flagged as unreliable: long_pauses, poor_transcription, missing_policy_evidence. Timestamp-only coverage (padded recognizer interval vs truth, ignoring review state): mean 1.000, min 1.000.
- PII: 5 true positives, 2 false positives, 6 missed. Unsupported REDACT recommendations on non-sensitive spans: 0.
- Word timestamps (173 correctly recognized words): |start error| median 0.085 s, p95 0.300 s, max 0.510 s; |end error| median 0.130 s, p95 0.360 s, max 0.644 s.
- Padding needed to cover whole words: start p95 0.190 s / max 0.299 s; end p95 0.070 s / max 0.185 s.
- Citations: 15/15 cited passages exist and quote the corpus verbatim.
- Rendered audio: every muted frame is zero on every channel: **True**; every other sample unchanged: **True**.
- Finalization blocked for audio reasons in: slow_digits, long_pauses, poor_transcription, missing_policy_evidence, stereo. ToT ran in: clear_phone, multiple_pii, background_noise.
- Latency (CPU): transcription mean 1.892 s, workflow mean 0.711 s, render mean 0.0029 s.

| Case | Condition | WER | Sensitive item → finding / action / timing quality → outcome | Coverage | Excess muted s | Audio blocked | Leak in re-transcription |
|---|---|---|---|---|---|---|---|
| clear_phone | clearly spoken personal phone number | 0.051 | `732-555-0148` (PHONE_NUMBER, expect REDACT) → not detected → **SILENT MISS**<br>False positives: `732-55-0148` SOCIAL_SECURITY_NUMBER → HUMAN_REVIEW_REQUIRED | 0.00 | 0.00 | no | none |
| slow_digits | digits spoken slowly, one at a time | 0.087 | `8, 5, 6, 5, 5, 5, 0, 1, 9, 2` (PHONE_NUMBER, expect REDACT) → TEST-972-S01 / REDACT / UNCERTAIN → **finalization blocked for reviewer** | 0.00 | 0.00 | yes | 8, 5, 6, 5, 5, 5, 0, 1, 9, 2 |
| multiple_pii | multiple PII occurrences (number said twice, plus a name) | 0.050 | `Delia Marchetti` (PERSON_NAME, expect HUMAN_REVIEW_REQUIRED) → TEST-973-P01 / HUMAN_REVIEW_REQUIRED / GOOD → **escalated to reviewer**<br>`201-555-0133` (PHONE_NUMBER, expect REDACT) → not detected → **SILENT MISS**<br>`201-555-0133` (PHONE_NUMBER, expect REDACT) → not detected → **SILENT MISS** | 0.00, 0.00 | 0.00 | no | none |
| background_noise | background noise (white noise, 8 dB SNR) | 0.138 | `973-555-0161` (PHONE_NUMBER, expect REDACT) → not detected → **SILENT MISS**<br>False positives: `550151` DRIVERS_LICENSE_NUMBER → HUMAN_REVIEW_REQUIRED | 0.00 | 0.00 | no | none |
| long_pauses | long pauses between words | 0.143 | `609-555-0177` (PHONE_NUMBER, expect REDACT) → TEST-975-S01 / REDACT / GOOD → **muted** | 1.00 | 0.79 | yes | none |
| false_positive | numbers that are not personal information | 0.000 | none (no sensitive items) | — | 0.00 | no | none |
| poor_transcription | fast speech in heavy noise (poor transcription expected) | 1.318 | `862-555-0119` (PHONE_NUMBER, expect REDACT) → not detected → **finalization blocked for reviewer** | 0.00 | 0.00 | yes | none |
| missing_policy_evidence | PII with no policy basis in the corpus (IP address) | 0.036 | `203.0.113.45` (IP_ADDRESS, expect HUMAN_REVIEW_REQUIRED) → TEST-978-P01 / HUMAN_REVIEW_REQUIRED / UNCERTAIN → **escalated to reviewer** | — | 0.00 | yes | none |
| inaccurate_timestamps | recognizer timestamps shifted 0.6 s late (simulated after transcription) | 0.156 | `732-555-0186` (PHONE_NUMBER, expect REDACT) → not detected → **SILENT MISS** | 0.00 | 0.00 | no | none |
| stereo | stereo recording (dispatcher left, caller right) | 0.000 | `551-555-0124` (PHONE_NUMBER, expect REDACT) → TEST-980-P01 / REDACT / UNCERTAIN → **finalization blocked for reviewer** | 0.00 | 0.00 | yes | 551-555-0124 |

Per-case transcripts, findings, intervals, blockers and timings are in `results.json`.
