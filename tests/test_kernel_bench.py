"""Kernel recall bench tool: metrics shape and CLI flags."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from world.memory import HashEmbedder

_TOOL = Path(__file__).resolve().parents[1] / "tools" / "bench_kernel_recall.py"
_spec = importlib.util.spec_from_file_location("bench_kernel_recall", _TOOL)
assert _spec is not None and _spec.loader is not None
bench_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench_tool)


def test_bench_reports_recall_mrr_and_latency():
    metrics = bench_tool.bench(HashEmbedder())
    assert metrics["queries"] == len(bench_tool.QUERIES)
    assert 0.0 <= metrics["recall@1"] <= metrics["recall@3"]
    assert metrics["recall@3"] <= metrics["recall@5"] <= 1.0
    assert 0.0 <= metrics["mrr"] <= 1.0
    assert metrics["mean_latency_ms"] >= 0.0


def test_bench_cli_hash_only_json(capsys):
    assert bench_tool.main(["--hash-only", "--json"]) == 0
    results = json.loads(capsys.readouterr().out)
    assert set(results) == {"hash+lexical"}
    assert "mrr" in results["hash+lexical"]


def test_kernel_demo_offline_runs_and_accepts():
    import subprocess
    import sys

    demo = (
        Path(__file__).resolve().parents[1]
        / "examples" / "kernel_free_demo.py"
    )
    proc = subprocess.run(
        [sys.executable, str(demo), "--offline"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert '"accepted": true' in proc.stdout
    assert "memory ledger verifies: True" in proc.stdout
