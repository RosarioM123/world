"""Day 32 16:00 probe A regressions: subclass lies, Merkle trust,
leading-zero invariant paths, CLI empty-string traps."""

import sqlite3

import pytest

from world import World
from world.cli import main as cli_main
from world.invariants import InvariantViolation, monotonic, type_stable


class EvilKey(str):
    def __hash__(self):
        return 12345


def test_lying_hash_key_cannot_forge_reserved_actors(tmp_path):
    w = World("w", dir=str(tmp_path))
    with pytest.raises(ValueError):
        w.update({EvilKey("actors"): {"mallory": {"role": "admin"}}})
    assert w.state() == {}


def test_duplicate_key_via_lying_hash_rejected_not_bricked(tmp_path):
    w = World("w", dir=str(tmp_path))
    with pytest.raises(ValueError):
        w.update({"a": 1, EvilKey("a"): 2})
    # The ledger must stay usable.
    w.update({"a": 3})
    assert w.state() == {"a": 3}
    assert w.verify()


def test_lying_scalar_subclasses_judged_as_committed_values(tmp_path):
    class QuietStr(str):
        def __bool__(self):
            return False

    class SmallInt(int):
        def __gt__(self, other):
            return False

    def inv(old, new):
        if new.get("bad"):
            raise InvariantViolation("bad set")
        if new.get("balance", 0) > 100:
            raise InvariantViolation("balance cap")

    w = World("w", dir=str(tmp_path), invariants=[inv])
    with pytest.raises(InvariantViolation):
        w.update({"bad": QuietStr("yes"), "balance": SmallInt(999999)})
    assert w.state() == {}


def test_merkle_root_refuses_tampered_row_content(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"balance": 100})
    w.update({"balance": 200})
    root = w.merkle_root()
    assert w.inclusion_proof(1)["root"] == root
    cx = sqlite3.connect(w.path)
    cx.execute(
        "UPDATE versions SET state='{\"balance\":999999}' WHERE seq=1"
    )
    cx.commit()
    cx.close()
    assert not w.verify()
    with pytest.raises(ValueError):
        w.merkle_root()
    with pytest.raises(ValueError):
        w.inclusion_proof(1)


def test_leading_zero_index_part_not_bypassed_by_restructure():
    with pytest.raises(InvariantViolation):
        monotonic("a.01")({"a": {"01": 10}}, {"a": [0, 0]})
    with pytest.raises(InvariantViolation):
        type_stable("a.01")({"a": {"01": "x"}}, {"a": [0, 123]})
    # No false positive when the value genuinely holds.
    monotonic("a.01")({"a": {"01": 10}}, {"a": [0, 10]})


def test_cli_export_empty_file_flag_refused(tmp_path, capsys):
    assert cli_main(["--dir", str(tmp_path), "update", "w", "--json", '{"a": 1}']) == 0
    capsys.readouterr()
    rc = cli_main(["--dir", str(tmp_path), "export", "w", "--file", ""])
    out = capsys.readouterr().out
    assert rc != 0
    assert '"a": 1' not in out and '"a":1' not in out


def test_cli_jsonl_literal_u2028_accepted(tmp_path):
    payload = tmp_path / "in.jsonl"
    payload.write_text(
        '{"note": "a\u2028b"}\n{"note": "c"}\n', encoding="utf-8"
    )
    rc = cli_main(
        [
            "--dir",
            str(tmp_path),
            "update-many",
            "w",
            "--file",
            str(payload),
        ]
    )
    assert rc == 0
