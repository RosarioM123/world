"""The README's python blocks are the first thing a new developer
runs, so they are executed here exactly as printed, in order, in
one fresh WORLD_DIR (the handoff blocks share a world name on
purpose: Agent B loads what Agent A wrote). Documented output in
the block comments is pinned, so a behavior change that makes the
README lie fails this test instead of a reader's first session.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _readme_python_blocks() -> list[str]:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    return re.findall(r"```python\n(.*?)```", text, re.DOTALL)


def test_readme_python_blocks_run_as_printed(tmp_path):
    blocks = _readme_python_blocks()
    # Quickstart, Agent A, Agent B, typed handoff. If a block is
    # added or removed, update this count and the pins below.
    assert len(blocks) == 4
    env = dict(os.environ)
    env["WORLD_DIR"] = str(tmp_path / "worlds")
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    outputs = []
    for block in blocks:
        run = subprocess.run(
            [sys.executable, "-c", block],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )
        assert run.returncode == 0, run.stdout + run.stderr
        outputs.append(run.stdout)
    # Quickstart: state print (keys sorted in storage) and verify,
    # as documented in the block comments.
    assert "{'done': False, 'task': 'draft memo'}" in outputs[0]
    assert "True" in outputs[0]
    # Agent A: the rejected overspend, seq and reason.
    assert "2 no_negative: budget = -500" in outputs[1]
    # Agent B: version, decision, and the three-row verdict log.
    assert "1 COMMITTED agent-a - phase 1 findings" in outputs[2]
    assert "2 REJECTED agent-a - REJECTED: no_negative: budget = -500" in outputs[2]
    assert "3 COMMITTED agent-b - picking up phase 2" in outputs[2]
