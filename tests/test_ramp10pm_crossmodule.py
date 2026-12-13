"""Cross-module hardening regressions (Day 30 22:00 ramp).

Each test pins a probe-verified failure: registry overwrite,
signed-event append without registry checks, saga compensation
squatting, transaction verification shortcuts, adapter lineage
rewiring, benchmark duplicate collapse, and receipt-store use
after close.
"""

import math

import pytest

from world import World, ed25519
from world import transactions as tx
from world.actors import (
    Actor,
    ActorRegistry,
    PermissionDenied,
    Role,
    load_registry,
    save_registry,
)
from world.adapters import LangGraphCheckpointer, LettaMemoryAdapter
from world.benchmarks import (
    Bench,
    BenchTask,
    run_simulated,
    score_drift,
    score_evidence,
    score_handoff,
    score_recovery,
    seed_tasks,
    validate_dataset,
)
from world.receipts import InMemoryReceiptStore, SqliteReceiptStore
from world.sagas import (
    SagaError,
    begin_compensation,
    create_saga,
    plan_compensation,
    saga_status,
)
from world.signed_events import (
    GENESIS_PREV_HASH,
    SignedEvent,
    append_event,
    load_events,
    sign_event,
    verify_chain,
)

SK_A = bytes(range(32))
SK_B = bytes(range(32, 64))
TS = "2026-12-11T22:00:00Z"


def _world(tmp_path, name="w"):
    return World(name, dir=tmp_path)


def _registry_with_admin():
    registry = ActorRegistry()
    registry.register(Actor("admin", roles={Role.ADMIN}))
    registry.register(
        Actor(
            "alice",
            roles={Role.CONTRIBUTOR},
            public_key_hex=ed25519.publickey(SK_A).hex(),
        )
    )
    return registry


# --- 1. save_registry gate ---


def test_save_registry_bootstrap_then_only_admin_replaces(tmp_path):
    world = _world(tmp_path)
    save_registry(world, _registry_with_admin(), actor="admin")
    replacement = ActorRegistry()
    replacement.register(Actor("mallory", roles={Role.ADMIN}))
    with pytest.raises(PermissionDenied):
        save_registry(world, replacement, actor="mallory")
    with pytest.raises(PermissionDenied):
        save_registry(world, replacement, actor="alice")
    loaded = load_registry(world)
    assert loaded is not None and loaded.get("alice") is not None
    # Admin in the existing registry may replace it.
    save_registry(world, _registry_with_admin(), actor="admin")


def test_save_registry_cannot_erase_revocation(tmp_path):
    world = _world(tmp_path)
    registry = _registry_with_admin()
    registry.revoke("alice")
    save_registry(world, registry, actor="admin")
    laundered = _registry_with_admin()  # alice active again, as contributor
    with pytest.raises((PermissionDenied, ValueError)):
        save_registry(world, laundered, actor="admin")
    dropped = ActorRegistry()
    dropped.register(Actor("admin", roles={Role.ADMIN}))
    with pytest.raises((PermissionDenied, ValueError)):
        save_registry(world, dropped, actor="admin")
    loaded = load_registry(world)
    assert loaded is not None and loaded.get("alice").revoked


# --- 2. signed events ---


def test_append_event_rejects_unregistered_revoked_and_wrong_key(tmp_path):
    world = _world(tmp_path)
    registry = _registry_with_admin()
    save_registry(world, registry, actor="admin")
    with pytest.raises((PermissionDenied, ValueError)):
        append_event(
            world,
            actor_id="mallory",
            secret_key=SK_B,
            event_type="note",
            payload={},
            timestamp=TS,
        )
    with pytest.raises((PermissionDenied, ValueError)):
        append_event(
            world,
            actor_id="alice",
            secret_key=SK_B,
            event_type="note",
            payload={},
            timestamp=TS,
        )
    assert load_events(world) == []
    append_event(
        world,
        actor_id="alice",
        secret_key=SK_A,
        event_type="note",
        payload={"n": 1},
        timestamp=TS,
    )
    registry.revoke("alice")
    save_registry(world, registry, actor="admin")
    with pytest.raises((PermissionDenied, ValueError)):
        append_event(
            world,
            actor_id="alice",
            secret_key=SK_A,
            event_type="note",
            payload={"n": 2},
            timestamp=TS,
        )
    assert len(load_events(world)) == 1


def test_verify_chain_accepts_iterable_and_flags_retired_after_current():
    registry = ActorRegistry()
    registry.register(
        Actor(
            "alice",
            public_key_hex=ed25519.publickey(SK_B).hex(),
            previous_public_key_hexes=(ed25519.publickey(SK_A).hex(),),
        )
    )
    assert verify_chain(iter([]), registry).ok
    old = sign_event(
        actor_id="alice",
        secret_key=SK_A,
        event_type="note",
        payload={"n": 1},
        prev_hash=GENESIS_PREV_HASH,
        timestamp=TS,
    )
    new = sign_event(
        actor_id="alice",
        secret_key=SK_B,
        event_type="note",
        payload={"n": 2},
        prev_hash=old.event_hash,
        timestamp=TS,
    )
    assert verify_chain(iter([old, new]), registry).ok
    late_old = sign_event(
        actor_id="alice",
        secret_key=SK_A,
        event_type="note",
        payload={"n": 3},
        prev_hash=new.event_hash,
        timestamp=TS,
    )
    report = verify_chain([old, new, late_old], registry)
    assert not report.ok
    assert any("retired" in failure for failure in report.failures)


def test_signed_event_payload_is_isolated_and_immutable():
    payload = {"nested": {"n": 1}}
    event = sign_event(
        actor_id="alice",
        secret_key=SK_A,
        event_type="note",
        payload=payload,
        prev_hash=GENESIS_PREV_HASH,
        timestamp=TS,
    )
    payload["nested"]["n"] = 99
    assert event.payload["nested"]["n"] == 1
    with pytest.raises(TypeError):
        event.payload["nested"]["n"] = 2  # type: ignore[index]
    exported = event.to_dict()
    exported["payload"]["nested"]["n"] = 3
    assert event.payload["nested"]["n"] == 1
    assert isinstance(event, SignedEvent)


# --- 3. sagas ---


def _complete(world, tx_id, actor="agent"):
    tx.authorize(world, tx_id, actor=actor)
    key = tx.begin_execution(world, tx_id, actor=actor)
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "ok": True}, actor=actor
    )
    tx.verify(world, tx_id, lambda r, p: True, actor=actor)
    tx.commit(world, tx_id, actor=actor)


def _saga_steps():
    return [
        {
            "tx_id": "reserve",
            "kind": "book",
            "payload": {},
            "compensation": {"kind": "release", "payload": {}},
        },
        {
            "tx_id": "charge",
            "kind": "pay",
            "payload": {},
            "compensation": {"kind": "refund", "payload": {}},
        },
    ]


def test_compensation_squat_is_blocked_and_replanned(tmp_path):
    world = _world(tmp_path)
    create_saga(world, "trip", _saga_steps(), actor="agent")
    _complete(world, "reserve")
    tx.abort(world, "charge", actor="agent")
    # Unrelated transaction squats the compensation markers with
    # the wrong kind.
    tx.propose(
        world,
        "squat",
        "unrelated",
        {"saga_id": "trip", "compensates": "reserve"},
        actor="mallory",
    )
    plan = plan_compensation(world, "trip")
    assert plan["blocked"] == ["reserve"]
    assert [entry["for_tx_id"] for entry in plan["plan"]] == ["reserve"]
    assert plan["plan"][0]["kind"] == "release"
    created = begin_compensation(world, "trip", actor="agent")
    assert len(created) == 1
    assert tx.get_transaction(world, created[0])["kind"] == "release"


def test_saga_unknown_outcome_reconciles_before_compensation(tmp_path):
    world = _world(tmp_path)
    create_saga(world, "trip", _saga_steps(), actor="agent")
    _complete(world, "reserve")
    tx.authorize(world, "charge", actor="agent")
    tx.begin_execution(world, "charge", actor="agent")
    tx.flag_for_review(world, "charge", actor="agent", reason="unknown")
    # Unknown outcome: compensation and retry both wait for
    # reconciliation proof of absence.
    with pytest.raises(SagaError):
        begin_compensation(world, "trip", actor="agent")
    assert tx.reconcile(world, "charge", lambda k: None, actor="agent") == "retryable"
    tx.abort(world, "charge", actor="agent")
    created = begin_compensation(world, "trip", actor="agent")
    assert created == ["reserve:compensate"]
    _complete(world, "reserve:compensate")
    assert saga_status(world, "trip")["overall"] == "compensated"


def test_create_saga_validates_payloads_before_proposing(tmp_path):
    world = _world(tmp_path)
    steps = _saga_steps()
    steps[1]["compensation"] = {"kind": "refund", "payload": {"amt": math.nan}}
    with pytest.raises((ValueError, TypeError, SagaError)):
        create_saga(world, "trip", steps, actor="agent")
    assert tx.list_transactions(world) == []


# --- 4. transactions ---


def _exec_registry():
    registry = ActorRegistry()
    registry.register(
        Actor("exec", roles={Role.EXECUTOR, Role.CONTRIBUTOR, Role.APPROVER})
    )
    registry.register(Actor("vera", roles={Role.VERIFIER}))
    return registry


def test_internal_flag_for_review_respects_registry(tmp_path):
    world = _world(tmp_path)
    registry = _exec_registry()
    tx.propose(world, "t1", "pay", {"max_attempts": 1}, actor="exec", registry=registry)
    tx.authorize(world, "t1", actor="exec", registry=registry)
    tx.begin_execution(world, "t1", actor="exec", registry=registry)

    # Reconcile lookup failure would flag for review, a VERIFY
    # transition the EXECUTE-only actor must not perform.
    def boom(_key):
        raise RuntimeError("down")

    with pytest.raises(PermissionDenied):
        tx.reconcile(world, "t1", boom, actor="exec", registry=registry)
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING


def test_max_attempts_escalation_respects_registry(tmp_path):
    world = _world(tmp_path)
    registry = _exec_registry()
    tx.propose(world, "t1", "pay", {"max_attempts": 1}, actor="exec", registry=registry)
    tx.authorize(world, "t1", actor="exec", registry=registry)
    tx.begin_execution(world, "t1", actor="exec", registry=registry)
    tx.reconcile(world, "t1", lambda _key: None, actor="exec", registry=registry)
    with pytest.raises(PermissionDenied):
        tx.begin_execution(world, "t1", actor="exec", registry=registry)
    assert tx.get_transaction(world, "t1")["status"] == tx.AUTHORIZED


def test_verify_only_from_observed_and_requires_bool(tmp_path):
    world = _world(tmp_path)
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    called = []
    with pytest.raises(tx.TransactionError):
        tx.verify(
            world,
            "t1",
            lambda r, p: called.append(True) or True,
            actor="agent",
        )
    assert called == []
    assert tx.get_transaction(world, "t1")["status"] == tx.AUTHORIZED
    key = tx.begin_execution(world, "t1", actor="agent")
    tx.record_observation(
        world, "t1", {"idempotency_key": key, "ok": True}, actor="agent"
    )
    with pytest.raises((tx.TransactionError, TypeError)):
        tx.verify(world, "t1", lambda r, p: "false", actor="agent")
    assert tx.get_transaction(world, "t1")["status"] == tx.OBSERVED


@pytest.mark.parametrize("bad", ["false", 1, 0, "", None])
def test_requires_approval_must_be_bool(tmp_path, bad):
    world = _world(tmp_path)
    with pytest.raises((TypeError, ValueError)):
        tx.propose(world, "t1", "pay", {"requires_approval": bad}, actor="agent")


@pytest.mark.parametrize(
    "bad_payload",
    [{"x": (1, 2)}, {1: "a"}, {"x": math.nan}, {"x": {2: "b"}}],
)
def test_propose_rejects_non_strict_json_payload(tmp_path, bad_payload):
    world = _world(tmp_path)
    with pytest.raises((TypeError, ValueError)):
        tx.propose(world, "t1", "pay", bad_payload, actor="agent")
    assert tx.list_transactions(world) == []


def test_record_observation_rejects_tuple_receipt(tmp_path):
    world = _world(tmp_path)
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    key = tx.begin_execution(world, "t1", actor="agent")
    with pytest.raises((TypeError, ValueError)):
        tx.record_observation(
            world,
            "t1",
            {"idempotency_key": key, "amounts": (1, 2)},
            actor="agent",
        )
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING


def test_receipt_store_cross_check(tmp_path):
    world = _world(tmp_path)
    store = InMemoryReceiptStore()
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    key = tx.begin_execution(world, "t1", actor="agent")
    store.record({"idempotency_key": key, "amount": 10})
    with pytest.raises(tx.TransactionError):
        tx.record_observation(
            world,
            "t1",
            {"idempotency_key": key, "amount": 999},
            actor="agent",
            receipt_store=store,
        )
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING
    out = tx.record_observation(
        world,
        "t1",
        {"idempotency_key": key, "amount": 10},
        actor="agent",
        receipt_store=store,
    )
    assert out["status"] == tx.OBSERVED


def test_reconcile_receipt_store_cross_check(tmp_path):
    world = _world(tmp_path)
    store = InMemoryReceiptStore()
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    key = tx.begin_execution(world, "t1", actor="agent")
    store.record({"idempotency_key": key, "amount": 10})
    with pytest.raises(tx.TransactionError):
        tx.reconcile(
            world,
            "t1",
            lambda _k: {"idempotency_key": key, "amount": 999},
            actor="agent",
            receipt_store=store,
        )
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING
    result = tx.reconcile(
        world, "t1", lambda _k: None, actor="agent", receipt_store=store
    )
    assert result == "observed"
    assert tx.get_transaction(world, "t1")["receipt"]["amount"] == 10


# --- 5. adapters ---


def _cfg(thread="t1", checkpoint_id=None):
    configurable = {"thread_id": thread}
    if checkpoint_id is not None:
        configurable["checkpoint_id"] = checkpoint_id
    return {"configurable": configurable}


def test_checkpoint_parent_from_config_not_list_position(tmp_path):
    saver = LangGraphCheckpointer(_world(tmp_path))
    saver.put(_cfg(), {"id": "cp1"}, {})
    saver.put(_cfg(checkpoint_id="cp1"), {"id": "cp2"}, {})
    saver.put(_cfg(checkpoint_id="cp1"), {"id": "cp3"}, {})
    got = saver.get_tuple(_cfg(checkpoint_id="cp3"))
    assert got["parent_config"]["configurable"]["checkpoint_id"] == "cp1"
    got2 = saver.get_tuple(_cfg(checkpoint_id="cp2"))
    assert got2["parent_config"]["configurable"]["checkpoint_id"] == "cp1"


def test_checkpoint_put_rejects_tuple_payload(tmp_path):
    saver = LangGraphCheckpointer(_world(tmp_path))
    with pytest.raises((TypeError, ValueError)):
        saver.put(_cfg(), {"id": "cp1", "v": (1, 2)}, {})


def test_list_limit_validated_eagerly(tmp_path):
    saver = LangGraphCheckpointer(_world(tmp_path))
    with pytest.raises(TypeError):
        saver.list(_cfg(), limit=True)


def test_delete_ids_type_validated(tmp_path):
    world = _world(tmp_path)
    saver = LangGraphCheckpointer(world)
    memory = LettaMemoryAdapter(world)
    with pytest.raises((TypeError, ValueError)):
        saver.delete_thread(123)  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError)):
        memory.delete_block(None)  # type: ignore[arg-type]


def test_import_blocks_unknown_keys_and_preserved_limit(tmp_path):
    memory = LettaMemoryAdapter(_world(tmp_path))
    memory.put_block("persona", "p", limit=100)
    with pytest.raises((TypeError, ValueError)):
        memory.import_blocks([{"label": "human", "value": "h", "bogus": 1}])
    memory.import_blocks([{"label": "persona", "value": "p2"}])
    assert memory.get_block("persona") == {
        "label": "persona",
        "value": "p2",
        "limit": 100,
    }


def test_reput_type_strict_identity(tmp_path):
    world = _world(tmp_path)
    saver = LangGraphCheckpointer(world)
    saver.put(_cfg(), {"id": "cp1", "v": 1}, {})
    version = world.read()[1]
    saver.put(_cfg(), {"id": "cp1", "v": True}, {})
    assert world.read()[1] > version
    got = saver.get_tuple(_cfg(checkpoint_id="cp1"))
    assert got["checkpoint"]["v"] is True


# --- 6. benchmarks ---


def _task(task_id="t1", truth=None):
    return BenchTask(
        task_id=task_id,
        bench=Bench.HANDOFF,
        domain="finance",
        prompt="continue",
        stages=("a", "b"),
        ground_truth=truth if truth is not None else {"decisions": ["d1"]},
    )


def test_run_simulated_rejects_duplicates_and_bad_dataset():
    task = _task()
    with pytest.raises(ValueError):
        run_simulated([task, task], arms=("world",))
    with pytest.raises(ValueError):
        run_simulated([task], arms=("world", "world"))
    with pytest.raises(ValueError):
        run_simulated([{"task_id": "x"}], arms=("world",))  # type: ignore[list-item]
    dup_truth = _task(truth={"decisions": ["d1", "d1"]})
    with pytest.raises(ValueError):
        run_simulated([dup_truth], arms=("world",))


def test_validate_dataset_flags_non_task_and_duplicate_truth():
    problems = validate_dataset([{"task_id": "x"}])  # type: ignore[list-item]
    assert any("BenchTask" in problem for problem in problems)
    dup = _task(truth={"decisions": ["d1", "d1"]})
    problems = validate_dataset([dup])
    assert any("duplicate" in problem and "d1" in problem for problem in problems)


def test_empty_vs_empty_is_perfect_everywhere():
    assert score_handoff(set(), set())["f1"] == 1.0
    assert score_evidence(set(), set())["f1"] == 1.0
    assert score_drift(set(), set())["similarity"] == 1.0
    recovery = score_recovery(completed=set(), expected=set(), duplicates=0)
    assert recovery["score"] == 1.0


def test_benchtask_ground_truth_immutable():
    truth = {"decisions": ["d1"]}
    task = _task(truth=truth)
    truth["decisions"].append("d2")
    assert task.ground_truth == {"decisions": ["d1"]}
    with pytest.raises(TypeError):
        task.ground_truth["decisions"] = ["x"]  # type: ignore[index]
    with pytest.raises((TypeError, AttributeError)):
        task.ground_truth["decisions"].append("d3")


def test_seed_dataset_still_valid():
    assert validate_dataset(seed_tasks()) == []


# --- 7. receipts close ---


def test_sqlite_receipt_store_after_close_is_clean_error(tmp_path):
    store = SqliteReceiptStore(tmp_path / "receipts.db")
    store.record({"idempotency_key": "k1", "amount": 1})
    store.close()
    store.close()
    for operation in (
        lambda: store.record({"idempotency_key": "k2", "amount": 2}),
        lambda: store.get("k1"),
        lambda: store.lookup("k1"),
        lambda: store.prune_before(0),
        lambda: len(store),
    ):
        with pytest.raises(RuntimeError, match="closed"):
            operation()
