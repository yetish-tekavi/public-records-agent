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
