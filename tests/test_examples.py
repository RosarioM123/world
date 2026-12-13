"""Tests for the runnable examples a new developer starts from.

Prompt 7: both quickstarts must run unaided as subprocesses, with
their own throwaway WORLD_DIR, and produce the documented output.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"


def _run_example(name: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["WORLD_DIR"] = str(tmp_path / "worlds")
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, str(EXAMPLES / name)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )


def test_quickstart_runs_unaided(tmp_path):
    run = _run_example("quickstart.py", tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "committed version 1" in run.stdout
    assert "rejected version 2" in run.stdout
    assert "state untouched" in run.stdout
    assert "chain valid: True" in run.stdout


def test_handoff_quickstart_runs_unaided(tmp_path):
    run = _run_example("handoff_quickstart.py", tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "agent A saved version 1" in run.stdout
    assert "agent B loaded objective: Draft the Q3 research memo" in run.stdout
    assert "packet pinned to state version 1" in run.stdout
    assert "Source yield data from SEC filings only" in run.stdout
    assert "Next action: Draft the memo" in run.stdout
    assert "chain valid: True" in run.stdout


def test_duplicate_and_tamper_demo_runs_unaided(tmp_path):
    run = _run_example("demo_duplicate_and_tamper.py", tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "payment committed as version 1" in run.stdout
    assert "retry returned version 1, no duplicate applied" in run.stdout
    assert "payments on record: 1" in run.stdout
    assert "same key, different payment: refused" in run.stdout
    assert "chain valid before tampering: True" in run.stdout
    assert "chain valid after tampering: False" in run.stdout
    assert "first broken row: seq 1 (hash mismatch)" in run.stdout
