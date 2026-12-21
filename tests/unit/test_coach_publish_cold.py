"""The CLI must resolve publication dependencies before the first real flush."""

import subprocess
import sys
from pathlib import Path


def test_coach_publish_in_clean_interpreter():
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "from scripts.coach_publish import Agent, AgentVersion; "
                "assert all(f.column is not None for cls in (Agent, AgentVersion) "
                "for f in cls.__table__.foreign_keys)"
            ),
        ],
        check=True,
        cwd=Path(__file__).resolve().parents[2],
        timeout=30,
    )
