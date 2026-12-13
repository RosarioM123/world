"""Day 31 13:00 ramp regressions, area B (transactions and friends).

Each test pins a confirmed failure found by adversarial probing:
type-confused ids leaking raw errors, huge integers crashing
finite checks, stale review evidence, a verification callback
re-invoked on write contention, saga compensation claiming
success while steps were still live, a saga step masquerading as
its own compensation, record-key collisions orphaning steps or
wedging compensation, registry replacement erasing signed-event
attribution, and non-canonical encodings handled inconsistently.
"""

from __future__ import annotations

import sqlite3

import pytest

from world import World, actors, ed25519, receipts, sagas
from world import signed_events as se
from world import transactions as tx


@pytest.fixture()
def world(tmp_path):
    return World("ramp1pm-tx", dir=tmp_path)


def _drive(world, tx_id):
    tx.authorize(world, tx_id, actor="a")
    key = tx.begin_execution(world, tx_id, actor="a")
    tx.record_observation(world, tx_id, {"idempotency_key": key, "ok": 1}, actor="a")
    tx.verify(world, tx_id, lambda r, p: True, actor="a")
    tx.commit(world, tx_id, actor="a")


def _propose_drive(world, tx_id, payload=None):
    tx.propose(world, tx_id, "pay", payload or {}, actor="a")
    _drive(world, tx_id)


def _tamper(world, key, record_id, record):
    doc, version = world.read()
    doc[key] = {**doc.get(key, {}), record_id: record}
    world.update(doc, actor="tamper", expected_version=version, _allow_reserved={"transactions", "sagas"})


def _saga(world, saga_id="sg", ids=("a0", "a1", "a2")):
    steps = [
        {
            "tx_id": tid,
            "kind": f"step-{tid}",
            "payload": {},
            "compensation": {"kind": f"undo-{tid}", "payload": {}},
        }
        for tid in ids
    ]
    return sagas.create_saga(world, saga_id, steps, actor="a")


# --- transaction id type confusion -----------------------------------


@pytest.mark.parametrize("bad_id", [["x"], 123, None, " t1 ", ""])
def test_transition_tx_id_must_be_canonical_string(world, bad_id):
    tx.propose(world, "t1", "pay", {}, actor="a")
    for call in (
        lambda: tx.authorize(world, bad_id, actor="a"),
        lambda: tx.begin_execution(world, bad_id, actor="a"),
        lambda: tx.commit(world, bad_id, actor="a"),
        lambda: tx.abort(world, bad_id, actor="a"),
        lambda: tx.flag_for_review(world, bad_id, actor="a"),
        lambda: tx.verify(world, bad_id, lambda r, p: True, actor="a"),
        lambda: tx.reconcile(world, bad_id, lambda k: None, actor="a"),
        lambda: tx.record_observation(
            world, bad_id, {"idempotency_key": "k", "v": 1}, actor="a"
        ),
    ):
        with pytest.raises((TypeError, ValueError)):
            call()
    assert tx.get_transaction(world, "t1")["status"] == tx.PROPOSED


def test_begin_execution_illegal_status_beats_cap_message(world):
    tx.propose(world, "t1", "pay", {"max_attempts": 1}, actor="a")
    tx.authorize(world, "t1", actor="a")
    tx.begin_execution(world, "t1", actor="a")
    with pytest.raises(tx.TransactionError, match="cannot move"):
        tx.begin_execution(world, "t1", actor="a")


# --- huge integers are finite, not OverflowError ---------------------


def test_stale_executing_huge_integer_bounds(world):
    tx.propose(world, "t1", "pay", {}, actor="a")
    tx.authorize(world, "t1", actor="a")
    tx.begin_execution(world, "t1", actor="a")
    assert tx.stale_executing(world, max_age_seconds=10**400) == []
    stale = tx.stale_executing(world, max_age_seconds=1, now=10**400)
    assert [r["tx_id"] for r in stale] == ["t1"]
    doc, _version = world.read()
    record = dict(doc["transactions"]["t1"])
    record["executing_since"] = 10**400
    _tamper(world, "transactions", "t1", record)
    stale = tx.stale_executing(world, max_age_seconds=1)
    assert stale[0]["age_seconds"] is None


def test_receipt_prune_huge_integer_timestamp(tmp_path):
    for store in (
        receipts.InMemoryReceiptStore(),
        receipts.SqliteReceiptStore(tmp_path / "r.db"),
    ):
        try:
            store.record({"idempotency_key": "k", "v": 1})
            assert store.prune_before(-(10**400)) == 0
            assert store.prune_before(10**400) == 1
            assert len(store) == 0
        finally:
            close = getattr(store, "close", None)
            if close is not None:
                close()


def test_saga_record_huge_created_at_loads(world):
    _saga(world, ids=("a0",))
    doc, _version = world.read()
    record = dict(doc["sagas"]["sg"])
    record["created_at"] = 10**400
    _tamper(world, "sagas", "sg", record)
    assert sagas.get_saga(world, "sg")["created_at"] == 10**400


# --- review evidence lifecycle ---------------------------------------


def test_review_reason_tracks_current_verdict_and_history(world):
    tx.propose(world, "t1", "pay", {}, actor="a")
    tx.authorize(world, "t1", actor="a")
    key = tx.begin_execution(world, "t1", actor="a")
    tx.record_observation(world, "t1", {"idempotency_key": key, "ok": 1}, actor="a")
    tx.flag_for_review(world, "t1", actor="a", reason="first reason")
    flagged = tx.flag_for_review(world, "t1", actor="a")
    assert flagged["review_reason"] == "first reason"
    assert flagged["history"][-1]["from"] == tx.NEEDS_REVIEW
    assert flagged["history"][-1]["to"] == tx.NEEDS_REVIEW
    failed = tx.verify(world, "t1", lambda r, p: False, actor="a")
    assert "verification" in failed["review_reason"]
    assert failed["history"][-1]["from"] == tx.NEEDS_REVIEW
    assert failed["history"][-1]["to"] == tx.NEEDS_REVIEW
    passed = tx.verify(world, "t1", lambda r, p: True, actor="a")
    assert "review_reason" not in passed
    committed = tx.commit(world, "t1", actor="a")
    assert "review_reason" not in committed


def test_authorize_records_approver_and_rejects_self_approval(world):
    tx.propose(world, "t1", "pay", {}, actor="a")
    with pytest.raises(tx.TransactionError, match="approver must differ"):
        tx.authorize(world, "t1", actor="b", approver="a")
    record = tx.authorize(world, "t1", actor="b", approver="boss")
    assert record["approver"] == "boss"


# --- verification callback runs exactly once -------------------------


def test_verify_callback_not_reinvoked_on_write_contention(world):
    tx.propose(world, "t1", "pay", {}, actor="a")
    tx.authorize(world, "t1", actor="a")
    key = tx.begin_execution(world, "t1", actor="a")
    tx.record_observation(world, "t1", {"idempotency_key": key, "ok": 1}, actor="a")
    calls = []

    def check(receipt, payload):
        calls.append(1)
        if len(calls) == 1:
            tx.propose(world, "other", "pay", {}, actor="a")
        return True

    assert tx.verify(world, "t1", check, actor="a")["status"] == tx.VERIFIED
    assert len(calls) == 1


def test_verify_refuses_when_receipt_changes_during_callback(world):
    tx.propose(world, "t1", "pay", {}, actor="a")
    tx.authorize(world, "t1", actor="a")
    key = tx.begin_execution(world, "t1", actor="a")
    tx.record_observation(world, "t1", {"idempotency_key": key, "amt": 1}, actor="a")

    def check(receipt, payload):
        doc, _version = world.read()
        record = dict(doc["transactions"]["t1"])
        record["receipt"] = {"idempotency_key": key, "amt": 999}
        _tamper(world, "transactions", "t1", record)
        return True

    with pytest.raises(tx.TransactionError, match="changed during verification"):
        tx.verify(world, "t1", check, actor="a")
    assert tx.get_transaction(world, "t1")["status"] == tx.OBSERVED


def test_reconcile_corrupt_store_read_is_transaction_error(world):
    class BadStore:
        def get(self, key):
            raise ValueError("corrupt row")

        def record(self, receipt):
            return receipt

    tx.propose(world, "t1", "pay", {}, actor="a")
    tx.authorize(world, "t1", actor="a")
    tx.begin_execution(world, "t1", actor="a")
    with pytest.raises(tx.TransactionError, match="receipt store"):
        tx.reconcile(world, "t1", lambda k: None, actor="a", receipt_store=BadStore())
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING


# --- scalar subclasses normalize to plain JSON scalars ---------------


class _MyStr(str):
    pass


class _MyInt(int):
    pass


def test_payload_scalar_subclasses_normalize(world, tmp_path):
    record = tx.propose(
        world, "t1", "pay", {"s": _MyStr("x"), "n": _MyInt(3)}, actor="a"
    )
    assert type(record["payload"]["s"]) is str
    assert type(record["payload"]["n"]) is int
    for store in (
        receipts.InMemoryReceiptStore(),
        receipts.SqliteReceiptStore(tmp_path / "r.db"),
    ):
        try:
            stored = store.record({"idempotency_key": "k", "s": _MyStr("x")})
            assert type(stored["s"]) is str
            assert type(store.get("k")["s"]) is str
        finally:
            close = getattr(store, "close", None)
            if close is not None:
                close()
    secret, _public = ed25519.create_keypair(b"\x01" * 32)
    event = se.sign_event(
        actor_id="a",
        secret_key=secret,
        event_type="e",
        payload={"s": _MyStr("x"), "n": _MyInt(3)},
        prev_hash=se.GENESIS_PREV_HASH,
        timestamp="t",
    )
    assert type(event.payload["s"]) is str
    assert type(event.to_dict()["payload"]["n"]) is int


# --- saga compensation state -----------------------------------------


def test_saga_not_compensated_while_step_still_pending(world):
    _saga(world)
    _drive(world, "a0")
    tx.abort(world, "a1", actor="a")
    # Compensation must not begin while a2 is still proposed: it
    # could execute after a0 is undone, breaking reverse order.
    with pytest.raises(sagas.SagaError, match="a2"):
        sagas.begin_compensation(world, "sg", actor="a")
    status = sagas.saga_status(world, "sg")
    assert status["overall"] == "needs_compensation"
    assert status["pending"] == ["a2"]
    tx.abort(world, "a2", actor="a")
    assert sagas.begin_compensation(world, "sg", actor="a") == ["a0:compensate"]
    _drive(world, "a0:compensate")
    assert sagas.saga_status(world, "sg")["overall"] == "compensated"


def test_saga_plan_waits_for_executing_step(world):
    _saga(world)
    _drive(world, "a0")
    tx.abort(world, "a1", actor="a")
    tx.authorize(world, "a2", actor="a")
    tx.begin_execution(world, "a2", actor="a")
    plan = sagas.plan_compensation(world, "sg")
    assert plan["plan"] == []
    assert plan["blocked"] == ["a2"]
    # Begin raises naming the blocker instead of a silent []
    # that reads as nothing left to do.
    with pytest.raises(sagas.SagaError, match="a2"):
        sagas.begin_compensation(world, "sg", actor="a")


def test_saga_step_cannot_masquerade_as_compensation(world):
    steps = [
        {
            "tx_id": "s0",
            "kind": "charge",
            "payload": {"amt": 100},
            "compensation": {"kind": "refund", "payload": {"amt": 100}},
        },
        {
            "tx_id": "s1",
            "kind": "refund",
            "payload": {"amt": 100, "compensates": "s0"},
            "compensation": None,
        },
    ]
    with pytest.raises(ValueError, match="reserved"):
        sagas.create_saga(world, "sg", steps, actor="a")
    steps[1]["payload"] = {"amt": 100}
    steps[0]["compensation"] = {
        "kind": "refund",
        "payload": {"amt": 100, "step_index": 1},
    }
    with pytest.raises(ValueError, match="reserved"):
        sagas.create_saga(world, "sg", steps, actor="a")


def test_legacy_saga_step_record_not_counted_as_compensation(world):
    steps = [
        {
            "tx_id": "s0",
            "kind": "charge",
            "payload": {"amt": 100},
            "compensation": {"kind": "refund", "payload": {"amt": 100}},
        },
        {
            "tx_id": "s1",
            "kind": "refund",
            "payload": {"amt": 100},
            "compensation": {"kind": "undo", "payload": {}},
        },
    ]
    sagas.create_saga(world, "sg", steps, actor="a")
    doc, _version = world.read()
    saga = dict(doc["sagas"]["sg"])
    saga_steps = [dict(step) for step in saga["steps"]]
    saga_steps[0] = {
        **saga_steps[0],
        "compensation": {
            "kind": "refund",
            "payload": {"amt": 100, "step_index": 1},
        },
    }
    saga["steps"] = saga_steps
    _tamper(world, "sagas", "sg", saga)
    doc, _version = world.read()
    step = dict(doc["transactions"]["s1"])
    step["payload"] = {**step["payload"], "compensates": "s0"}
    _tamper(world, "transactions", "s1", step)
    _drive(world, "s0")
    _drive(world, "s1")
    assert sagas.saga_status(world, "sg")["overall"] == "completed"


def test_create_saga_record_key_collision_orphans_nothing(world):
    tx.propose(world, "real", "pay", {}, actor="a")
    doc, _version = world.read()
    record = dict(doc["transactions"]["real"])
    record["tx_id"] = "other"
    doc["transactions"] = {"s1": record}
    world.update(doc, actor="tamper", expected_version=_version, _allow_reserved={"transactions", "sagas"})
    steps = [
        {"tx_id": "s0", "kind": "k", "payload": {}, "compensation": None},
        {"tx_id": "s1", "kind": "k", "payload": {}, "compensation": None},
    ]
    with pytest.raises(sagas.SagaError, match="already exist"):
        sagas.create_saga(world, "sg", steps, actor="a")
    assert set(world.state()["transactions"]) == {"s1"}


def test_compensation_id_key_squat_gets_fresh_id(world):
    _saga(world, ids=("a0", "a1"))
    _drive(world, "a0")
    tx.abort(world, "a1", actor="a")
    tx.propose(world, "squat", "pay", {}, actor="a")
    doc, version = world.read()
    record = dict(doc["transactions"]["squat"])
    record["tx_id"] = "different"
    transactions = {**doc["transactions"], "a0:compensate": record}
    del transactions["squat"]
    doc["transactions"] = transactions
    world.update(doc, actor="tamper", expected_version=version, _allow_reserved={"transactions", "sagas"})
    plan = sagas.plan_compensation(world, "sg")
    assert plan["plan"][0]["compensation_tx_id"] == "a0:compensate:2"
    assert sagas.begin_compensation(world, "sg", actor="a") == ["a0:compensate:2"]


# --- actors ------------------------------------------------------------


def test_registry_non_string_actor_id_fails_cleanly():
    registry = actors.ActorRegistry()
    registry.register(actors.Actor("alice", frozenset({actors.Role.ADMIN})))
    assert registry.get(["alice"]) is None
    assert registry.can(["alice"], actors.Permission.ADMIN) is False
    with pytest.raises(actors.PermissionDenied):
        registry.require(["alice"], actors.Permission.ADMIN)
    with pytest.raises(ValueError, match="unknown actor"):
        registry.revoke(["alice"])
    _secret, public = ed25519.create_keypair(b"\x02" * 32)
    with pytest.raises(ValueError, match="unknown actor"):
        registry.rotate_key(["alice"], public.hex())


def test_actor_field_type_errors_are_named():
    with pytest.raises(TypeError, match="roles"):
        actors.Actor("x", roles=None)
    with pytest.raises(TypeError, match="previous_public_key_hexes"):
        actors.Actor("x", previous_public_key_hexes=None)
    with pytest.raises(ValueError, match="duplicate"):
        actors.Actor.from_dict({"actor_id": "x", "roles": ["admin", "admin"]})


def test_save_registry_preserves_signed_event_attribution(world):
    secret_a, public_a = ed25519.create_keypair(b"\x03" * 32)
    secret_b, public_b = ed25519.create_keypair(b"\x04" * 32)
    _secret_c, public_c = ed25519.create_keypair(b"\x05" * 32)
    registry = actors.ActorRegistry()
    registry.register(
        actors.Actor("alice", frozenset({actors.Role.ADMIN}), public_a.hex())
    )
    registry.register(
        actors.Actor("bob", frozenset({actors.Role.ADMIN}), public_b.hex())
    )
    actors.save_registry(world, registry, actor="alice")
    se.append_event(
        world,
        actor_id="alice",
        secret_key=secret_a,
        event_type="e",
        payload={},
        timestamp="t1",
    )
    dropped = actors.ActorRegistry()
    dropped.register(
        actors.Actor("bob", frozenset({actors.Role.ADMIN}), public_b.hex())
    )
    with pytest.raises(actors.PermissionDenied, match="signed"):
        actors.save_registry(world, dropped, actor="alice")
    rebound = actors.ActorRegistry()
    rebound.register(
        actors.Actor("alice", frozenset({actors.Role.ADMIN}), public_c.hex())
    )
    rebound.register(
        actors.Actor("bob", frozenset({actors.Role.ADMIN}), public_b.hex())
    )
    with pytest.raises(actors.PermissionDenied, match="signed"):
        actors.save_registry(world, rebound, actor="alice")
    rotated = actors.ActorRegistry()
    rotated.register(
        actors.Actor(
            "alice",
            frozenset({actors.Role.ADMIN}),
            public_c.hex(),
            False,
            (public_a.hex(),),
        )
    )
    rotated.register(
        actors.Actor("bob", frozenset({actors.Role.ADMIN}), public_b.hex())
    )
    actors.save_registry(world, rotated, actor="alice")
    se.append_event(
        world,
        actor_id="bob",
        secret_key=secret_b,
        event_type="e",
        payload={},
        timestamp="t2",
    )


# --- signed events -----------------------------------------------------


def test_signed_event_memoryview_secret_and_hash_case():
    secret, public = ed25519.create_keypair(b"\x06" * 32)
    _secret2, public2 = ed25519.create_keypair(b"\x07" * 32)
    event = se.sign_event(
        actor_id="a",
        secret_key=memoryview(secret),
        event_type="e",
        payload={},
        prev_hash=se.GENESIS_PREV_HASH,
        timestamp="t",
    )
    assert se.verify_event(event, public)
    record = event.to_dict()
    record["event_hash"] = record["event_hash"].upper()
    assert se.SignedEvent.from_dict(record) == event
    certificate = se.make_rotation_certificate(
        actor_id="a",
        old_secret_key=memoryview(secret),
        new_public_key_hex=public2.hex(),
        timestamp="t",
    )
    assert se.verify_rotation_certificate(certificate, public.hex())


def test_append_event_non_string_actor_fails_cleanly(world):
    secret, _public = ed25519.create_keypair(b"\x08" * 32)
    actors.save_registry(world, actors.ActorRegistry(), actor="bootstrap")
    with pytest.raises(TypeError, match="actor_id must be a string"):
        se.append_event(
            world,
            actor_id=["alice"],
            secret_key=secret,
            event_type="e",
            payload={},
            timestamp="t",
        )


# --- receipt store schema ----------------------------------------------


def test_sqlite_receipt_store_rejects_check_constraint(tmp_path):
    path = tmp_path / "r.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY, "
        "receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL "
        "CHECK(recorded_at > 1e18))"
    )
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="incompatible receipts table"):
        receipts.SqliteReceiptStore(path)
