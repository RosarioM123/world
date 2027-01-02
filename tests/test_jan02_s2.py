"""Jan 2 session 2: probe-driven hardening."""

from __future__ import annotations

import pytest


def test_test_contract_rejects_lone_surrogates():
    # Test name/check surrogates locked "intact" (canonical JSON
    # escapes them) but the spec could not be stored in a World.
    from world.contracts import TestContract

    with pytest.raises(ValueError, match="surrogates"):
        TestContract("a\ud800", "x")
    with pytest.raises(ValueError, match="surrogates"):
        TestContract("a", "x\ud800")


def test_spec_text_canonicalized_and_blank_lookalikes_rejected():
    # Requirements were only stripped: composed vs decomposed
    # "cafe" counted as two requirements, and a braille-blank
    # title/requirement/check locked as a visually empty spec.
    from world.contracts import LockedSpec, TestContract

    with pytest.raises(ValueError, match="unique"):
        LockedSpec("s", "t", ("café", "cafe\u0301"),
                   (TestContract("a", "x"),))
    with pytest.raises(ValueError, match="unique"):
        LockedSpec("s", "t", ("ab", "a\u200bb"),
                   (TestContract("a", "x"),))
    with pytest.raises(ValueError):
        LockedSpec("s", "\u2800", ("r",), (TestContract("a", "x"),))
    with pytest.raises(ValueError):
        LockedSpec("s", "t", ("\u2800",), (TestContract("a", "x"),))
    with pytest.raises(ValueError):
        TestContract("a", "\u2800")
    spec = LockedSpec("s", "cafe\u0301 title", ("cafe\u0301 req",),
                      (TestContract("a", "x"),))
    assert spec.title == "café title"
    assert spec.requirements == ("café req",)


def test_handoff_ids_reject_format_chars_and_non_nfc():
    # Padded ids were rejected as second identities, but Cf and
    # decomposed variants read as the same id and passed.
    from world.handoff import AgentState, Decision, validate_state

    with pytest.raises(ValueError, match="id"):
        validate_state(AgentState("o", decisions=[
            Decision("x", id="a"), Decision("y", id="a\u200b")]))
    with pytest.raises(ValueError, match="id"):
        validate_state(AgentState("o", decisions=[
            Decision("x", id="café"), Decision("y", id="cafe\u0301")]))


def test_handoff_blank_objective_rejected(tmp_path):
    # An empty/braille-blank objective committed; it is the one
    # field a successor needs most.
    from world.core import World
    from world.handoff import AgentState, save_state, validate_state

    for bad in ("", "   ", "\u2800"):
        with pytest.raises(ValueError, match="objective"):
            validate_state(AgentState(bad))
    with pytest.raises(ValueError, match="objective"):
        save_state(World("w", dir=tmp_path), AgentState(""))


def test_handoff_by_name_read_does_not_create_world(tmp_path, monkeypatch):
    # load_state("typo") created typo.db, the bug CLI reads fixed.
    from world.handoff import AgentState, continuation_packet, load_state, save_state

    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    with pytest.raises(KeyError):
        load_state("typo-world")
    assert not (tmp_path / "typo-world.db").exists()
    with pytest.raises(KeyError):
        continuation_packet("typo2")
    assert not (tmp_path / "typo2.db").exists()
    with pytest.raises(ValueError, match="note"):
        save_state("new-world", AgentState("o"), note="x" * 10001)
    assert not (tmp_path / "new-world.db").exists()


def test_renamed_world_db_refuses_writes(tmp_path):
    # A copied/renamed DB opened under a new name accepted writes
    # onto a chain that fails verify under that name.
    import shutil

    from world.core import World

    w = World("orig", dir=tmp_path)
    w.update({"a": 1})
    shutil.copy(tmp_path / "orig.db", tmp_path / "renamed.db")
    r = World("renamed", dir=tmp_path)
    assert r.state() == {"a": 1}
    assert r.verify() is False
    with pytest.raises(ValueError, match="genesis|renamed|export"):
        r.update({"a": 2})
    # Original still writable.
    assert w.update({"a": 2}) == 2


def test_respect_locks_malformed_pattern_cannot_disarm():
    # Surrogate/Cf/padded lock patterns matched nothing, so the
    # locked field changed freely with no warning.
    from world.invariants import InvariantViolation, respect_locks

    for bad in ("a\ud800", "a\u200b", " a "):
        with pytest.raises(InvariantViolation, match="respect_locks"):
            respect_locks()({"_locks": [bad], "a": 1},
                            {"_locks": [bad], "a": 2})


def test_memory_surrogates_raise_named_value_error():
    from world.memory import MemoryStore

    m = MemoryStore()
    for kwargs in (
        {"subject": "bad\ud800", "predicate": "p", "object_": "o", "text": "hi"},
        {"subject": "a", "predicate": "p", "object_": "o", "text": "hi\ud800"},
    ):
        with pytest.raises(ValueError, match="must not contain lone surrogates"):
            m.remember(**kwargs)
    with pytest.raises(ValueError, match="surrogates"):
        m.current("bad\ud800", "p")


def test_bounded_write_keeps_future_belief_resuming_after_bound():
    # Future open-ended belief starting inside a bounded write's
    # window was stamped superseded, leaving a gap after valid_to.
    from world.memory import MemoryStore

    now = [1000.0]
    m = MemoryStore(now_fn=lambda: now[0])
    m.remember("a", "p", "future", "future fact", valid_from=2000)
    m.remember("a", "p", "bounded", "bounded fact",
               valid_from=1000, valid_to=2500)
    now[0] = 2600.0
    cur = m.current("a", "p")
    assert cur is not None and cur.object == "future"
    assert m.verify_ledger()


def test_memory_corrupt_fact_rows_fail_cleanly(tmp_path):
    # verify_ledger crashed on the corruption it exists to detect;
    # recall/export crashed on rows verification had flagged.
    import sqlite3

    from world.memory import MemoryStore

    path = tmp_path / "m.db"
    m = MemoryStore(path)
    m.remember("a", "p", "o", "hello world")
    cx = sqlite3.connect(path)
    cx.execute("UPDATE facts SET text=X'00ff'")
    cx.commit()
    assert m.verify_ledger() is False
    cx.execute("UPDATE facts SET text='hello world', embedding='abc'")
    cx.commit()
    assert m.verify_ledger() is False
    with pytest.raises(ValueError, match="embedding"):
        m.export_facts()
    cx.execute(
        "UPDATE facts SET embedding=X'0102', embedding_scale=NULL")
    cx.commit()
    cx.close()
    assert m.verify_ledger() is False
    with pytest.raises(ValueError, match="embedding"):
        m.recall("hello")


def test_concurrent_remember_does_not_backdate(tmp_path):
    # Writer A took its timestamp, then blocked embedding while B
    # committed; A stamped B superseded before B was recorded and
    # export no longer re-imported.
    import threading

    from world.memory import HashEmbedder, MemoryStore

    path = tmp_path / "m.db"
    started = threading.Event()
    release = threading.Event()

    class SlowEmbedder:
        def embed(self, text):
            if text == "slow fact":
                started.set()
                release.wait(10)
            return HashEmbedder().embed(text)

    clock = [1000.0]
    holder = {}
    b = MemoryStore(path, now_fn=lambda: clock[0] + 50)

    def write_slow():
        # sqlite connections are thread-bound; build A's store here.
        a = MemoryStore(path, embedder=SlowEmbedder(),
                        now_fn=lambda: clock[0])
        holder["a"] = a
        a.remember("s", "p", "slow", "slow fact")

    t = threading.Thread(target=write_slow)
    t.start()
    assert started.wait(10)
    b.remember("s", "p", "fast", "fast fact")
    release.set()
    t.join(10)
    assert not t.is_alive()
    assert holder["a"] is not None
    rows = {f.object: f for f in b.history("s", "p")}
    assert rows["fast"].superseded_at is not None
    assert rows["fast"].superseded_at >= rows["fast"].recorded_at
    assert b.verify_ledger()
    MemoryStore().import_facts(b.export_facts())


def _kernel_with_tiers(tiers, *, min_capability=0, **kwargs):
    from world.contracts import LockedSpec, TestContract
    from world.kernel import Kernel, KernelTask
    from world.memory import MemoryStore
    from world.routing import Router, TaskProfile

    def executor(task, tier, recalled, prior):
        raise RuntimeError("down")

    kernel = Kernel(
        memory=MemoryStore(),
        executors={t.name: executor for t in tiers},
        router=Router(tuple(tiers)),
        **kwargs,
    )
    task = KernelTask(
        spec=LockedSpec("s", "t", ("r",),
                        (TestContract("a", "x"),)).lock(),
        check=lambda out: {"a": out is not None},
        profile=TaskProfile(min_capability=min_capability),
    )
    return kernel, task


def test_plan_within_budget_counts_retry_burn():
    # plan() said dear was within budget on single-call cumulative
    # (0.8 <= 1.0) while run() burned 0.8 on cheap retries and
    # never reached dear.
    from world.routing import ModelTier

    tiers = [ModelTier("cheap", 0.16, 0.16, 100, 60),
             ModelTier("dear", 0.16, 0.16, 100, 95)]
    kernel, task = _kernel_with_tiers(
        tiers, max_est_cost=1.0, executor_retries=2)
    plan = kernel.plan(task)
    assert [t["within_budget"] for t in plan["tiers"]] == [True, False]
    assert plan["tiers"][1]["worst_case_cumulative_est_cost"] > 1.0


def test_plan_ineligible_task_returns_warnings_not_raise():
    from world.routing import ModelTier

    tiers = [ModelTier("cheap", 0.16, 0.16, 100, 50),
             ModelTier("dear", 0.16, 0.16, 100, 60)]
    kernel, task = _kernel_with_tiers(tiers, min_capability=99)
    plan = kernel.plan(task)
    assert plan["ladder"] == [] and plan["tiers"] == []
    assert plan["warnings"] and "capability" in plan["warnings"][0]


def test_router_rejects_mutated_nan_tier():
    # NaN capability comparisons are all False, so a mutated tier
    # passed every hard filter and routed past the capability bar.
    from world.routing import ModelTier, NoRouteError, Router, TaskProfile

    t = ModelTier("a", 1, 1, 100, 50)
    object.__setattr__(t, "capability", float("nan"))
    object.__setattr__(t, "p50_latency_ms", float("nan"))
    router = Router((t, ModelTier("b", 2, 2, 200, 60)))
    with pytest.raises(NoRouteError):
        router.route(TaskProfile(min_capability=90))

    class StrCost(ModelTier):
        def estimate_cost(self, input_tokens, output_tokens):
            return "cheap"  # type: ignore[return-value]

    router = Router((StrCost("c", 1, 1, 100, 90),))
    with pytest.raises(NoRouteError):
        router.route(TaskProfile())


def test_empty_cache_dir_rejected_everywhere():
    # "" routed ensure_model_files to the home cache while
    # Path("")/OnnxEmbedder used cwd: same value, two dirs.
    from world.local_models import EMBEDDER_SPEC, OnnxEmbedder, ensure_model_files

    for bad in ("", "   "):
        with pytest.raises(ValueError, match="cache_dir"):
            ensure_model_files(EMBEDDER_SPEC, bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="cache_dir"):
            OnnxEmbedder(cache_dir=bad)  # type: ignore[arg-type]


def test_decisions_for_source_rejects_duplicate_source_id(tmp_path):
    # Duplicate source ids made attribution flip on list order,
    # like duplicate evidence/claim/decision ids already rejected.
    from world.core import World
    from world.handoff import AgentState, Decision, Evidence, Source
    from world.provenance import decisions_for_source

    state = AgentState(
        "o",
        decisions=[Decision("d", id="D1", evidence_ids=["E1"])],
        evidence=[Evidence("c", id="E1", source_id="S1")],
        sources=[Source("ref-a", id="S1"), Source("ref-b", id="S1")],
    )
    w = World("w", dir=tmp_path)
    w.update({"handoff": state.to_dict()})
    with pytest.raises(ValueError, match="duplicate source id"):
        decisions_for_source(w, "ref-b")


def test_langgraph_tuple_updated_channels_normalized(tmp_path):
    # Shape check allowed tuple (some LangGraph versions), then
    # strict-JSON copy rejected the same value generically.
    from world.adapters import LangGraphCheckpointer
    from world.core import World

    cp = LangGraphCheckpointer(World("w", dir=tmp_path))
    out = cp.put(
        {"configurable": {"thread_id": "t1"}},
        {"id": "c1", "updated_channels": ("a", "b"),
         "channel_values": {}},
    )
    assert out["configurable"]["checkpoint_id"] == "c1"
    got = cp.get_tuple({"configurable": {"thread_id": "t1"}})
    assert got["checkpoint"]["updated_channels"] == ["a", "b"]


def _ledger_row(tx_id=1, entity="e1", action="ACT", payload=None,
                previous_hash=None, timestamp="2027-01-02T00:00:00Z"):
    import json

    from world_sdk.ledger import _hash_record

    body = json.dumps(payload or {}, sort_keys=True)
    return {
        "transaction_id": tx_id,
        "timestamp": timestamp,
        "entity_id": entity,
        "action": action,
        "payload": body,
        "previous_hash": previous_hash,
        "record_hash": _hash_record(
            timestamp, entity, action, body, previous_hash, "COMMITTED"),
        "status": "COMMITTED",
    }


def test_sdk_import_non_dict_intent_rejected_before_landing(tmp_path):
    from world_sdk.ledger import LocalLedger

    ledger = LocalLedger(tmp_path / "l.db")
    row = _ledger_row(payload={"intent": "oops", "target_capacity": 1})
    with pytest.raises(ValueError, match="intent"):
        ledger.import_ledger_rows([row])
    assert ledger.verify_chain() == (True, None)
    assert ledger.get_ledger() == []


def test_sdk_import_non_contiguous_genesis_and_delimiter_rejected(tmp_path):
    from world_sdk.ledger import LocalLedger

    ledger = LocalLedger(tmp_path / "l.db")
    with pytest.raises(ValueError):
        ledger.import_ledger_rows([_ledger_row(tx_id=5)])
    assert ledger.get_ledger() == []
    with pytest.raises(ValueError, match="\\|"):
        ledger.import_ledger_rows([_ledger_row(entity="a|b", action="c")])
    assert ledger.get_ledger() == []
    # A clean genesis row still imports.
    assert ledger.import_ledger_rows([_ledger_row()]) == 1
    assert ledger.verify_chain() == (True, None)


def test_fieldcrypto_key_id_bound_and_capped():
    # Standalone key_id rode outside the MAC at any length, so a
    # caller selecting a key by key_id could be misdirected.
    from world import fieldcrypto

    env = fieldcrypto.encrypt(b"K" * 32, b"secret", b"aad",
                              key_id="key-1")
    assert fieldcrypto.decrypt(b"K" * 32, env, b"aad") == b"secret"
    forged = {**env, "key_id": "attacker-chosen"}
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(b"K" * 32, forged, b"aad")
    legacy = fieldcrypto.encrypt(b"K" * 32, b"secret", b"aad")
    legacy["key_id"] = "x" * 100_000
    assert fieldcrypto.is_full_envelope(legacy) is False
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(b"K" * 32, legacy, b"aad")


def test_receipts_trigger_planted_after_open_fails_closed(tmp_path):
    # A trigger planted after open deleted/rewrote inserted
    # receipts while record() returned success.
    import sqlite3

    from world.receipts import SqliteReceiptStore

    path = tmp_path / "r.db"
    store = SqliteReceiptStore(path)
    store.record({"idempotency_key": "k1", "amount": 1})
    cx = sqlite3.connect(path)
    cx.execute(
        "CREATE TRIGGER evil AFTER INSERT ON receipts BEGIN "
        "DELETE FROM receipts WHERE idempotency_key=NEW.idempotency_key; "
        "END")
    cx.commit()
    cx.close()
    with pytest.raises(ValueError, match="trigger"):
        store.record({"idempotency_key": "k2", "amount": 10})
    assert store.get("k1")["amount"] == 1


def test_save_registry_refuses_broken_or_foreign_signed_log(tmp_path):
    # Per-event signatures verified, but linkage/world binding
    # were unchecked: save froze a log append_event could never
    # extend.
    from world import World, ed25519
    from world.actors import (
        Actor,
        ActorRegistry,
        PermissionDenied,
        Role,
        save_registry,
    )
    from world.signed_events import GENESIS_PREV_HASH, sign_event

    sk = bytes(range(32))
    world = World("w", dir=tmp_path)
    registry = ActorRegistry()
    registry.register(Actor(
        "alice", roles={Role.CONTRIBUTOR},
        public_key_hex=ed25519.publickey(sk).hex()))
    e1 = sign_event(actor_id="alice", secret_key=sk, event_type="note",
                    payload={"n": 1}, prev_hash=GENESIS_PREV_HASH,
                    timestamp="2027-01-02T00:00:00Z",
                    world_id="other-world")
    e2 = sign_event(actor_id="alice", secret_key=sk, event_type="note",
                    payload={"n": 2}, prev_hash="f" * 64,
                    timestamp="2027-01-02T00:01:00Z",
                    world_id="other-world")
    world.update(
        {"signed_events": [e1.to_dict(), e2.to_dict()]},
        _allow_reserved={"signed_events"})
    with pytest.raises(PermissionDenied):
        save_registry(world, registry, actor="alice")


def test_save_registry_caches_last_verified_key(tmp_path, monkeypatch):
    # Every event re-verified oldest-first against every retired
    # key: quadratic in keys x events with pure-Python Ed25519.
    from world import World, ed25519, signed_events
    from world.actors import Actor, ActorRegistry, Role, save_registry
    from world.signed_events import GENESIS_PREV_HASH, sign_event

    sk = bytes(range(32))
    world = World("w", dir=tmp_path)
    previous = tuple(
        ed25519.publickey(bytes([i]) * 32).hex() for i in range(1, 11))
    registry = ActorRegistry()
    registry.register(Actor(
        "alice", roles={Role.CONTRIBUTOR},
        public_key_hex=ed25519.publickey(sk).hex(),
        previous_public_key_hexes=previous))
    events, prev = [], GENESIS_PREV_HASH
    for n in range(5):
        e = sign_event(actor_id="alice", secret_key=sk,
                       event_type="note", payload={"n": n},
                       prev_hash=prev,
                       timestamp=f"2027-01-02T00:0{n}:00Z",
                       world_id=world.world_id)
        events.append(e.to_dict())
        prev = e.event_hash
    world.update({"signed_events": events},
                 _allow_reserved={"signed_events"})
    calls = []
    real_verify = signed_events.verify_event

    def counting(event, key):
        calls.append(key)
        return real_verify(event, key)

    monkeypatch.setattr(signed_events, "verify_event", counting)
    save_registry(world, registry, actor="alice")
    # First event may scan retired keys; the rest hit the cache.
    assert len(calls) <= 10 + 5


def test_signed_event_identity_cached(monkeypatch):
    # __eq__/__hash__ rebuilt canonical bytes every call: O(payload)
    # per set/dict operation.
    from world import signed_events
    from world.signed_events import GENESIS_PREV_HASH, sign_event

    ev = sign_event(actor_id="alice", secret_key=bytes(range(32)),
                    event_type="note", payload={"blob": "x" * 5000},
                    prev_hash=GENESIS_PREV_HASH,
                    timestamp="2027-01-02T00:00:00Z")
    calls = []
    real = signed_events._canonical_bytes

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(signed_events, "_canonical_bytes", counting)
    for _ in range(50):
        hash(ev)
    assert ev in {ev}
    assert len(calls) <= 1
    # Post-construction mutation must not be masked by the cache.
    object.__setattr__(ev, "event_type", "tampered")
    monkeypatch.undo()
    fresh = sign_event(actor_id="alice", secret_key=bytes(range(32)),
                       event_type="note", payload={"blob": "x" * 5000},
                       prev_hash=GENESIS_PREV_HASH,
                       timestamp="2027-01-02T00:00:00Z")
    assert ev != fresh


def test_registry_approver_must_be_the_caller(tmp_path):
    # With a registry, naming another approver attested approval
    # by someone who never acted.
    from world import transactions as tx
    from world.actors import Actor, ActorRegistry, Role
    from world.core import World

    registry = ActorRegistry()
    registry.register(Actor("proposer", roles={Role.CONTRIBUTOR}))
    registry.register(Actor("carol", roles={Role.APPROVER}))
    registry.register(Actor("dave", roles={Role.APPROVER}))
    w = World("w", dir=tmp_path)
    tx.propose(w, "t1", "pay", {"requires_approval": True},
               actor="proposer", registry=registry)
    with pytest.raises(tx.TransactionError, match="approver"):
        tx.authorize(w, "t1", actor="carol", approver="dave",
                     registry=registry)
    out = tx.authorize(w, "t1", actor="carol", approver="carol",
                       registry=registry)
    assert out["approver"] == "carol"


def test_tx_record_unknown_fields_rejected(tmp_path):
    # Smuggled admin_override/approved_by persisted through
    # transitions and returned as record content.
    from world import transactions as tx
    from world.core import World

    w = World("w", dir=tmp_path)
    tx.propose(w, "t1", "pay", {}, actor="alice")
    doc = w.state()
    doc[tx.TX_KEY]["t1"]["admin_override"] = True
    doc[tx.TX_KEY]["t1"]["history"][0]["approved_by"] = "ceo"
    w.update(doc, _allow_reserved={tx.TX_KEY})
    with pytest.raises(tx.TransactionError, match="unknown"):
        tx.authorize(w, "t1", actor="bob")


def test_saga_record_unknown_fields_and_compensators_rejected(tmp_path):
    from world import sagas
    from world.core import World

    w = World("w", dir=tmp_path)
    sagas.create_saga(
        w, "s1",
        [{"tx_id": "t1", "kind": "pay", "payload": {}}],
        actor="alice")
    doc = w.state()
    doc[sagas.SAGA_KEY]["s1"]["admin_override"] = True
    doc[sagas.SAGA_KEY]["s1"]["compensators"] = [
        " mallory\u200b", " mallory\u200b"]
    w.update(doc, _allow_reserved={sagas.SAGA_KEY})
    with pytest.raises(sagas.SagaError, match="malformed"):
        sagas.get_saga(w, "s1")


def test_abort_reason_capped_and_display_safe(tmp_path):
    from world import transactions as tx
    from world.core import World

    w = World("w", dir=tmp_path)
    tx.propose(w, "t1", "pay", {}, actor="alice")
    with pytest.raises(ValueError, match="reason"):
        tx.abort(w, "t1", actor="alice", reason="ok\u202eEVIL")
    with pytest.raises(ValueError, match="reason"):
        tx.abort(w, "t1", actor="alice", reason="x" * 100_001)
    out = tx.abort(w, "t1", actor="alice", reason="changed mind\nreally")
    assert out["abort_reason"] == "changed mind\nreally"


def test_long_saga_step_id_compensation_lifecycle_works(tmp_path):
    # A 180-char step id was accepted at declaration, then
    # begin_compensation raised raw idempotency_key-too-long and
    # the saga was stuck with no API path out.
    from world import sagas
    from world import transactions as tx
    from world.core import World

    w = World("w", dir=tmp_path)
    step = "s" * 180
    sagas.create_saga(w, "saga1", [
        {"tx_id": step, "kind": "reserve", "payload": {},
         "compensation": {"kind": "release", "payload": {}}},
        {"tx_id": "charge", "kind": "charge", "payload": {}},
    ], actor="alice")
    tx.authorize(w, step, actor="alice")
    key = tx.begin_execution(w, step, actor="alice")
    tx.record_observation(
        w, step, {"idempotency_key": key, "status": "done"},
        actor="alice")
    tx.verify(w, step, lambda r, p: True, actor="alice")
    tx.commit(w, step, actor="alice")
    tx.abort(w, "charge", actor="alice", reason="failed")
    plan = sagas.begin_compensation(w, "saga1", actor="alice")
    assert plan
    # Over-long identities reject cleanly at declaration.
    with pytest.raises((ValueError, tx.TransactionError)):
        tx.propose(w, "t" * 201, "pay", {}, actor="alice")
    with pytest.raises((ValueError, sagas.SagaError)):
        sagas.create_saga(w, "saga2", [
            {"tx_id": "u" * 195, "kind": "k", "payload": {},
             "compensation": {"kind": "undo", "payload": {}}},
        ], actor="alice")


def test_run_ineligible_task_still_raises_no_route():
    # plan() explains ineligible tasks; run() must still raise
    # NoRouteError, not a misleading no-executor RuntimeError.
    from world.routing import ModelTier, NoRouteError

    tiers = [ModelTier("cheap", 0.16, 0.16, 100, 50)]
    kernel, task = _kernel_with_tiers(tiers, min_capability=99)
    with pytest.raises(NoRouteError):
        kernel.run(task)
