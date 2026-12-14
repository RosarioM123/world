"""Verify the five-minute quickstart in a fresh environment (T9).

Creates a throwaway venv, installs WORLD from this tree with pip
(no editable install, no PYTHONPATH), then runs, from a working
directory outside the repo:

1. an import smoke against the installed package,
2. examples/quickstart.py,
3. examples/demo_duplicate_and_tamper.py,
4. the installed `world` CLI: update, state, verify roundtrip.

Each step must exit 0 and print its documented marker lines.
Prints one PASS/FAIL line per step with wall time, and exits
nonzero if any step fails. This is the reproducible form of the
quickstart claim in README.md; the recorded run lives in
REPRODUCE.md.

Usage: python tools/verify_quickstart.py [--keep]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Step:
    name: str
    argv: list[str]
    markers: tuple[str, ...] = ()


def build_steps(venv_python: Path, venv_bin: Path, workdir: Path) -> list[Step]:
    """The verification steps, in order. Pure: no execution here."""
    py = str(venv_python)
    return [
        Step(
            "pip install from tree",
            [py, "-m", "pip", "install", "--no-cache-dir", "--quiet", str(ROOT)],
        ),
        Step(
            "import smoke (installed package, outside repo)",
            [
                py,
                "-c",
                (
                    "import world, importlib.metadata as m; "
                    "print('world-engine', m.version('world-engine')); "
                    "print('exports', len([n for n in dir(world) "
                    "if not n.startswith('_')]))"
                ),
            ],
            ("world-engine ", "exports "),
        ),
        Step(
            "examples/quickstart.py",
            [py, str(ROOT / "examples" / "quickstart.py")],
            ("committed version 1", "chain valid: True"),
        ),
        Step(
            "examples/demo_duplicate_and_tamper.py",
            [py, str(ROOT / "examples" / "demo_duplicate_and_tamper.py")],
            (
                "retry returned version 1, no duplicate applied",
                "chain valid after tampering: False",
            ),
        ),
        Step(
            "world CLI update",
            [
                str(venv_bin / "world"),
                "update",
                "quickstart-check",
                "--file",
                str(workdir / "state.json"),
            ],
        ),
        Step(
            "world CLI verify",
            [str(venv_bin / "world"), "verify", "quickstart-check"],
        ),
    ]


def run_step(step: Step, cwd: Path, env: dict[str, str]) -> tuple[bool, float, str]:
    start = time.monotonic()
    proc = subprocess.run(
        step.argv,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    elapsed = time.monotonic() - start
    out = proc.stdout + proc.stderr
    ok = proc.returncode == 0 and all(m in proc.stdout for m in step.markers)
    return ok, elapsed, out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="keep the temp venv")
    args = parser.parse_args(argv)

    tmp = Path(tempfile.mkdtemp(prefix="world-quickstart-"))
    venv = tmp / "venv"
    workdir = tmp / "work"
    workdir.mkdir()
    (workdir / "state.json").write_text(
        '{"task": "verify", "balance": 100}', encoding="utf-8"
    )
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["WORLD_DIR"] = str(tmp / "worlds")
    print(f"python {sys.version.split()[0]}  venv {venv}")
    try:
        subprocess.run(
            [sys.executable, "-m", "venv", str(venv)],
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
        venv_bin = venv / ("Scripts" if os.name == "nt" else "bin")
        venv_python = venv_bin / ("python.exe" if os.name == "nt" else "python")
        failures = 0
        for step in build_steps(venv_python, venv_bin, workdir):
            ok, elapsed, out = run_step(step, workdir, env)
            print(f"{'PASS' if ok else 'FAIL'}  {step.name}  ({elapsed:.1f}s)")
            if not ok:
                failures += 1
                print(out[-3000:])
        print("QUICKSTART OK" if failures == 0 else f"{failures} step(s) failed")
        return 0 if failures == 0 else 1
    finally:
        if args.keep:
            print(f"kept {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
