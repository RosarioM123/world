"""Day 31 13:00 ramp, area A: regression tests for probe findings."""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from world import fieldcrypto
from world.adapters import LangGraphCheckpointer, LettaMemoryAdapter
from world.cli import _envelope_key_ids
from world.cli import main as cli_main
from world.core import ConflictError, IdempotencyConflictError, World
from world.ed25519 import create_keypair
from world.invariants import monotonic, no_negative, respect_locks
from world.server import create_app

MASTER = b"m" * 32


def _world(tmp_path, name="w", **kw):
    return World(name, dir=str(tmp_path), **kw)


def _tamper(tmp_path, sql, name="w"):
    cx = sqlite3.connect(tmp_path / f"{name}.db")
    cx.execute(sql)
    cx.commit()
    cx.close()


# --- invariants -------------------------------------------------------


@pytest.mark.parametrize("strict", ["false", 1, None])
def test_monotonic_strict_must_be_bool(strict):
    # strict="false" is truthy, so it silently enabled strict mode.
    with pytest.raises(TypeError, match="strict must be a bool"):
        monotonic("a", strict=strict)


def test_invariant_paths_reject_surrogates_at_construction():
    with pytest.raises(ValueError, match="lone surrogates"):
        no_negative("a\ud800")
    with pytest.raises(ValueError, match="lone surrogates"):
        respect_locks("locks\ud800")


# --- fieldcrypto ------------------------------------------------------


def test_decrypt_rejects_short_master_key():
    env = fieldcrypto.encrypt(MASTER, b"hello", b"aad")
    with pytest.raises(ValueError, match="at least 16 bytes"):
        fieldcrypto.decrypt(b"x", env, b"aad")
    with pytest.raises(ValueError, match="at least 16 bytes"):
        fieldcrypto.decrypt(b"", env, b"aad")


def test_decrypt_fields_rejects_short_master_key(tmp_path):
    w = _world(tmp_path)
    with pytest.raises(ValueError, match="at least 16 bytes"):
        w.decrypt_fields(b"short", {"a": 1})


# --- adapters: input validation --------------------------------------


@pytest.mark.parametrize("actor", [123, "", "a\ud800"])
def test_adapter_actor_validated_at_construction(tmp_path, actor):
    w = _world(tmp_path)
    with pytest.raises((TypeError, ValueError), match="actor"):
        LangGraphCheckpointer(w, actor=actor)
    with pytest.raises((TypeError, ValueError), match="actor"):
        LettaMemoryAdapter(w, actor=actor)


def test_letta_get_block_validates_label(tmp_path):
    memory = LettaMemoryAdapter(_world(tmp_path))
    with pytest.raises(TypeError, match="block label"):
        memory.get_block([])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="block label"):
        memory.get_block(123)  # type: ignore[arg-type]


def test_letta_import_mixed_type_keys_clean_error(tmp_path):
    memory = LettaMemoryAdapter(_world(tmp_path))
    with pytest.raises(ValueError, match="unknown keys"):
        memory.import_blocks([{1: "x", "y": 2, "label": "a", "value": "v"}])


def test_adapter_ids_reject_surrogates_with_named_error(tmp_path):
    w = _world(tmp_path)
    cp = LangGraphCheckpointer(w)
    with pytest.raises(ValueError, match="checkpoint id"):
        cp.put({"configurable": {"thread_id": "t"}}, {"id": "x\ud800"})
    with pytest.raises(ValueError, match="thread_id"):
        cp.put({"configurable": {"thread_id": "t\ud800"}}, {"id": "a"})
    memory = LettaMemoryAdapter(w)
    with pytest.raises(ValueError, match="block label"):
        memory.put_block("s\ud800", "v")
    with pytest.raises(ValueError, match="block value"):
        memory.put_block("s", "v\ud800")


# --- adapters: corrupt stored sections --------------------------------


def test_letta_corrupt_block_rejected_on_read(tmp_path):
    w = _world(tmp_path)
    w.update({"letta_memory_blocks": {"a": {"label": "b", "value": 123, "limit": "x"}}})
    memory = LettaMemoryAdapter(w)
    with pytest.raises(TypeError, match="malformed memory block"):
        memory.list_blocks()
    with pytest.raises(TypeError, match="malformed memory block"):
        memory.get_block("a")


@pytest.mark.parametrize(
    "record",
    [
        {"checkpoint": {"id": "a"}, "metadata": "junk"},
        {"checkpoint": {"id": "a"}, "new_versions": [1]},
        {"checkpoint": {"id": "a"}, "parent_checkpoint_id": 123},
        {"checkpoint": {}},
        {"checkpoint": {"id": ""}},
    ],
)
def test_langgraph_corrupt_record_rejected_on_read(tmp_path, record):
    w = _world(tmp_path)
    w.update({"langgraph_checkpoints": {"t": [record]}})
    cp = LangGraphCheckpointer(w)
    with pytest.raises(TypeError, match="malformed checkpoint record"):
        cp.get_tuple({"configurable": {"thread_id": "t"}})


def test_langgraph_duplicate_checkpoint_ids_rejected_on_read(tmp_path):
    w = _world(tmp_path)
    w.update(
        {
            "langgraph_checkpoints": {
                "t": [{"checkpoint": {"id": "a"}}, {"checkpoint": {"id": "a"}}]
            }
        }
    )
    cp = LangGraphCheckpointer(w)
    with pytest.raises(TypeError, match="duplicate checkpoint id"):
        list(cp.list({"configurable": {"thread_id": "t"}}))


# --- adapters: checkpoint namespaces ----------------------------------


def test_langgraph_checkpoint_ns_isolates_namespaces(tmp_path):
    cp = LangGraphCheckpointer(_world(tmp_path))
    out1 = cp.put(
        {"configurable": {"thread_id": "t", "checkpoint_ns": "ns1"}},
        {"id": "a", "v": 1},
    )
    cp.put(
        {"configurable": {"thread_id": "t", "checkpoint_ns": "ns2"}},
        {"id": "b", "v": 2},
    )
    assert out1["configurable"]["checkpoint_ns"] == "ns1"
    got = cp.get_tuple({"configurable": {"thread_id": "t", "checkpoint_ns": "ns1"}})
    assert got["checkpoint"]["id"] == "a"
    assert got["config"]["configurable"]["checkpoint_ns"] == "ns1"
    listed = list(cp.list({"configurable": {"thread_id": "t", "checkpoint_ns": "ns1"}}))
    assert [item["checkpoint"]["id"] for item in listed] == ["a"]
    # The default namespace is a separate, empty lineage.
    assert cp.get_tuple({"configurable": {"thread_id": "t"}}) is None
    # list() with no config covers every namespace.
    all_ids = sorted(item["checkpoint"]["id"] for item in cp.list())
    assert all_ids == ["a", "b"]


def test_langgraph_delete_thread_clears_all_namespaces(tmp_path):
    cp = LangGraphCheckpointer(_world(tmp_path))
    cp.put({"configurable": {"thread_id": "t", "checkpoint_ns": "ns1"}}, {"id": "a"})
    cp.put({"configurable": {"thread_id": "t"}}, {"id": "b"})
    cp.put(
        {"configurable": {"thread_id": "other", "checkpoint_ns": "ns1"}}, {"id": "c"}
    )
    cp.delete_thread("t")
    assert (
        cp.get_tuple({"configurable": {"thread_id": "t", "checkpoint_ns": "ns1"}})
        is None
    )
    assert cp.get_tuple({"configurable": {"thread_id": "t"}}) is None
    kept = cp.get_tuple(
        {"configurable": {"thread_id": "other", "checkpoint_ns": "ns1"}}
    )
    assert kept["checkpoint"]["id"] == "c"


def test_langgraph_checkpoint_ns_must_be_string(tmp_path):
    cp = LangGraphCheckpointer(_world(tmp_path))
    with pytest.raises((TypeError, ValueError), match="checkpoint_ns"):
        cp.put({"configurable": {"thread_id": "t", "checkpoint_ns": 3}}, {"id": "a"})


# --- core: clean errors at boundaries ---------------------------------


def test_state_checkpoint_surrogate_is_value_error(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1})
    with pytest.raises(ValueError, match="lone surrogates"):
        w.state(checkpoint="x\ud800")
    with pytest.raises(ValueError, match="lone surrogates"):
        w.resume("x\ud800")


@pytest.mark.parametrize("bad_dir", [123, b"/tmp"])
def test_world_dir_type_checked(tmp_path, bad_dir):
    with pytest.raises(TypeError, match="dir must be"):
        World("x", dir=bad_dir)


def test_world_dir_surrogate_is_value_error(tmp_path):
    with pytest.raises(ValueError, match="lone surrogates"):
        World("x", dir="/tmp/\ud800")


def test_sign_tip_surrogate_key_is_value_error(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1})
    with pytest.raises(ValueError, match="lone surrogates"):
        w.sign_tip("k\ud800")
    with pytest.raises(ValueError, match="lone surrogates"):
        w.verify_tip("k\ud800", w.sign_tip(b"k" * 32))


def test_update_many_rejects_dict_and_string_states(tmp_path):
    w = _world(tmp_path)
    with pytest.raises(TypeError, match="states must not be"):
        w.update_many({"a": 1})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="states must not be"):
        w.update_many("abc")  # type: ignore[arg-type]


def test_store_field_keys_seq_range_checked_even_when_empty(tmp_path):
    w = _world(tmp_path)
    for bad in (0, -1, 10**30):
        with pytest.raises(ValueError, match="seq must be between"):
            w.store_field_keys([], seq=bad)


def test_idempotency_orphan_reports_missing_row(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1}, idempotency_key="k1")
    _tamper(tmp_path, "UPDATE idempotency SET seq = 999")
    with pytest.raises(ConflictError, match="missing") as excinfo:
        w.update({"a": 1}, idempotency_key="k1")
    assert not isinstance(excinfo.value, IdempotencyConflictError)


# --- core: field paths with empty segments ----------------------------


def test_encrypt_fields_rejects_empty_field(tmp_path):
    w = _world(tmp_path)
    with pytest.raises(ValueError, match="field must not be empty"):
        w.encrypt_fields(MASTER, {"": "secret"}, [""])


def test_redact_field_with_leading_empty_segment(tmp_path):
    w = _world(tmp_path)
    seq = w.update_encrypted(MASTER, {"": {"a": "secret"}}, [".a"])
    assert w.redaction_status(seq, ".a") == "active"
    receipts = w.redact_field(".a", MASTER)
    assert len(receipts) == 1
    assert w.redaction_status(seq, ".a") == "redacted"


def test_cli_envelope_scan_leading_empty_segment():
    env = {"__enc": "world-enc-v2", "key_id": "k1"}
    assert _envelope_key_ids({"": {"a": env}}) == [(".a", "k1")]


# --- core: corrupt stored rows on read paths --------------------------


def test_blame_rejects_blob_metadata(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1})
    w.update({"a": 2})
    _tamper(tmp_path, "UPDATE versions SET actor = X'00FF' WHERE seq = 2")
    with pytest.raises(ValueError, match="stored actor is not text"):
        w.blame("a")


def test_sign_and_checkpoint_reject_blob_tip_hash(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1})
    _tamper(tmp_path, "UPDATE versions SET hash = X'00FF'")
    with pytest.raises(ValueError, match="tip hash"):
        w.sign_tip(b"k" * 32)
    sk, _pk = create_keypair()
    with pytest.raises(ValueError, match="tip hash"):
        w.sign_tip_ed25519(sk)
    with pytest.raises(ValueError, match="tip hash"):
        w.checkpoint("cp")
    assert w.checkpoints() == []


# --- CLI ---------------------------------------------------------------


def test_cli_huge_digit_ints_are_clean(tmp_path, capsys):
    w = _world(tmp_path)
    w.update({"a": 1})
    huge = "9" * 5000
    assert cli_main(["--dir", str(tmp_path), "history", "w", "--limit", huge]) == 0
    assert cli_main(["--dir", str(tmp_path), "state", "w", "--version", huge]) == 1
    assert cli_main(["--dir", str(tmp_path), "proposal", "w", huge]) == 1
    assert cli_main(["--dir", str(tmp_path), "--max-input-bytes", huge, "list"]) == 0
    capsys.readouterr()


def test_cli_huge_port_error_is_short(tmp_path, capsys):
    with pytest.raises(SystemExit):
        cli_main(["--dir", str(tmp_path), "serve", "w", "--port", "9" * 5000])
    err = capsys.readouterr().err
    assert "port must be between" in err
    assert len(err) < 500


def _import_file(tmp_path, lines):
    path = tmp_path / "imp.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def test_cli_import_rejects_duplicate_or_late_header(tmp_path, capsys):
    w = _world(tmp_path, name="dst")
    w.update({"keep": True})
    row = json.dumps({"seq": 1, "status": "COMMITTED", "state": {"a": 1}})
    header = json.dumps({"type": "world", "name": "src"})
    for lines in ([header, header, row], [row, header]):
        path = _import_file(tmp_path, lines)
        assert cli_main(["--dir", str(tmp_path), "import", "dst", "--file", path]) == 1
    assert w.version == 1
    capsys.readouterr()


def test_cli_import_rejects_surrogate_header_name(tmp_path, capsys):
    w = _world(tmp_path, name="dst")
    w.update({"keep": True})
    row = json.dumps({"seq": 1, "status": "COMMITTED", "state": {"a": 1}})
    path = _import_file(tmp_path, ['{"type": "world", "name": "src\\ud800"}', row])
    assert cli_main(["--dir", str(tmp_path), "import", "dst", "--file", path]) == 1
    assert w.version == 1
    capsys.readouterr()


# --- server ------------------------------------------------------------


def test_server_duplicate_query_params_rejected(tmp_path):
    app = create_app("srv", dir=str(tmp_path), api_key="secret")
    client = TestClient(app, raise_server_exceptions=False)
    client.post("/v1/update", json={"state": {"a": 1}}, headers={"x-api-key": "secret"})
    resp = client.get("/v1/state?version=1&version=1")
    assert resp.status_code == 400
    assert "duplicate" in resp.text
    assert client.get("/v1/history?limit=1&limit=2").status_code == 400


def test_server_empty_forwarded_for_falls_back_to_client_ip(tmp_path):
    app = create_app(
        "srv",
        dir=str(tmp_path),
        api_key="secret",
        trust_forwarded_for=True,
        write_limit_per_min=1,
    )
    client = TestClient(app, raise_server_exceptions=False)
    headers = {"x-api-key": "secret", "x-forwarded-for": ", 2.2.2.2"}
    assert (
        client.post("/v1/update", json={"state": {"a": 1}}, headers=headers).status_code
        == 200
    )
    # No forwarded header: same client IP bucket as the fallback above.
    resp = client.post(
        "/v1/update", json={"state": {"a": 2}}, headers={"x-api-key": "secret"}
    )
    assert resp.status_code == 429


@pytest.mark.parametrize(
    "kw", [{"actor": ""}, {"actor": "x\ud800"}, {"api_key": "x\ud800"}]
)
def test_server_config_rejects_unusable_actor_or_key(tmp_path, kw):
    with pytest.raises(ValueError):
        create_app("srv", dir=str(tmp_path), **kw)
