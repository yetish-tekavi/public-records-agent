"""Audio redaction evaluation (Checkpoint A7).

    python -m app.audio.evaluate build                 # render data/audio_eval/cases.json -> recordings + manifest (Windows)
    python -m app.audio.evaluate run --models small.en base.en tiny.en

``build`` renders each case word by word (``app.audio.synth``), so every word's interval is known exactly,
and writes ``data/audio_eval/manifest.json`` with the reference transcript, every word's exact interval, and
the exact interval of every sensitive item.

``run`` evaluates the full pipeline on each recording, with the real components:
transcription (faster-whisper) -> alignment -> import -> the four-agent workflow with real Presidio
and hybrid retrieval -> review session -> simulated reviewer -> rendered redacted audio. It measures
against the manifest:

* word error rate (normalized tokens);
* PII precision and recall (time overlap with the ground-truth interval, same category);
* word and span timestamp error, and the padding each needs;
* redaction coverage of the items that should be redacted, and how much other audio is muted;
* policy citation validity, and whether the expected provision is cited;
* escalation correctness (expected REDACT vs HUMAN_REVIEW_REQUIRED);
* finalization blockers, sample-level verification of the rendered audio on every channel, an optional
  secondary transcription of the redacted audio (a leak signal, never proof), latency and runtime.

The simulated reviewer approves every REDACT recommendation and rejects everything else, so coverage
is what the system achieves before a human adds anything. No number here is estimated or copied from
the text-only evaluation; every value is computed from the run.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import io
import json
import os
import platform
import re
import statistics
import tempfile
import time
import wave
from array import array
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.audio.alignment import AlignedWord, AlignmentError, assess_span, sha256_bytes, span_to_interval, transcript_reliability
from app.audio.pipeline import ASR_PADDING_S, import_artifacts, process_recording
from app.audio.spoken import DIGIT_WORDS
from app.audio.transcription import FasterWhisperTranscriber, TranscriberConfig, load_result
from app.data_loader import PROJECT_ROOT, load_request_record_pairs

EVAL_DIR = PROJECT_ROOT / "data" / "audio_eval"
CASES = EVAL_DIR / "cases.json"
MANIFEST = EVAL_DIR / "manifest.json"
REPORT_DIR = PROJECT_ROOT / "docs" / "audio_redaction" / "evaluation"
MANIFEST_SCHEMA = "pra-audio-eval-manifest/1"
RESULTS_SCHEMA = "pra-audio-eval-results/1"
REVIEWER = "Evaluation Reviewer (simulated)"


# --- dataset ----------------------------------------------------------------------------------


def _nth(text: str, needle: str, n: int) -> int:
    start = -1
    for _ in range(n):
        start = text.index(needle, start + 1)
    return start


def build(cases_path: Path = CASES, out_dir: Path = EVAL_DIR) -> Path:
    from app.audio.synth import ALIGNER, RenderOptions, ScriptLine, render

    spec = json.loads(cases_path.read_text(encoding="utf-8"))
    entries = []
    for case in spec["cases"]:
        lines = [ScriptLine(**line) for line in case["lines"]]
        options = RenderOptions(**case.get("render", {}))
        rendered = render(lines, options)
        audio = out_dir / "recordings" / f"{case['id']}.wav"
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(rendered.wav)
        sensitive = []
        for item in case["sensitive"]:
            start = _nth(rendered.body, item["text"], item.get("occurrence", 1))
            end = start + len(item["text"])
            words = [w for w in rendered.words if w.start < end and w.end > start]
            sensitive.append({**item, "char_start": start, "char_end": end, "start_s": words[0].start_s, "end_s": words[-1].end_s})
        entries.append({
            "id": case["id"], "record_id": case["record_id"], "condition": case["condition"],
            "audio": f"recordings/{audio.name}", "audio_sha256": sha256_bytes(rendered.wav), "duration_s": rendered.duration_s,
            "channels": 2 if options.stereo else 1, "sample_rate": options.sample_rate, "render": case.get("render", {}),
            "timestamp_shift_s": case.get("timestamp_shift_s", 0.0),
            "reference_body": rendered.body, "reference_text": " ".join(line.text for line in lines),
            "words": [w.model_dump() for w in rendered.words], "sensitive": sensitive,
        })
    manifest = {"schema": MANIFEST_SCHEMA, "generator": ALIGNER, "source": cases_path.name, "description": spec["description"],
                "cases": entries}
    path = out_dir / "manifest.json"
    path.write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    return path


# --- metric helpers -----------------------------------------------------------------------------


def norm_tokens(text: str) -> list[str]:
    """Lowercase word tokens; digit strings split into single digits and digit words mapped to digits."""
    out = []
    for tok in re.findall(r"[a-z]+|\d", text.lower().replace("'", "")):
        out.append(DIGIT_WORDS.get(tok, tok) if tok not in ("o",) else tok)
    return out


def word_error_rate(reference: str, hypothesis: str) -> dict[str, Any]:
    ref, hyp = norm_tokens(reference), norm_tokens(hypothesis)
    d = list(range(len(hyp) + 1))
    for i in range(1, len(ref) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(hyp) + 1):
            cur = min(d[j] + 1, d[j - 1] + 1, prev + (ref[i - 1] != hyp[j - 1]))
            prev, d[j] = d[j], cur
    return {"wer": round(d[len(hyp)] / len(ref), 4) if ref else 0.0, "edits": d[len(hyp)], "reference_tokens": len(ref)}


def word_key(text: str) -> str:
    return "".join(norm_tokens(text))


def word_timing_errors(reference: list[AlignedWord], recognized: list[AlignedWord]) -> list[dict[str, float]]:
    """Start/end error (recognized - reference, seconds) for words the recognizer got exactly right."""
    a, b = [word_key(w.text) for w in reference], [word_key(w.text) for w in recognized]
    out = []
    for tag, i1, i2, j1, _ in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                r, h = reference[i1 + k], recognized[j1 + k]
                out.append({"word": r.text, "start_err": round(h.start_s - r.start_s, 4), "end_err": round(h.end_s - r.end_s, 4)})
    return out


def overlap(a: tuple[float, float], b: tuple[float, float]) -> float:
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def union_length(ranges: list[tuple[float, float]]) -> float:
    total, last = 0.0, None
    for s, e in sorted(ranges):
        if last is None or s > last[1]:
            if last:
                total += last[1] - last[0]
            last = [s, e]
        else:
            last[1] = max(last[1], e)
    return total + (last[1] - last[0] if last else 0.0)


def covered(ranges: list[tuple[float, float]], target: tuple[float, float]) -> float:
    clipped = [(max(s, target[0]), min(e, target[1])) for s, e in ranges if overlap((s, e), target) > 0]
    return union_length(clipped)


def stats(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return {"n": len(values), "mean": round(statistics.fmean(values), 4), "median": round(statistics.median(values), 4),
            "p95": round(p95, 4), "max": round(max(values), 4), "min": round(min(values), 4)}


def _samples(wav_bytes: bytes) -> tuple[array, int, int]:
    with wave.open(io.BytesIO(wav_bytes)) as w:
        a = array("h")
        a.frombytes(w.readframes(w.getnframes()))
        return a, w.getframerate(), w.getnchannels()


def verify_render(original: bytes, redacted: bytes, applied) -> dict[str, Any]:
    """Every applied frame is zero on every channel; every other sample is unchanged."""
    before, rate, channels = _samples(original)
    after, _, _ = _samples(redacted)
    inside = [False] * (len(before) // channels)
    for a in applied:
        for f in range(a.start_frame, a.end_frame):
            inside[f] = True
    muted_ok = all(after[f * channels + c] == 0 for f, flag in enumerate(inside) if flag for c in range(channels))
    unchanged_ok = all(after[f * channels + c] == before[f * channels + c] for f, flag in enumerate(inside) if not flag
                       for c in range(channels))
    return {"channels": channels, "all_channels_muted": muted_ok, "outside_unchanged": unchanged_ok,
            "same_length": len(before) == len(after)}


# --- evaluation -----------------------------------------------------------------------------------


def _shift(alignment, shift: float):
    words = [w.model_copy(update={"start_s": round(min(alignment.duration_s, w.start_s + shift), 4),
                                  "end_s": round(min(alignment.duration_s, w.end_s + shift), 4)}) for w in alignment.words]
    return alignment.model_copy(update={"words": [w for w in words if w.end_s > w.start_s]})


def _finding_interval(alignment, f, text) -> tuple[float, float] | None:
    try:
        iv = span_to_interval(alignment, f.start, f.end, text, padding_s=0.0)
    except AlignmentError:
        return None
    return iv.start_s, iv.end_s


def evaluate_case(case: dict, record_path: Path, transcription, asr_s: float, service, orchestrator, transcriber,
                  model: str, secondary: bool, tmp: Path) -> dict[str, Any]:
    from app.review.session import ReviewSession
    from app.workflows.runner import start

    [(request, record)] = [(q, r) for q, r in load_request_record_pairs(record_path.parent.parent) if r.record_id == case["record_id"]]
    text = record.text
    result: dict[str, Any] = {"id": case["id"], "condition": case["condition"], "transcript": text,
                              "wer": word_error_rate(case["reference_text"], text)}
    t = time.perf_counter()
    state = asyncio.run(start(orchestrator, request, record, thread_id=f"eval-{model}-{case['id']}")).state
    result["workflow_s"] = round(time.perf_counter() - t, 3)
    result["transitions"] = state["transitions"]
    result["tot_ran"] = bool(state.get("tot_results"))
    result["qa_decisions"] = {a.finding_id: a.decision.value for a in state["qa"].assessments} if state.get("qa") else {}
    session = ReviewSession.from_workflow(state, record_path, actor="orchestrator")
    recognized = session.audio.alignment
    reference_words = [AlignedWord.model_validate(w) for w in case["words"]]
    result["word_timing"] = word_timing_errors(reference_words, recognized.words)
    if case["timestamp_shift_s"]:
        session.audio = session.audio.model_copy(update={"alignment": _shift(recognized, case["timestamp_shift_s"])})
    alignment = session.audio.alignment
    result["transcript_flagged"] = transcript_reliability(alignment)

    # Detection vs ground truth (time overlap, same category).
    recs = {r.finding_id: r for r in state["recommendations"]}
    findings = []
    for f in state["findings"]:
        iv = _finding_interval(alignment, f, text)
        findings.append({"finding_id": f.finding_id, "category": f.category.value, "text": f.text, "detector": f.detector,
                         "score": f.confidence, "interval": iv, "quality": assess_span(alignment, f.start, f.end, text).quality,
                         "action": recs[f.finding_id].action.value if f.finding_id in recs else None,
                         "citations": [r.citation for r in recs[f.finding_id].policy_references] if f.finding_id in recs else []})
    used, items = set(), []
    for gt in case["sensitive"]:
        target = (gt["start_s"], gt["end_s"])
        match = next((x for x in findings if x["finding_id"] not in used and x["category"] == gt["category"]
                      and x["interval"] and overlap(x["interval"], target) > 0), None)
        if match is None:  # no usable timestamps: fall back to the spoken value
            match = next((x for x in findings if x["finding_id"] not in used and x["category"] == gt["category"]
                          and word_key(x["text"]) == word_key(gt["text"])), None)
        if match:
            used.add(match["finding_id"])
        item = {"text": gt["text"], "category": gt["category"], "expected_action": gt["expected_action"], "truth": target,
                "matched": match["finding_id"] if match else None}
        if match:
            item["actual_action"] = match["action"]
            item["escalation_correct"] = match["action"] == gt["expected_action"]
            item["quality"] = match["quality"]
            if match["interval"]:
                item["span_error"] = {"start_err": round(match["interval"][0] - target[0], 4), "end_err": round(match["interval"][1] - target[1], 4)}
                pad = alignment.padding_s or 0.0
                padded = (max(0.0, match["interval"][0] - pad), min(case["duration_s"], match["interval"][1] + pad))
                # How much of the truth the padded recognizer interval would cover, whatever its quality or review state.
                item["timestamp_coverage"] = round(covered([padded], target) / (target[1] - target[0]), 4)
            if gt.get("expected_citation"):
                item["expected_citation_cited"] = any(gt["expected_citation"] in c for c in match["citations"])
        items.append(item)
    result["findings"] = findings
    result["items"] = items
    result["false_positives"] = [x for x in findings if x["finding_id"] not in used]

    # Citation validity for every REDACT recommendation.
    checks = []
    for f in state["findings"]:
        rec = recs.get(f.finding_id)
        if rec and rec.action.value == "REDACT":
            refs = [r for r in rec.policy_references if r.chunk_id]
            checks += [False] * (len(rec.policy_references) - len(refs))  # a citation without a chunk id cannot be verified
            if refs:
                v = service.validate_citations(citations=[{"chunk_id": r.chunk_id, "excerpt": r.excerpt} for r in refs])
                checks += [c.exists and c.excerpt_matches is not False for c in v.checks]
    result["citations_checked"], result["citations_valid"] = len(checks), sum(checks)

    # Simulated reviewer: approve what the system recommends redacting; everything else stays unmuted.
    for s in session.states():
        if s.recommendation.action.value == "REDACT":
            session.approve(s.finding_id, REVIEWER)
        else:
            session.reject(s.finding_id, REVIEWER, "evaluation: not approved automatically")
    for e in session.session_escalations:
        session.acknowledge_escalation(e.escalation_id, REVIEWER, "evaluation")
    blockers = session.finalization_blockers(REVIEWER, True)
    result["finalization_blockers"] = blockers
    result["audio_blocked"] = any(b.startswith("audio") for b in blockers)

    t = time.perf_counter()
    original = Path(session.audio.audio_path).read_bytes()
    preview = session.preview_audio()
    result["render_s"] = round(time.perf_counter() - t, 3)
    result["render_valid"] = preview.valid
    rate = preview.sample_rate
    muted = [(a.start_frame / rate, a.end_frame / rate) for a in preview.applied]
    result["muted_intervals"] = [(round(s, 4), round(e, 4)) for s, e in muted]
    result["verification"] = verify_render(original, preview.data, preview.applied)
    truth_all = [(g["start_s"], g["end_s"]) for g in case["sensitive"]]
    for item in items:
        item["coverage"] = round(covered(muted, item["truth"]) / (item["truth"][1] - item["truth"][0]), 4)
        item["outcome"] = _outcome(item, blockers)
    muted_total = union_length(muted)
    muted_on_truth = sum(covered(muted, t_) for t_ in truth_all)
    result["muted_s"] = round(muted_total, 4)
    result["excess_muted_s"] = round(muted_total - muted_on_truth, 4)
    result["non_sensitive_s"] = round(case["duration_s"] - union_length(truth_all), 4)

    if secondary and preview.valid:
        path = tmp / f"redacted_{case['id']}.wav"
        path.write_bytes(preview.data)
        t = time.perf_counter()
        again = transcriber.transcribe(path)
        result["secondary_s"] = round(time.perf_counter() - t, 3)
        heard = word_key(again.text)
        result["secondary_transcript"] = again.text
        result["secondary_leaks"] = [i["text"] for i in items if i["expected_action"] == "REDACT" and word_key(i["text"]) in heard]
    result["asr_s"] = round(asr_s, 3)
    result["rtf"] = round(transcription.timings_s.get("transcribe", asr_s) / case["duration_s"], 4)
    return result


def _outcome(item: dict, blockers: list[str]) -> str:
    """What happens to a sensitive item if the reviewer only approves what the system recommends."""
    blocked = any(item["matched"] and item["matched"] in b for b in blockers) or any("listen to the whole recording" in b for b in blockers)
    if item["expected_action"] == "REDACT":
        if item["coverage"] >= 0.999:
            return "muted"
        if item["coverage"] > 0:
            return "partially muted" + (" (finalization blocked)" if blocked else "")
        if blocked:
            return "finalization blocked for reviewer"
        if item.get("actual_action") == "HUMAN_REVIEW_REQUIRED":
            return "escalated to reviewer"
        return "SILENT MISS"
    if not item["matched"]:
        return "finalization blocked for reviewer" if blocked else "SILENT MISS"
    return "escalated to reviewer" if item.get("actual_action") == "HUMAN_REVIEW_REQUIRED" else f"auto-{item.get('actual_action')}"


def summarize(cases: list[dict]) -> dict[str, Any]:
    items = [i for c in cases for i in c["items"]]
    tp = sum(1 for i in items if i["matched"])
    fp = sum(len(c["false_positives"]) for c in cases)
    fn = len(items) - tp
    redact_items = [i for i in items if i["expected_action"] == "REDACT"]
    escalations = [i["escalation_correct"] for i in items if "escalation_correct" in i]
    expected_cites = [i["expected_citation_cited"] for i in items if "expected_citation_cited" in i]
    words = [w for c in cases for w in c["word_timing"]]
    spans = [i["span_error"] for i in items if "span_error" in i]
    unshifted = {c["id"] for c in cases if c["id"] != "inaccurate_timestamps"}
    span_clean = [i["span_error"] for c in cases if c["id"] in unshifted for i in c["items"] if "span_error" in i]
    return {
        "cases": len(cases),
        "wer": {"mean": round(statistics.fmean(c["wer"]["wer"] for c in cases), 4),
                "pooled": round(sum(c["wer"]["edits"] for c in cases) / sum(c["wer"]["reference_tokens"] for c in cases), 4)},
        "pii": {"true_positives": tp, "false_positives": fp, "false_negatives": fn,
                "precision": round(tp / (tp + fp), 4) if tp + fp else None, "recall": round(tp / (tp + fn), 4) if tp + fn else None},
        "word_timing": {"matched_words": len(words), "abs_start_err": stats([abs(w["start_err"]) for w in words]),
                        "abs_end_err": stats([abs(w["end_err"]) for w in words]),
                        "padding_needed_start": stats([max(0.0, w["start_err"]) for w in words]),
                        "padding_needed_end": stats([max(0.0, -w["end_err"]) for w in words])},
        "pii_span_timing_excluding_simulated_shift": {
            "n": len(span_clean), "padding_needed_start": stats([max(0.0, s["start_err"]) for s in span_clean]),
            "padding_needed_end": stats([max(0.0, -s["end_err"]) for s in span_clean])},
        "pii_span_timing_all": {"n": len(spans), "start_err": stats([s["start_err"] for s in spans]), "end_err": stats([s["end_err"] for s in spans])},
        "outcomes": {o: sum(1 for i in items if i["outcome"] == o) for o in sorted({i["outcome"] for i in items})},
        "silent_misses": [f"{c['id']}: {i['text']}" for c in cases for i in c["items"] if i["outcome"] == "SILENT MISS"],
        "timestamp_coverage": stats([i["timestamp_coverage"] for i in items if "timestamp_coverage" in i]),
        "transcript_flagged_cases": [c["id"] for c in cases if c["transcript_flagged"]],
        "redaction_coverage": {"items_expected_redacted": len(redact_items),
                               "mean": round(statistics.fmean(i["coverage"] for i in redact_items), 4) if redact_items else None,
                               "fully_covered": sum(1 for i in redact_items if i["coverage"] >= 0.999),
                               "not_covered": sum(1 for i in redact_items if i["coverage"] == 0)},
        "excess_muting": {"seconds": round(sum(c["excess_muted_s"] for c in cases), 4),
                          "fraction_of_non_sensitive_audio": round(sum(c["excess_muted_s"] for c in cases) / sum(c["non_sensitive_s"] for c in cases), 5)},
        "citations": {"checked": sum(c["citations_checked"] for c in cases), "valid": sum(c["citations_valid"] for c in cases),
                      "expected_provision_cited": f"{sum(expected_cites)}/{len(expected_cites)}"},
        "escalation": {"correct": sum(escalations), "evaluated": len(escalations),
                       "unsupported_redact_recommendations": sum(1 for c in cases for x in c["false_positives"] if x["action"] == "REDACT")},
        "audio_blocked_cases": [c["id"] for c in cases if c["audio_blocked"]],
        "tot_ran_cases": [c["id"] for c in cases if c["tot_ran"]],
        "verification": {"all_channels_muted": all(c["verification"]["all_channels_muted"] for c in cases),
                         "outside_unchanged": all(c["verification"]["outside_unchanged"] for c in cases),
                         "render_valid": all(c["render_valid"] for c in cases)},
        "secondary_leaks": {c["id"]: c["secondary_leaks"] for c in cases if c.get("secondary_leaks")},
        "latency_s": {"asr_mean": round(statistics.fmean(c["asr_s"] for c in cases), 3),
                      "rtf_mean": round(statistics.fmean(c["rtf"] for c in cases), 4),
                      "workflow_mean": round(statistics.fmean(c["workflow_s"] for c in cases), 3),
                      "render_mean": round(statistics.fmean(c["render_s"] for c in cases), 4)},
    }


def environment() -> dict[str, Any]:
    import ctranslate2
    import faster_whisper

    return {"python": platform.python_version(), "platform": platform.platform(), "processor": platform.processor(),
            "cpu_count": os.cpu_count(), "faster_whisper": faster_whisper.__version__, "ctranslate2": ctranslate2.__version__,
            "cuda_devices": ctranslate2.get_cuda_device_count()}


def run(models: list[str], manifest_path: Path = MANIFEST, out_dir: Path = REPORT_DIR, device: str = "cpu",
        compute_type: str = "int8", secondary: bool = True) -> dict[str, Any]:
    from app.agents.executors import LocalToolExecutor
    from app.tools.service import ToolService
    from app.workflows.graph import Orchestrator

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    results: dict[str, Any] = {"schema": RESULTS_SCHEMA, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "manifest_sha256": sha256_bytes(manifest_path.read_bytes()), "environment": environment(),
                               "asr_padding_s": ASR_PADDING_S, "reviewer": REVIEWER, "models": {}}
    for model in models:
        transcriber = FasterWhisperTranscriber(TranscriberConfig(model=model, device=device, compute_type=compute_type))
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            prepared = {}
            for case in manifest["cases"]:
                audio = manifest_path.parent / case["audio"]
                if sha256_bytes(audio.read_bytes()) != case["audio_sha256"]:
                    raise RuntimeError(f"{audio} does not match the manifest; rebuild with 'build'")
                t = time.perf_counter()
                folder, _ = process_recording(audio, tmp / "artifacts", case["record_id"], synthetic=True, transcriber=transcriber,
                                              title=f"Evaluation: {case['condition']}", resume=False)
                asr_s = time.perf_counter() - t
                prepared[case["id"]] = (import_artifacts(folder, audio, tmp / "dataset", synthetic=True),
                                        load_result(folder / "transcription.json"), asr_s)
            service = ToolService(data_dir=tmp / "dataset")
            orchestrator = Orchestrator(LocalToolExecutor(service))
            cases = [evaluate_case(case, *prepared[case["id"]], service, orchestrator, transcriber, model, secondary, tmp)
                     for case in manifest["cases"]]
        first = prepared[manifest["cases"][0]["id"]][1]
        results["models"][model] = {"model": first.model.model_dump(), "model_load_s": first.timings_s.get("model_load"),
                                    "summary": summarize(cases), "cases": cases}
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(json.dumps(results, indent=1, default=list) + "\n", encoding="utf-8")
    (out_dir / "evaluation.md").write_text(render_markdown(results), encoding="utf-8")
    return results


def asr_benchmark(transcriber, manifest_path: Path = MANIFEST) -> dict[str, Any]:
    """Recognizer-only accuracy and speed against the exact ground truth (no agents, no policy stack).

    Light enough for the Colab notebook: WER, word timestamp error and the padding it implies, whether each
    sensitive value was heard correctly, and transcription time per second of audio.
    """
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cases, load_s = [], None
    for case in manifest["cases"]:
        audio = manifest_path.parent / case["audio"]
        if sha256_bytes(audio.read_bytes()) != case["audio_sha256"]:
            raise RuntimeError(f"{audio} does not match the manifest")
        r = transcriber.transcribe(audio)
        load_s = r.timings_s.get("model_load", load_s) if load_s is None else load_s
        text, spans = r.transcript_with_spans()
        words = [AlignedWord(text=text[a:b], start=a, end=b, start_s=w.start_s, end_s=w.end_s)
                 for a, b, w in spans if w.start_s is not None and w.end_s is not None and w.end_s > w.start_s]
        heard = word_key(text)
        cases.append({"id": case["id"], "transcript": text, "wer": word_error_rate(case["reference_text"], text),
                      "audio_s": case["duration_s"], "transcribe_s": r.timings_s.get("transcribe"),
                      "word_timing": word_timing_errors([AlignedWord.model_validate(w) for w in case["words"]], words),
                      "sensitive_heard_exactly": [i["text"] for i in case["sensitive"] if word_key(i["text"]) in heard],
                      "sensitive_total": len(case["sensitive"])})
    timing = [w for c in cases for w in c["word_timing"]]
    audio_s = sum(c["audio_s"] for c in cases)
    transcribe_s = sum(c["transcribe_s"] or 0 for c in cases)
    return {"schema": "pra-asr-benchmark/1", "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "manifest_sha256": sha256_bytes(manifest_path.read_bytes()), "model": transcriber.model_info().model_dump(),
            "model_load_s": load_s,
            "summary": {"cases": len(cases),
                        "wer_pooled": round(sum(c["wer"]["edits"] for c in cases) / sum(c["wer"]["reference_tokens"] for c in cases), 4),
                        "sensitive_heard_exactly": f"{sum(len(c['sensitive_heard_exactly']) for c in cases)}/{sum(c['sensitive_total'] for c in cases)}",
                        "matched_words": len(timing), "abs_start_err": stats([abs(w["start_err"]) for w in timing]),
                        "abs_end_err": stats([abs(w["end_err"]) for w in timing]),
                        "padding_needed_start": stats([max(0.0, w["start_err"]) for w in timing]),
                        "padding_needed_end": stats([max(0.0, -w["end_err"]) for w in timing]),
                        "audio_s": round(audio_s, 2), "transcribe_s": round(transcribe_s, 2),
                        "real_time_factor": round(transcribe_s / audio_s, 4) if audio_s else None},
            "cases": cases}


# --- human-readable report -----------------------------------------------------------------------


def _fmt(v, nd=2):
    return "—" if v is None else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def render_markdown(results: dict[str, Any]) -> str:
    env = results["environment"]
    out = ["# Audio redaction evaluation (generated)", "",
           f"Generated {results['generated_at']} by `python -m app.audio.evaluate run` from `data/audio_eval/manifest.json` "
           f"(sha256 `{results['manifest_sha256'][:16]}…`). Every number below was computed in this run; nothing is estimated.", "",
           f"Environment: Python {env['python']}, {env['platform']}, {env['cpu_count']} logical CPUs, faster-whisper {env['faster_whisper']}, "
           f"CTranslate2 {env['ctranslate2']}, CUDA devices: {env['cuda_devices']}.", "",
           f"Recognizer-timing padding: {results['asr_padding_s']} s per side. Reviewer: {results['reviewer']} — approves every REDACT "
           "recommendation and nothing else, so coverage is what the system achieves before a human adds anything.", "",
           "Outcome of each sensitive item when the reviewer approves only what the system recommends: **muted**; "
           "**finalization blocked for reviewer** (uncertain timings or an unreliable transcript: nothing can be exported until a person "
           "sets the interval or listens); **escalated to reviewer** (recommendation is HUMAN_REVIEW_REQUIRED); **SILENT MISS** (not muted, "
           "not blocked, not escalated: the failure that matters most).", "",
           "## Model comparison", "",
           "| Model | WER (pooled) | PII precision | PII recall | Silent misses | Coverage (mean) | Fully covered | Excess muted | Escalation correct | "
           "Expected provision cited | Blocked (audio) | Secondary leaks | RTF (CPU) | Model load s |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, m in results["models"].items():
        s = m["summary"]
        out.append(f"| {name} | {_fmt(s['wer']['pooled'], 3)} | {_fmt(s['pii']['precision'], 3)} | {_fmt(s['pii']['recall'], 3)} | "
                   f"{len(s['silent_misses'])} | "
                   f"{_fmt(s['redaction_coverage']['mean'], 3)} | {s['redaction_coverage']['fully_covered']}/{s['redaction_coverage']['items_expected_redacted']} | "
                   f"{_fmt(s['excess_muting']['seconds'])} s ({s['excess_muting']['fraction_of_non_sensitive_audio'] * 100:.1f}%) | "
                   f"{s['escalation']['correct']}/{s['escalation']['evaluated']} | {s['citations']['expected_provision_cited']} | "
                   f"{len(s['audio_blocked_cases'])} | {sum(len(v) for v in s['secondary_leaks'].values())} | "
                   f"{_fmt(s['latency_s']['rtf_mean'], 3)} | {_fmt(m['model_load_s'])} |")
    for name, m in results["models"].items():
        s = m["summary"]
        wt = s["word_timing"]
        out += ["", f"## {name}", "",
                "- Outcomes: " + ", ".join(f"{k}: {v}" for k, v in s["outcomes"].items()) + ". Silent misses: "
                + (", ".join(s["silent_misses"]) or "none") + ".",
                f"- Whole transcript flagged as unreliable: {', '.join(s['transcript_flagged_cases']) or 'none'}. Timestamp-only coverage "
                f"(padded recognizer interval vs truth, ignoring review state): mean {_fmt((s['timestamp_coverage'] or {}).get('mean'), 3)}, "
                f"min {_fmt((s['timestamp_coverage'] or {}).get('min'), 3)}.",
                f"- PII: {s['pii']['true_positives']} true positives, {s['pii']['false_positives']} false positives, "
                f"{s['pii']['false_negatives']} missed. Unsupported REDACT recommendations on non-sensitive spans: "
                f"{s['escalation']['unsupported_redact_recommendations']}.",
                f"- Word timestamps ({wt['matched_words']} correctly recognized words): |start error| median {_fmt((wt['abs_start_err'] or {}).get('median'), 3)} s, "
                f"p95 {_fmt((wt['abs_start_err'] or {}).get('p95'), 3)} s, max {_fmt((wt['abs_start_err'] or {}).get('max'), 3)} s; "
                f"|end error| median {_fmt((wt['abs_end_err'] or {}).get('median'), 3)} s, p95 {_fmt((wt['abs_end_err'] or {}).get('p95'), 3)} s, "
                f"max {_fmt((wt['abs_end_err'] or {}).get('max'), 3)} s.",
                f"- Padding needed to cover whole words: start p95 {_fmt((wt['padding_needed_start'] or {}).get('p95'), 3)} s / max "
                f"{_fmt((wt['padding_needed_start'] or {}).get('max'), 3)} s; end p95 {_fmt((wt['padding_needed_end'] or {}).get('p95'), 3)} s / max "
                f"{_fmt((wt['padding_needed_end'] or {}).get('max'), 3)} s.",
                f"- Citations: {s['citations']['valid']}/{s['citations']['checked']} cited passages exist and quote the corpus verbatim.",
                f"- Rendered audio: every muted frame is zero on every channel: **{s['verification']['all_channels_muted']}**; every other sample "
                f"unchanged: **{s['verification']['outside_unchanged']}**.",
                f"- Finalization blocked for audio reasons in: {', '.join(s['audio_blocked_cases']) or 'none'}. ToT ran in: "
                f"{', '.join(s['tot_ran_cases']) or 'none'}.",
                f"- Latency (CPU): transcription mean {s['latency_s']['asr_mean']} s, workflow mean {s['latency_s']['workflow_mean']} s, "
                f"render mean {s['latency_s']['render_mean']} s.", "",
                "| Case | Condition | WER | Sensitive item → finding / action / timing quality → outcome | Coverage | Excess muted s | Audio blocked | Leak in re-transcription |",
                "|---|---|---|---|---|---|---|---|"]
        for c in m["cases"]:
            detail = "<br>".join(
                f"`{i['text']}` ({i['category']}, expect {i['expected_action']}) → "
                + (f"{i['matched']} / {i['actual_action']} / {i.get('quality')}" if i["matched"] else "not detected")
                + f" → **{i['outcome']}**"
                for i in c["items"]) or "none (no sensitive items)"
            if c["false_positives"]:
                detail += "<br>False positives: " + ", ".join(f"`{x['text']}` {x['category']} → {x['action']}" for x in c["false_positives"])
            cov = ", ".join(_fmt(i["coverage"], 2) for i in c["items"] if i["expected_action"] == "REDACT") or "—"
            out.append(f"| {c['id']} | {c['condition']} | {_fmt(c['wer']['wer'], 3)} | {detail} | {cov} | {_fmt(c['excess_muted_s'])} | "
                       f"{'yes' if c['audio_blocked'] else 'no'} | {', '.join(c.get('secondary_leaks') or []) or 'none'} |")
    out += ["", "Per-case transcripts, findings, intervals, blockers and timings are in `results.json`.", ""]
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build", help="render the evaluation recordings and manifest (needs Windows System.Speech)")
    r = sub.add_parser("run", help="evaluate the pipeline on the manifest")
    r.add_argument("--models", nargs="+", default=["small.en"])
    r.add_argument("--device", default="cpu")
    r.add_argument("--compute-type", default="int8")
    r.add_argument("--no-secondary", action="store_true", help="skip re-transcribing the redacted audio")
    r.add_argument("--out", type=Path, default=REPORT_DIR)
    a = sub.add_parser("asr", help="recognizer-only accuracy and speed (no agents); writes asr_benchmark_<model>_<device>.json")
    a.add_argument("--models", nargs="+", default=["small.en"])
    a.add_argument("--device", default="auto")
    a.add_argument("--compute-type", default="auto")
    a.add_argument("--out", type=Path, default=REPORT_DIR)
    args = parser.parse_args()
    if args.command == "build":
        print(build())
    elif args.command == "asr":
        args.out.mkdir(parents=True, exist_ok=True)
        for model in args.models:
            t = FasterWhisperTranscriber(TranscriberConfig(model=model, device=args.device, compute_type=args.compute_type))
            result = asr_benchmark(t)
            path = args.out / f"asr_benchmark_{model}_{result['model']['device']}.json"
            path.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
            print(path, json.dumps(result["summary"], indent=1))
    else:
        results = run(args.models, out_dir=args.out, device=args.device, compute_type=args.compute_type, secondary=not args.no_secondary)
        for name, m in results["models"].items():
            print(name, json.dumps(m["summary"], indent=1))


if __name__ == "__main__":
    main()
