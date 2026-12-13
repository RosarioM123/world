"""Day 31 core hardening regressions (07:00 ramp).

Each test pins a confirmed failure mode: export destroying another
world, concurrent writers bypassing invariants, stringly server
flags, dotted-key plaintext, unknown server fields dropping guards,
benchmark ground truth scoring perfect when absent, CLI import
validation order, forgeable tip verification, invariant container
skips, stale checkpoints, surrogate rejection reasons, LangGraph
adapter gaps, and Ed25519 rotation labels.
"""

import hashlib
import hmac
import json
import os
import sqlite3

import pytest

from world import InvariantViolation, World
from world.adapters import LangGraphCheckpointer
from world.benchmarks import Bench, BenchTask, run_simulated, validate_dataset
from world.cli import main as cli_main
from world.ed25519 import create_keypair
from world.invariants import (
    finite_numbers,
    monotonic,
    no_negative,
    type_stable,
)

MASTER = b"m" * 32


def _cli(store, *argv):
    return cli_main(["--dir", str(store), *argv])


def _client(tmp_path, **kw):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world.server import create_app

    kw.setdefault("allow_unauthenticated_writes", True)
    return TestClient(create_app("srv", dir=str(tmp_path), **kw))


# 1. CLI export must not destroy another world or a hardlink to one.


def test_export_refuses_other_world_db(tmp_path):
    World("src", dir=str(tmp_path)).update({"a": 1})
    other = World("other", dir=str(tmp_path))
    other.update({"b": 2})
    assert _cli(tmp_path, "export", "src", "--file", str(other.path)) == 1
    assert World("other", dir=str(tmp_path)).state() == {"b": 2}


def test_export_refuses_hardlink_to_own_db(tmp_path):
    w = World("src", dir=str(tmp_path))
    w.update({"a": 1})
    link = tmp_path / "innocent.txt"
    os.link(w.path, link)
    assert _cli(tmp_path, "export", "src", "--file", str(link)) == 1
    assert World("src", dir=str(tmp_path)).state() == {"a": 1}


def test_export_refuses_hardlink_to_other_world_db(tmp_path):
    World("src", dir=str(tmp_path)).update({"a": 1})
    other = World("other", dir=str(tmp_path))
    other.update({"b": 2})
    link = tmp_path / "copy.jsonl"
    os.link(other.path, link)
    assert _cli(tmp_path, "export", "src", "--file", str(link)) == 1
    assert World("other", dir=str(tmp_path)).state() == {"b": 2}


# 2. Concurrent writers must not bypass invariants.


def test_update_rejudges_when_state_moves_during_judgment(tmp_path):
    # Deterministic interleaving: while the outer update judges
    # n=5 against n=1, a second handle commits n=10. Judging only
    # against the stale snapshot would commit a decrease.
    fired = []

    def inv(old, new):
        if not fired:
            fired.append(True)
            World("w", dir=str(tmp_path)).update({"n": 10})
        if new["n"] < old.get("n", 0):
            raise InvariantViolation("decrease")

    World("w", dir=str(tmp_path)).update({"n": 1})
    w = World("w", dir=str(tmp_path), invariants=[inv])
    with pytest.raises(InvariantViolation):
        w.update({"n": 5})
    assert w.state() == {"n": 10}
    statuses = [h["status"] for h in w.history()]
    assert statuses == ["COMMITTED", "COMMITTED", "REJECTED"]


def test_update_rejudge_can_now_pass(tmp_path):
    fired = []

    def inv(old, new):
        if not fired:
            fired.append(True)
            World("w", dir=str(tmp_path)).update({"n": 1})
        if new["n"] < old.get("n", 0):
            raise InvariantViolation("decrease")

    World("w", dir=str(tmp_path)).update({"n": 10})
    w = World("w", dir=str(tmp_path), invariants=[inv])
    seq = w.update({"n": 5})
    assert w.state() == {"n": 5}
    assert seq == 3


# 3. Server boolean flags must be booleans.


@pytest.mark.parametrize(
    "kw",
    [
        {"allow_unauthenticated_writes": "false"},
        {"allow_unauthenticated_writes": 1},
        {"trust_forwarded_for": "false"},
        {"trust_forwarded_for": 0},
    ],
)
def test_server_flags_require_bool(tmp_path, kw):
    pytest.importorskip("fastapi")
    from world.server import create_app

    with pytest.raises(TypeError):
        create_app("srv", dir=str(tmp_path), **kw)


# 4. Encryption dotted keys and strict envelope shape.


def test_encrypt_dotted_prefix_key_raises(tmp_path):
    w = World("w", dir=str(tmp_path))
    with pytest.raises(ValueError, match="dotted"):
        w.encrypt_fields(MASTER, {"a.b": {"c": "secret"}}, ["a.b.c"])


def test_encrypt_dotted_key_alongside_nested_raises(tmp_path):
    w = World("w", dir=str(tmp_path))
    state = {"a": {"b": "nested"}, "a.b": "secret"}
    with pytest.raises(ValueError, match="dotted"):
        w.encrypt_fields(MASTER, state, ["a.b"])


def _envelope_state(tmp_path):
    w = World("w", dir=str(tmp_path))
    enc, records = w.encrypt_fields(MASTER, {"s": "secret"}, ["s"])
    w.store_field_keys(records)
    return w, enc


def test_encrypt_envelope_with_extra_key_raises(tmp_path):
    w, enc = _envelope_state(tmp_path)
    enc["s"]["note"] = "keep me"
    with pytest.raises(ValueError, match="envelope"):
        w.encrypt_fields(MASTER, enc, ["s"])


def test_encrypt_envelope_without_key_id_raises(tmp_path):
    w, enc = _envelope_state(tmp_path)
    del enc["s"]["key_id"]
    with pytest.raises(ValueError, match="envelope"):
        w.encrypt_fields(MASTER, enc, ["s"])


def test_decrypt_envelope_with_extra_key_raises_not_drops(tmp_path):
    w, enc = _envelope_state(tmp_path)
    enc["s"]["note"] = "keep me"
    with pytest.raises(ValueError, match="envelope"):
        w.decrypt_fields(MASTER, enc)


def test_decrypt_envelope_without_key_id_is_not_redacted(tmp_path):
    from world import RedactedError

    w, enc = _envelope_state(tmp_path)
    del enc["s"]["key_id"]
    with pytest.raises(ValueError, match="envelope") as exc:
        w.decrypt_fields(MASTER, enc)
    assert not isinstance(exc.value, RedactedError)


def test_redact_field_finds_dotted_key_envelope(tmp_path):
    w, enc = _envelope_state(tmp_path)
    w.update({"a.b": enc["s"]})
    receipts = w.redact_field("a.b", MASTER)
    assert len(receipts) == 1
    assert w.redaction_status(1, "a.b") == "redacted"


# 5. Server unknown fields must not drop guards.


def test_server_unknown_body_key_rejected(tmp_path):
    c = _client(tmp_path)
    c.post("/v1/update", json={"state": {"a": 1}})
    r = c.post("/v1/update", json={"state": {"a": 2}, "expected_verison": 99})
    assert r.status_code == 400
    assert World("srv", dir=str(tmp_path)).state() == {"a": 1}


def test_server_unknown_query_param_rejected(tmp_path):
    c = _client(tmp_path)
    c.post("/v1/update", json={"state": {"a": 1}})
    assert c.get("/v1/state?versoin=1").status_code == 400
    assert c.get("/v1/history?limt=1").status_code == 400
    assert c.get("/v1/verify?x=1").status_code == 400


def test_server_unknown_keys_on_checkpoint_and_resume(tmp_path):
    c = _client(tmp_path)
    c.post("/v1/update", json={"state": {"a": 1}})
    assert c.post("/v1/checkpoint", json={"name": "v1", "nme": "x"}).status_code == 400
    assert c.post("/v1/checkpoint", json={"name": "v1"}).status_code == 200
    r = c.post("/v1/resume", json={"name": "v1", "expected_verison": 99})
    assert r.status_code == 400


@pytest.mark.parametrize(
    "path",
    [
        "/v1/state?version=1_0",
        "/v1/state?version=1.0",
        "/v1/state?version=%201",
        "/v1/history?limit=1_0",
        "/v1/proposals/1_0",
        "/v1/proposals/1.0",
    ],
)
def test_server_int_params_strict(tmp_path, path):
    c = _client(tmp_path)
    c.post("/v1/update", json={"state": {"a": 1}})
    assert c.get(path).status_code == 422


def test_server_empty_idempotency_key_rejected(tmp_path):
    c = _client(tmp_path)
    r = c.post("/v1/update", json={"state": {"a": 1}, "idempotency_key": ""})
    assert r.status_code == 400
    assert World("srv", dir=str(tmp_path)).version == 0


# 6. Benchmark ground truth must carry the bench key.


def _task(bench=Bench.HANDOFF, truth=None):
    return BenchTask(
        task_id="t-1",
        bench=bench,
        domain="research",
        prompt="Continue.",
        stages=("gather", "continue"),
        ground_truth={"decisions": ["d-1"]} if truth is None else truth,
    )


@pytest.mark.parametrize(
    "truth",
    [{}, {"decision": ["d-1"]}, {"decisions": []}, {"actions": ["a-1"]}],
)
def test_validate_dataset_requires_bench_truth_key(truth):
    problems = validate_dataset([_task(truth=truth)])
    assert any("decisions" in p for p in problems)


def test_run_simulated_refuses_missing_truth():
    with pytest.raises(ValueError):
        run_simulated([_task(truth={})])
    with pytest.raises(ValueError):
        run_simulated([_task(truth={"decisions": []})])


def test_ground_truth_frozen_dict_ior_refused():
    task = _task()
    with pytest.raises(TypeError):
        task.ground_truth |= {"decisions": ["x"]}


# 7 and 8. CLI import validates up front.


def _write_import(tmp_path, lines):
    path = tmp_path / "in.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return path


def test_import_out_of_order_seq_aborts_before_import(tmp_path):
    path = _write_import(
        tmp_path,
        [
            {"type": "world", "name": "src"},
            {"seq": 2, "status": "COMMITTED", "state": {"n": 2}},
            {"seq": 1, "status": "COMMITTED", "state": {"n": 1}},
        ],
    )
    assert _cli(tmp_path, "import", "dst", "--file", str(path)) == 1
    assert World("dst", dir=str(tmp_path)).version == 0


@pytest.mark.parametrize(
    "row",
    [
        {"seq": 1, "status": "committed", "state": {"n": 1}},
        {"seq": "1", "status": "COMMITTED", "state": {"n": 1}},
        {"seq": True, "status": "COMMITTED", "state": {"n": 1}},
        {"status": "COMMITTED", "state": {"n": 1}},
        {"seq": 1, "state": {"n": 1}},
    ],
)
def test_import_bad_seq_or_status_aborts(tmp_path, row):
    path = _write_import(tmp_path, [{"type": "world", "name": "src"}, row])
    assert _cli(tmp_path, "import", "dst", "--file", str(path)) == 1
    assert World("dst", dir=str(tmp_path)).version == 0


@pytest.mark.parametrize(
    "record",
    [
        {
            "type": "field_key",
            "key_id": "",
            "seq": 1,
            "field": "s",
            "wrapped_key": "{}",
            "key_fp": "f",
            "created_at": "t",
        },
        {
            "type": "field_key",
            "key_id": "k\ud800",
            "seq": 1,
            "field": "s",
            "wrapped_key": "{}",
            "key_fp": "f",
            "created_at": "t",
        },
    ],
)
def test_import_invalid_field_key_aborts_before_versions(tmp_path, record):
    path = _write_import(
        tmp_path,
        [
            {"type": "world", "name": "src"},
            {"seq": 1, "status": "COMMITTED", "state": {"n": 1}},
            record,
        ],
    )
    assert _cli(tmp_path, "import", "dst", "--file", str(path)) == 1
    assert World("dst", dir=str(tmp_path)).version == 0


def test_import_conflicting_field_keys_abort_before_versions(tmp_path):
    base = {
        "type": "field_key",
        "key_id": "k1",
        "seq": 1,
        "field": "s",
        "wrapped_key": "{}",
        "key_fp": "f",
        "created_at": "t",
    }
    path = _write_import(
        tmp_path,
        [
            {"type": "world", "name": "src"},
            {"seq": 1, "status": "COMMITTED", "state": {"n": 1}},
            base,
            {**base, "wrapped_key": '{"other": 1}'},
        ],
    )
    assert _cli(tmp_path, "import", "dst", "--file", str(path)) == 1
    assert World("dst", dir=str(tmp_path)).version == 0


def test_cli_empty_idempotency_key_rejected(tmp_path):
    state = tmp_path / "s.json"
    state.write_text('{"a": 1}')
    rc = _cli(tmp_path, "update", "w", "--file", str(state), "--idempotency-key", "")
    assert rc == 1
    assert World("w", dir=str(tmp_path)).version == 0


# 9 and 15. Tip verification and rotation labels.


def test_verify_tip_empty_key_forgery_rejected(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    tip = w.sign_tip(b"real-key-0123456789ab")
    forged = dict(tip)
    forged["sig"] = hmac.new(
        b"", f"w:{tip['seq']}:{tip['hash']}".encode(), hashlib.sha256
    ).hexdigest()
    forged["kid"] = hashlib.sha256(b"").hexdigest()[:16]
    assert w.verify_tip(b"", forged) is False
    assert w.verify_tip("", forged) is False


def test_verify_tip_expected_kid_kidless_rejected(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    tip = w.sign_tip(b"key-0123456789abcdef", kid="label")
    kidless = {k: v for k, v in tip.items() if k != "kid"}
    assert w.verify_tip(b"key-0123456789abcdef", kidless) is True
    assert w.verify_tip(b"key-0123456789abcdef", kidless, expected_kid="label") is False


def test_verify_tip_ed25519_expected_kid_kidless_rejected(tmp_path):
    priv, pub = create_keypair()
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    tip = w.sign_tip_ed25519(priv, kid="label")
    kidless = {k: v for k, v in tip.items() if k != "kid"}
    assert w.verify_tip_ed25519(pub, kidless) is True
    assert w.verify_tip_ed25519(pub, kidless, expected_kid="label") is False
    assert w.verify_tip_ed25519(b"", tip) is False


@pytest.mark.parametrize(
    "tip",
    [
        None,
        "x",
        {},
        {"name": "w", "seq": "1", "hash": "x", "sig": "y"},
        {"name": "w", "seq": 1, "hash": 3, "sig": "y", "kid": 4},
    ],
)
def test_verify_tip_malformed_returns_false(tmp_path, tip):
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    assert w.verify_tip(b"key-0123456789abcdef", tip) is False
    _priv, pub = create_keypair()
    assert w.verify_tip_ed25519(pub, tip) is False


def test_rotation_custom_kids_verify(tmp_path):
    old_priv, old_pub = create_keypair()
    new_priv, _new_pub = create_keypair()
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    cert = w.rotate_ed25519(
        old_priv, new_priv, old_kid="old-label", new_kid="new-label"
    )
    assert w.verify_rotation_ed25519(old_pub, cert) is True
    tampered = dict(cert, new_kid="attacker-label")
    assert w.verify_rotation_ed25519(old_pub, tampered) is False


def test_verify_inclusion_authenticates_seq(tmp_path):
    w = World("w", dir=str(tmp_path))
    for i in range(3):
        w.update({"n": i})
    proof = w.inclusion_proof(2)
    assert World.verify_inclusion(proof) is True
    assert World.verify_inclusion(dict(proof, seq=3)) is False
    assert World.verify_inclusion(dict(proof, seq="2")) is False


# 10 and 11. Invariant bool bridge and container targets.


def test_monotonic_bool_bridge_rejected():
    with pytest.raises(InvariantViolation):
        monotonic("a")({"a": 10}, {"a": True})
    with pytest.raises(InvariantViolation):
        monotonic("a")({"a": True}, {"a": 0})
    monotonic("a")({"a": True}, {"a": False})


def test_invariant_container_targets_descend():
    with pytest.raises(InvariantViolation):
        type_stable("a")({"a": 1}, {"a": {}})
    with pytest.raises(InvariantViolation):
        type_stable()({"a": 1}, {"a": {}})
    with pytest.raises(InvariantViolation):
        type_stable("a")({"a": []}, {"a": {}})
    with pytest.raises(InvariantViolation):
        no_negative("a")({}, {"a": {"b": -1}})
    with pytest.raises(InvariantViolation):
        finite_numbers("a")({}, {"a": [float("inf")]})
    with pytest.raises(InvariantViolation):
        monotonic("a")({"a": {"b": 10}}, {"a": {"b": 5}})
    with pytest.raises(InvariantViolation):
        monotonic("a")({"a": [10]}, {"a": [5]})


# 12. Checkpoint pins the latest seq at pin time.


def test_checkpoint_reads_latest_inside_transaction(tmp_path, monkeypatch):
    w = World("w", dir=str(tmp_path))
    w.update({"n": 1})
    orig_connect = w._connect
    fired = []

    class Proxy:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args):
            if (
                isinstance(sql, str)
                and sql.strip().upper().startswith("BEGIN")
                and not fired
            ):
                fired.append(True)
                # A concurrent commit lands just before the pin
                # transaction opens; the checkpoint must pin it,
                # not the seq read before the transaction.
                World("w", dir=str(tmp_path)).update({"n": 2})
            return self._real.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._real, name)

    monkeypatch.setattr(w, "_connect", lambda: Proxy(orig_connect()))
    seq = w.checkpoint("cp")
    assert seq == 2
    assert w.state(checkpoint="cp") == {"n": 2}


# 13. Surrogate rejection reasons still append a REJECTED row.


def test_surrogate_rejection_reason_appends_rejected_row(tmp_path):
    def inv(old, new):
        raise InvariantViolation("bad \ud800 reason")

    w = World("w", dir=str(tmp_path), invariants=[inv])
    with pytest.raises(InvariantViolation) as exc:
        w.update({"a": 1})
    assert exc.value.seq == 1
    hist = w.history()
    assert hist[0]["status"] == "REJECTED"
    assert w.verify() is True


# 14. LangGraph adapter clean errors and lineage.


def _saver(tmp_path):
    w = World("w", dir=str(tmp_path))
    return w, LangGraphCheckpointer(w)


def test_langgraph_non_dict_configurable_clean_error(tmp_path):
    _w, saver = _saver(tmp_path)
    with pytest.raises((TypeError, ValueError)):
        saver.put({"configurable": "nope"}, {"id": "c1"})
    with pytest.raises((TypeError, ValueError)):
        saver.get_tuple({"configurable": ["x"]})
    with pytest.raises((TypeError, ValueError)):
        saver.put("nope", {"id": "c1"})


def test_langgraph_corrupt_section_list_consistent(tmp_path):
    w, saver = _saver(tmp_path)
    w.update({"langgraph_checkpoints": "corrupt"})
    with pytest.raises(TypeError):
        list(saver.list())
    with pytest.raises(TypeError):
        list(saver.list({"configurable": {"thread_id": "t"}}))


def test_langgraph_ghost_parent_rejected(tmp_path):
    _w, saver = _saver(tmp_path)
    cfg = {"configurable": {"thread_id": "t", "checkpoint_id": "ghost"}}
    with pytest.raises(ValueError, match="parent"):
        saver.put(cfg, {"id": "c1"})
    assert saver.get_tuple({"configurable": {"thread_id": "t"}}) is None


def test_langgraph_new_versions_stored_and_returned(tmp_path):
    _w, saver = _saver(tmp_path)
    saver.put(
        {"configurable": {"thread_id": "t"}},
        {"id": "c1"},
        metadata={"step": 1},
        new_versions={"channel": 3},
    )
    got = saver.get_tuple({"configurable": {"thread_id": "t"}})
    assert got["new_versions"] == {"channel": 3}
    listed = list(saver.list({"configurable": {"thread_id": "t"}}))
    assert listed[0]["new_versions"] == {"channel": 3}


# Honorable mentions: long names, stored non-dict state.


def test_world_name_too_long_clean_error(tmp_path):
    with pytest.raises(ValueError, match="name"):
        World("a" * 300, dir=str(tmp_path))


def test_stored_non_dict_state_clean_error(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"a": 1})
    with sqlite3.connect(w.path) as cx:
        cx.execute("UPDATE versions SET state = '[1, 2]' WHERE seq = 1")
    with pytest.raises(ValueError, match="object|dict"):
        w.state()
