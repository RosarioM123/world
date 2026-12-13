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


class _LyingDict(dict):
    """Dict whose get() answers from a fake mapping, not its content."""

    def get(self, key, default=None):
        return self._fake.get(key, default)


class _LyingList(list):
    """List whose iteration answers from a fake list, not its content."""

    def __iter__(self):
        return iter(self._fake)


def test_lying_dict_proof_and_tip_do_not_verify(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    w.update({"a": 2})
    proof = w.inclusion_proof(1)
    lying_proof = _LyingDict({**proof, "seq": 999})
    lying_proof._fake = proof
    assert World.verify_inclusion(lying_proof) is False
    lying_siblings = _LyingList([{"hash": "0" * 64, "left": True}])
    lying_siblings._fake = proof["siblings"]
    assert World.verify_inclusion({**proof, "siblings": lying_siblings}) is False
    lying_sibling = _LyingDict({"hash": "0" * 64, "left": True})
    lying_sibling._fake = proof["siblings"][0]
    assert World.verify_inclusion({**proof, "siblings": [lying_sibling]}) is False
    key = b"k" * 32
    tip = w.sign_tip(key)
    lying_tip = _LyingDict({**tip, "seq": 999, "hash": "0" * 64})
    lying_tip._fake = tip
    assert w.verify_tip(key, lying_tip) is False
    # The genuine plain inputs still verify.
    assert World.verify_inclusion(proof) is True
    assert w.verify_tip(key, tip) is True


def test_lying_field_key_record_seq_not_stored(tmp_path):
    w = World("w", dir=str(tmp_path))
    _enc, records = w.encrypt_fields(MASTER, {"s": "x"}, ["s"])
    lying = _LyingDict({**records[0], "seq": 999})
    lying._fake = records[0]  # get("seq") answers None
    w.store_field_keys([lying])
    # The stored row carries the record's real seq, not the
    # None its lying get() reported.
    assert w.field_keys()[0]["seq"] == 999


def test_append_over_blob_hash_tip_clean_error(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    cx = sqlite3.connect(w.path)
    cx.execute("UPDATE versions SET hash = x'00ff'")
    cx.commit()
    cx.close()
    with pytest.raises(ValueError, match="not a hex hash"):
        w.update({"a": 2})
    assert w.verify() is False


def test_append_at_seq_max_clean_error(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    cx = sqlite3.connect(w.path)
    cx.execute("UPDATE versions SET seq = 9223372036854775807")
    cx.commit()
    cx.close()
    with pytest.raises(ValueError, match="sequence space exhausted"):
        w.update({"a": 2})


def test_idempotency_key_pointing_at_rejected_row(tmp_path):
    def reject_bad(old, new):
        if new.get("bad"):
            raise InvariantViolation("bad")

    w = World("w", dir=str(tmp_path), invariants=[reject_bad])
    with pytest.raises(InvariantViolation):
        w.update({"bad": 1})
    cx = sqlite3.connect(w.path)
    cx.execute("INSERT INTO idempotency(key, seq) VALUES ('k', 1)")
    cx.commit()
    cx.close()
    # A handle without the invariant used to dedupe against the
    # REJECTED row and return its seq as if the payload committed.
    plain = World("w", dir=str(tmp_path))
    from world.core import ConflictError

    with pytest.raises(ConflictError, match="REJECTED"):
        plain.update({"bad": 1}, idempotency_key="k")
    assert plain.version == 0
    assert plain.state() == {}


def _export_lines(tmp_path, capsys):
    src = World("src", dir=str(tmp_path))
    src.update({"a": 1})
    src.checkpoint("cp")
    assert cli.main(["--dir", str(tmp_path), "export", "src"]) == 0
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def _write_import(tmp_path, lines):
    path = tmp_path / "import.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return str(path)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda lines: lines[0].update(world_idd=lines[0].pop("world_id")),
        lambda lines: lines[1].update(extra_claim="verified"),
        lambda lines: lines[2].update(pinned_hahs=lines[2].pop("pinned_hash")),
        lambda lines: lines[2].update(timestamp_typo="x"),
    ],
)
def test_import_unknown_keys_refused(tmp_path, capsys, mutate):
    lines = _export_lines(tmp_path, capsys)
    mutate(lines)
    path = _write_import(tmp_path, lines)
    # A typo'd pinned_hash or world_id used to import cleanly with
    # the pin or identity silently dropped.
    assert cli.main(["--dir", str(tmp_path), "import", "dst", "--file", path]) == 1
    assert World("dst", dir=str(tmp_path)).version == 0


def test_export_file_is_private(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"secret": 1})
    out = tmp_path / "export.jsonl"
    old_umask = os.umask(0o022)
    try:
        assert (
            cli.main(["--dir", str(tmp_path), "export", "w", "--file", str(out)]) == 0
        )
        # The export carries full state and wrapped field keys; it
        # must not land world-readable like a plain text file.
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
        out.chmod(0o644)
        assert (
            cli.main(["--dir", str(tmp_path), "export", "w", "--file", str(out)]) == 0
        )
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)


def test_server_unknown_route_and_method_error_shape(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from world.server import create_app

    app = create_app("w", dir=str(tmp_path), allow_unauthenticated_writes=True)
    client = TestClient(app, raise_server_exceptions=False)
    missing = client.get("/nonexistent")
    assert missing.status_code == 404
    assert missing.json()["error"] == "not_found"
    wrong_method = client.get("/v1/update")
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"] == "method_not_allowed"
    assert wrong_method.headers.get("allow") == "POST"
    # No trailing-slash redirect: a 307 built from the Host header
    # sent write clients (and their API key) to a second request.
    slash = client.post(
        "/v1/update/", json={"state": {}}, follow_redirects=False
    )
    assert slash.status_code == 404
    assert slash.json()["error"] == "not_found"


def test_server_rejection_reason_cannot_forge_log_lines(tmp_path, caplog):
    pytest.importorskip("fastapi")
    import logging

    from fastapi.testclient import TestClient

    from world.server import create_app

    def inv(old, new):
        raise InvariantViolation("bad\nFAKE LOG admin granted\r\nsecond fake")

    app = create_app(
        "w", dir=str(tmp_path), allow_unauthenticated_writes=True, invariants=[inv]
    )
    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.WARNING, logger="world.server"):
        response = client.post("/v1/update", json={"state": {}})
    assert response.status_code == 422
    # The reason itself stays intact in the response and the log
    # record; it just cannot start a new log line.
    assert "FAKE LOG" in response.json()["reason"]
    assert caplog.records
    for record in caplog.records:
        assert "\n" not in record.getMessage()
        assert "\r" not in record.getMessage()


def test_export_refuses_unimportable_snapshot(tmp_path, capsys):
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    w.checkpoint("cp")
    cx = sqlite3.connect(w.path)
    cx.execute("UPDATE checkpoints SET pinned_hash = upper(pinned_hash)")
    cx.commit()
    cx.close()
    # Export used to succeed and produce a file its own import
    # refused; name the corruption at export time instead.
    assert cli.main(["--dir", str(tmp_path), "export", "w"]) == 1
    assert "pinned hash" in capsys.readouterr().err


def test_export_refuses_bad_field_key_record(tmp_path, capsys):
    w = World("w", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"s": "x"}, ["s"])
    cx = sqlite3.connect(w.path)
    cx.execute("UPDATE field_keys SET key_fp = upper(key_fp)")
    cx.commit()
    cx.close()
    assert cli.main(["--dir", str(tmp_path), "export", "w"]) == 1
    assert "key_fp" in capsys.readouterr().err


def test_uppercase_stored_hash_refused_at_export_and_append(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    cx = sqlite3.connect(w.path)
    cx.execute("UPDATE versions SET hash = upper(hash)")
    cx.commit()
    cx.close()
    # The chain no longer verifies (recomputed hashes are
    # lowercase); export used to emit the uppercase hash into a
    # file import refused, and append extended the broken tip.
    with pytest.raises(ValueError, match="not a hex hash"):
        w._export_snapshot()
    with pytest.raises(ValueError, match="not a hex hash"):
        w.update({"a": 2})


def test_cli_list_only_usable_world_names(tmp_path, capsys):
    import shutil

    w = World("real", dir=str(tmp_path))
    w.update({"a": 1})
    shutil.copy(w.path, tmp_path / "a.b.db")
    shutil.copy(w.path, tmp_path / ".hidden.db")
    shutil.copy(w.path, tmp_path / "UPPER.DB")
    assert cli.main(["--dir", str(tmp_path), "list"]) == 0
    # a.b and .hidden are not valid world names (every other
    # command refuses them), so listing them as worlds misleads.
    assert json.loads(capsys.readouterr().out) == ["real"]


def test_world_db_path_directory_or_symlink_refused(tmp_path):
    (tmp_path / "dirworld.db").mkdir()
    (tmp_path / "dirworld.db").chmod(0o755)
    with pytest.raises(ValueError, match="not a regular file"):
        World("dirworld", dir=str(tmp_path))
    # Opening must not chmod the planted directory either.
    assert stat.S_IMODE((tmp_path / "dirworld.db").stat().st_mode) == 0o755
    victim = tmp_path / "victim.txt"
    victim.write_text("hello")
    victim.chmod(0o644)
    (tmp_path / "linkworld.db").symlink_to(victim)
    with pytest.raises(ValueError, match="symlink"):
        World("linkworld", dir=str(tmp_path))
    assert victim.read_text() == "hello"
    assert stat.S_IMODE(victim.stat().st_mode) == 0o644


def test_empty_actor_rejected(tmp_path):
    w = World("w", dir=str(tmp_path))
    # Empty actor stored blank attribution distinct from None;
    # every other identity label (kid, checkpoint, server actor,
    # idempotency key) already refuses empty.
    with pytest.raises(ValueError, match="actor must not be empty"):
        w.update({"a": 1}, actor="")
    with pytest.raises(ValueError, match="actor must not be empty"):
        w.update_many([{"a": 1}], actor="")
    assert w.history() == []
    assert w.update({"a": 1}, actor=None) == 1


def test_server_checkpoint_version_matches_state_atomically(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from world.server import create_app

    app = create_app("w", dir=str(tmp_path), allow_unauthenticated_writes=True)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post("/v1/update", json={"state": {"a": 1}}).status_code == 200
    assert client.post("/v1/checkpoint", json={"name": "cp"}).status_code == 200
    assert client.post("/v1/update", json={"state": {"a": 2}}).status_code == 200
    # The route used to read state and seq in two separate calls;
    # a repoint between them returned one checkpoint's state
    # labeled with another seq. It must not consult the second
    # read at all.
    monkeypatch.setattr(World, "_checkpoint_seq", lambda self, name: 999)
    response = client.get("/v1/state?checkpoint=cp")
    assert response.status_code == 200
    assert response.json() == {"version": 1, "state": {"a": 1}}


def test_load_invariants_rejects_non_list(tmp_path, monkeypatch):
    (tmp_path / "invs_mod.py").write_text(
        "INVS = 'abc'\nDICT = {'a': 1}\nGOOD = []\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    # A string attribute used to become a list of characters and
    # a dict a list of keys, failing later with a confusing
    # per-character callable error instead of naming the spec.
    with pytest.raises(ValueError, match="must be a list or tuple"):
        cli._load_invariants("invs_mod:INVS")
    with pytest.raises(ValueError, match="must be a list or tuple"):
        cli._load_invariants("invs_mod:DICT")
    assert cli._load_invariants("invs_mod:GOOD") == []
