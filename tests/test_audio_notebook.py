"""Checkpoint A3: the Colab notebook is valid, carries no outputs or secrets, and calls repository modules."""

from __future__ import annotations

import ast
import json
import re

from app.data_loader import PROJECT_ROOT

NOTEBOOK = PROJECT_ROOT / "notebooks" / "audio_redaction_colab.ipynb"


def cells():
    return json.loads(NOTEBOOK.read_text(encoding="utf-8"))["cells"]


def test_every_code_cell_is_plain_python_without_outputs():
    for cell in cells():
        if cell["cell_type"] == "code":
            source = "".join(cell["source"])
            ast.parse(source)  # no shell magics, so the notebook also runs outside Colab
            assert cell["outputs"] == [] and cell["execution_count"] is None


def test_notebook_uses_the_pipeline_instead_of_duplicating_it():
    source = "\n".join("".join(c["source"]) for c in cells() if c["cell_type"] == "code")
    assert "from app.audio.pipeline import process_recording" in source
    assert "WhisperModel(" not in source and "def transcribe" not in source
    assert 'BRANCH = "main"' in source and "nvidia-cublas-cu12==" in source and "requirements-audio.txt" in source


def test_no_credentials_drive_mounts_or_tokens():
    text = NOTEBOOK.read_text(encoding="utf-8")
    assert not re.search(r"drive\.mount|HF_TOKEN|hf_[A-Za-z0-9]{20,}|sk-ant-|ANTHROPIC_API_KEY|userdata\.get", text)
