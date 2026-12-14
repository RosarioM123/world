"""Unit tests for tools/verify_quickstart.py step construction.

The full fresh-venv run is a manual/CI verification (network for
the build backend, minutes of wall time); what the suite pins is
that the step plan covers install, import, both examples, and
the CLI roundtrip, with the documented output markers, and that
no step smuggles the repo onto PYTHONPATH.
"""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "verify_quickstart", ROOT / "tools" / "verify_quickstart.py"
)
assert spec and spec.loader
vq = importlib.util.module_from_spec(spec)
sys.modules["verify_quickstart"] = vq
spec.loader.exec_module(vq)


def _steps(tmp_path):
    return vq.build_steps(tmp_path / "python", tmp_path, tmp_path)


def test_step_plan_covers_install_examples_and_cli(tmp_path):
    names = [s.name for s in _steps(tmp_path)]
    assert names[0].startswith("pip install")
    assert any("quickstart.py" in n for n in names)
    assert any("demo_duplicate_and_tamper" in n for n in names)
    assert any(n.endswith("CLI update") for n in names)
    assert any(n.endswith("CLI verify") for n in names)


def test_example_steps_pin_documented_markers(tmp_path):
    steps = {s.name: s for s in _steps(tmp_path)}
    assert "chain valid: True" in steps["examples/quickstart.py"].markers
    demo = steps["examples/demo_duplicate_and_tamper.py"]
    assert any("no duplicate" in m for m in demo.markers)
    assert any("after tampering: False" in m for m in demo.markers)


def test_no_step_uses_editable_install_or_pythonpath(tmp_path):
    for step in _steps(tmp_path):
        assert "-e" not in step.argv
        assert not any("PYTHONPATH" in a for a in step.argv)
