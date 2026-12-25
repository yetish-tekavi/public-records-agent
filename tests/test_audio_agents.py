"""Checkpoint A5: recognizer transcripts travel through the existing four-agent workflow unchanged in kind."""

from __future__ import annotations

import asyncio
import wave
from array import array
from pathlib import Path

import pytest

from app.audio.pipeline import import_artifacts, process_recording
from app.audio.transcription import FasterWhisperTranscriber, TranscriberConfig
from app.data_loader import PROJECT_ROOT, load_record, load_request_record_pairs, load_review_cases
from app.review.session import ReviewSession
from app.schemas import PiiDetectionResult
from app.tools.service import ToolService
from app.workflows.graph import Orchestrator
from app.workflows.runner import start
from tests.audio_support import FakeSegment, FakeWhisperModel, words
from tests.conftest import GroundTruthDetector
from tests.m4_support import ScriptedExecutor, StubRetriever
from tests.m5_support import isolated_outputs  # noqa: F401  (fixture)

SPOKEN = " My callback number is six oh nine five five five zero one seven three."
NUMBER = "six oh nine five five five zero one seven three"


class NothingDetector:
    """Stands in for a Presidio run that misses a phone number spelled out in words."""

    name = "presidio-stub-nothing"

    def detect(self, text, record_id=None):
        return PiiDetectionResult(record_id=record_id, detector=self.name, score_threshold=0.4, findings=[])


def tone_wav(path: Path, seconds: float = 6.0, rate: int = 8000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array("h", [(i % 40) * 300 - 6000 for i in range(int(seconds * rate))]).tobytes())
    return path


@pytest.fixture
def asr_dataset(tmp_path):
    """A recognizer-style transcript (number spoken as words), produced and imported through the real pipeline."""
    tokens = SPOKEN.split(" ")[1:]
    items, t = [], 0.3
    for token in tokens:
        items.append((" " + token, round(t, 2), round(t + 0.3, 2)))
        t += 0.35
    segments = [FakeSegment(0.3, t, SPOKEN, words(*items))]
    audio = tone_wav(tmp_path / "src" / "call_901.wav")
    folder, _ = process_recording(audio, tmp_path / "artifacts", "TEST-901", synthetic=True,
                                  transcriber=FasterWhisperTranscriber(TranscriberConfig(model="fake"), model=FakeWhisperModel(segments)))
    record_path = import_artifacts(folder, audio, tmp_path / "dataset", synthetic=True)
    return tmp_path / "dataset", record_path


def run(dataset: Path, policy_chunks, detector):
    service = ToolService(data_dir=dataset, retriever=StubRetriever(policy_chunks), detector=detector)
    executor = ScriptedExecutor(service)
    [(request, record)] = load_request_record_pairs(dataset)
    result = asyncio.run(start(Orchestrator(executor), request, record, thread_id=f"a5-{request.request_id}"))
    return result, executor


def test_detect_pii_adds_spoken_numbers_only_for_recognizer_transcripts(asr_dataset, policy_chunks):
    dataset, record_path = asr_dataset
    service = ToolService(data_dir=dataset, retriever=StubRetriever(policy_chunks), detector=NothingDetector())
    result = service.detect_pii(record_id="TEST-901")
    [finding] = result.findings
    text = load_record(record_path).text
    assert text[finding.start:finding.end] == NUMBER and finding.category.value == "PHONE_NUMBER"
    assert finding.finding_id == "TEST-901-S01" and result.detector == "presidio-stub-nothing + spoken-digits-rule"
    # The same words in free text (no record) and in a non-recognizer record type get no extra rule.
    assert service.detect_pii(text=text).findings == []


def test_text_and_call_transcript_records_are_unchanged(policy_chunks):
    """Existing datasets: detect_pii returns exactly what the detector returns."""
    for data_dir in (PROJECT_ROOT / "data" / "milestone_4", PROJECT_ROOT / "data" / "audio"):
        detector = GroundTruthDetector(data_dir=data_dir)
        service = ToolService(data_dir=data_dir, retriever=StubRetriever(policy_chunks), detector=detector)
        for case in load_review_cases(data_dir):
            assert service.detect_pii(record_id=case.record.record_id) == detector.detect(case.record.text, case.record.record_id)


def test_recognizer_transcript_runs_through_the_four_agent_workflow(asr_dataset, policy_chunks, isolated_outputs):
    dataset, record_path = asr_dataset
    result, executor = run(dataset, policy_chunks, NothingDetector())
    state = result.state
    assert result.review_package is not None  # paused for a human; nothing is disclosed or finalized by the agents
    assert not state.get("disclosure_authorized")
    [finding] = state["findings"]
    assert finding.finding_id == "TEST-901-S01"
    assert {"detect_pii", "search_policy"} <= set(executor.calls)
    [rec] = state["recommendations"]
    # The recommendation rests on retrieved policy text (exemption 20 via the telephone query), not on the detector.
    assert rec.action.value == "REDACT" and rec.requires_human_approval is True
    assert any("exemption 20" in r.citation for r in rec.policy_references) and all(r.excerpt for r in rec.policy_references)
    assert state["transitions"] == ["orchestrator_start", "record_analysis", "policy_research", "evidence_merge",
                                    "compliance_qa", "evidence_decision", "finalize_recommendations"]
    # ToT only runs when the evidence decision routes there; a clear phone-number case does not.
    ambiguous = {a.decision.value for a in state["qa"].assessments} & {"AMBIGUOUS", "CONFLICTING"}
    assert bool(state.get("tot_results")) == bool(ambiguous)

    session = ReviewSession.from_workflow(state, record_path, actor="orchestrator")
    assert session.audio and session.audio.alignment.exact is False
    [view] = session.audio_findings()
    assert view.finding_id == "TEST-901-S01" and view.alignment_quality == "GOOD" and view.interval is not None
    assert view.transcription_source == session.audio.alignment.source_transcription_sha256
    assert not session.finalize("A5 Tester", authorize=True).finalized  # nothing is final before a human decides
    session.approve(view.finding_id, "A5 Tester")
    outcome = session.finalize("A5 Tester", authorize=True)
    assert outcome.finalized, outcome.reasons
    assert NUMBER not in Path(outcome.derivative_path).read_text(encoding="utf-8") and outcome.audio_derivative_path


def test_spoken_pii_without_policy_evidence_goes_to_a_human(asr_dataset, policy_chunks):
    """Detection alone never yields an exemption: with no retrieved policy basis the answer is human review."""
    dataset, _ = asr_dataset
    service = ToolService(data_dir=dataset, retriever=StubRetriever(policy_chunks, routes=[]), detector=NothingDetector())
    [(request, record)] = load_request_record_pairs(dataset)
    state = asyncio.run(start(Orchestrator(ScriptedExecutor(service)), request, record, thread_id="a5-missing")).state
    [rec] = state["recommendations"]
    assert rec.action.value == "HUMAN_REVIEW_REQUIRED" and rec.policy_references == []
    assert "targeted_retrieval" in state["transitions"] and not state.get("tot_results")
