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
