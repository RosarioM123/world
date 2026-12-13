"""Day 32 13:00 probe A regressions: core, server, cli.

Each test pins a bug confirmed by live probing before the fix:
empty storage dir landing in cwd, lying dict/list subclasses in
verification inputs, append over a tampered tip, idempotency dedupe
returning a REJECTED seq, import unknown-key typos, world-readable
export files, server error-shape and log-injection gaps, export
snapshots that import refuses, unusable names from cli list, a
symlinked or directory database path, empty actor attribution, and
the checkpoint state/version race in the HTTP layer.
"""

import json
import os
import sqlite3
import stat

import pytest

from world import cli
from world.core import InvariantViolation, World

MASTER = b"m" * 32


def test_empty_dir_rejected_not_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="dir must not be empty"):
        World("w", dir="")
    assert list(tmp_path.iterdir()) == []
    monkeypatch.setenv("WORLD_DIR", "")
    with pytest.raises(ValueError, match="dir must not be empty"):
        World("w")
    assert cli.main(["--dir", "", "list"]) == 1
    assert list(tmp_path.iterdir()) == []
