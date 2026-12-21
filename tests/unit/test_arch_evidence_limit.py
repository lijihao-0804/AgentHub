"""Check startup validation without importing Knowledge into Core."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from packages.core.evidence_limits import MAX_EVIDENCE_EXCERPT_CHARS
from packages.knowledge import evidence_records


def test_legacy_evidence_limit_export():
    assert "MAX_EVIDENCE_EXCERPT_CHARS" in evidence_records.__all__
    assert evidence_records.MAX_EVIDENCE_EXCERPT_CHARS is MAX_EVIDENCE_EXCERPT_CHARS


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_chunk_limit_at_startup_without_knowledge(tmp_path, offset):
    # A fresh settings cache and empty working directory isolate environment and .env.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AGENTHUB_")}
    env["AGENTHUB_KNOWLEDGE_CHUNK_SIZE_CHARS"] = str(MAX_EVIDENCE_EXCERPT_CHARS + offset)
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from pydantic import ValidationError
from packages.core.config.settings import get_settings
from packages.core.evidence_limits import MAX_EVIDENCE_EXCERPT_CHARS

offset = int(sys.argv[2])
try:
    settings = get_settings()
except ValidationError as error:
    assert offset == 1
    assert f"evidence excerpt cap ({MAX_EVIDENCE_EXCERPT_CHARS} chars)" in str(error)
else:
    assert offset <= 0
    assert settings.knowledge_chunk_size_chars == MAX_EVIDENCE_EXCERPT_CHARS + offset
loaded = [m for m in sys.modules if m.split(".")[:2] == ["packages", "knowledge"]]
assert not loaded, loaded
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(Path(__file__).resolve().parents[2]), str(offset)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
