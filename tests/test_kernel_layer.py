"""Bao-inspired kernel layer: routing, contracts, bitemporal memory."""

import sqlite3

import pytest

from world.contracts import ContractGate, LockedSpec, TestContract
from world.memory import HashEmbedder, MemoryStore, quantize_embedding
from world.routing import ModelTier, NoRouteError, Router, TaskProfile

# -- routing ----------------------------------------------------------


def test_router_picks_cheapest_eligible_by_default():
    decision = Router().route(TaskProfile(min_capability=50))
    assert decision.tier.name == "small-fast"
    assert decision.rejected == {}


def test_router_capability_bar_forces_frontier():
    decision = Router().route(TaskProfile(min_capability=90))
    assert decision.tier.name == "frontier"
    assert "capability" in decision.rejected["small-fast"]


def test_router_latency_weight_and_hard_cap():
    fast = Router().route(TaskProfile(min_capability=50, latency_weight=1.0))
    assert fast.tier.name == "small-fast"
    capped = Router().route(TaskProfile(min_capability=50, max_latency_ms=1000))
    assert capped.tier.name == "small-fast"
    assert "p50" in capped.rejected["mid"]


def test_router_no_route_raises_with_reasons():
    with pytest.raises(NoRouteError):
        Router().route(TaskProfile(min_capability=99))


def test_escalation_ladder_is_cheapest_first():
    ladder = Router().escalation_ladder(TaskProfile(min_capability=70))
    assert [t.name for t in ladder] == ["mid", "frontier"]


def test_router_custom_tiers_and_cost_math():
    tier = ModelTier("x", 1.0, 2.0, 100, 10)
    assert tier.estimate_cost(1000, 1000) == 3.0
    assert Router((tier,)).route(TaskProfile()).tier is tier


# -- contracts --------------------------------------------------------


def _spec() -> LockedSpec:
    return LockedSpec(
        "s1",
        "Build the thing",
        ("does X",),
        (TestContract("test_x", "pytest -k x"), TestContract("test_y", "pytest -k y")),
    ).lock()


def test_locked_spec_hash_detects_edits():
    spec = _spec()
    assert spec.is_locked_and_intact
    edited = LockedSpec(
        spec.spec_id, spec.title, ("does X and Z",),
        spec.acceptance_tests, spec.content_hash,
    )
    assert not edited.is_locked_and_intact


def test_gate_requires_red_then_green():
    spec, gate = _spec(), ContractGate()
    assert gate.check_red(spec, {"test_x": False, "test_y": False}).accepted
    assert not gate.check_red(spec, {"test_x": True, "test_y": False}).accepted
    assert not gate.check_red(spec, {"test_x": False}).accepted  # not run
    green = gate.check_green(
        spec, {"test_x": True, "test_y": True},
        builder_spec_hash=spec.content_hash,
    )
    assert green.accepted
    assert not gate.check_green(
        spec, {"test_x": True, "test_y": False},
        builder_spec_hash=spec.content_hash,
    ).accepted
    assert not gate.check_green(
        spec, {"test_x": True, "test_y": True}, builder_spec_hash="0" * 64
    ).accepted


def test_lock_requires_tests():
    with pytest.raises(ValueError):
        LockedSpec("s", "t", (), ()).lock()


# -- memory -----------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.t = 1_000.0

    def __call__(self) -> float:
        self.t += 10.0
        return self.t


def test_supersession_at_write_and_bitemporal_recall(tmp_path):
    clock = Clock()
    store = MemoryStore(tmp_path / "m.db", now_fn=clock)
    old = store.remember("rosario", "role", "intern", "Rosario is an intern")
    t_old = clock.t
    new = store.remember("rosario", "role", "analyst", "Rosario is an analyst")
    assert new.supersedes_id == old.id
    assert store.current("rosario", "role").object == "analyst"
    # Belief as recorded before the supersession still shows the old fact.
    hits = store.recall("Rosario intern", as_of_recorded=t_old)
    assert [h.fact.object for h in hits] == ["intern"]
    hits = store.recall("Rosario analyst")
    assert hits[0].fact.object == "analyst"
    assert store.verify_ledger()


def test_ledger_tamper_detected(tmp_path):
    path = tmp_path / "m.db"
    store = MemoryStore(path, now_fn=Clock())
    store.remember("a", "is", "b", "a is b")
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("UPDATE memory_ledger SET payload='{}' WHERE seq=1")
    conn.commit()
    conn.close()
    assert not MemoryStore(path).verify_ledger()


def test_hybrid_recall_fts_and_vector_ranks(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    store.remember("bao", "is", "kernel", "Bao routes work across models by cost")
    store.remember("world", "is", "state", "World stores persistent agent state")
    store.remember("cat", "is", "pet", "The cat sleeps on the mat")
    hits = store.recall("routes models cost", limit=2)
    assert hits[0].fact.subject == "bao"
    assert hits[0].fts_rank == 1
    assert hits[0].vector_rank is not None
    assert hits[0].score > 0


def test_reranker_hook_controls_order(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    store.remember("a", "is", "x", "alpha beta gamma")
    store.remember("b", "is", "y", "alpha beta delta")
    hits = store.recall(
        "alpha beta", limit=2,
        reranker=lambda q, hs: [h.fact.id for h in reversed(hs)],
    )
    assert len(hits) == 2
    assert hits[0].fact.id > hits[1].fact.id


def test_quantize_embedding_int8_256():
    packed, scale = quantize_embedding([1.0, 0.5, -0.25] + [0.0] * 300)
    assert len(packed) == 256
    assert scale > 0
    packed_short, _ = quantize_embedding([3.0, 4.0])
    assert len(packed_short) == 256


def test_recall_empty_store(tmp_path):
    assert MemoryStore(tmp_path / "m.db").recall("anything") == []


def test_model_tier_rejects_nonsense_values():
    import math

    for kwargs in (
        {"name": " "},
        {"cost_per_1k_input": -1.0},
        {"cost_per_1k_output": math.inf},
        {"p50_latency_ms": math.nan},
        {"capability": 101},
        {"capability": -1},
        {"max_context_tokens": 0},
    ):
        base = {"name": "x", "cost_per_1k_input": 1.0,
                "cost_per_1k_output": 1.0, "p50_latency_ms": 100.0,
                "capability": 50.0}
        base.update(kwargs)
        with pytest.raises(ValueError):
            ModelTier(**base)
    with pytest.raises(ValueError):
        ModelTier("x", 1.0, 1.0, 100, 50).estimate_cost(-1, 0)


def test_task_profile_rejects_nonsense_values():
    for kwargs in (
        {"min_capability": 101},
        {"est_input_tokens": -1},
        {"est_output_tokens": -5},
        {"max_latency_ms": -1.0},
        {"max_cost": float("inf")},
        {"latency_weight": 1.5},
        {"latency_weight": float("nan")},
    ):
        with pytest.raises(ValueError):
            TaskProfile(**kwargs)


def test_router_rejects_duplicate_tier_names():
    tier = ModelTier("dup", 1.0, 1.0, 100, 50)
    with pytest.raises(ValueError, match="unique"):
        Router((tier, tier))


def test_context_window_must_hold_input_plus_output():
    small = ModelTier("small-ctx", 0.1, 0.1, 100, 90, max_context_tokens=2_500)
    big = ModelTier("big-ctx", 5.0, 5.0, 100, 90, max_context_tokens=200_000)
    decision = Router((small, big)).route(
        TaskProfile(est_input_tokens=2_000, est_output_tokens=1_000)
    )
    assert decision.tier.name == "big-ctx"
    assert "context window" in decision.rejected["small-ctx"]


def test_escalation_ladder_equal_cost_escalates_by_capability():
    free_frontier = ModelTier("free-frontier", 0.0, 0.0, 6_000, 95)
    free_small = ModelTier("free-small", 0.0, 0.0, 800, 55)
    free_mid = ModelTier("free-mid", 0.0, 0.0, 2_500, 80)
    ladder = Router((free_frontier, free_mid, free_small)).escalation_ladder(
        TaskProfile(min_capability=50)
    )
    assert [t.name for t in ladder] == ["free-small", "free-mid", "free-frontier"]


def test_spec_and_test_contract_reject_blank_fields():
    with pytest.raises(ValueError):
        TestContract(" ", "pytest -k x")
    with pytest.raises(ValueError):
        TestContract("test_x", " ")
    with pytest.raises(ValueError):
        LockedSpec(" ", "title", ("does X",), (TestContract("t", "c"),))
    with pytest.raises(ValueError):
        LockedSpec("s", "title", ("does X", "does X"),
                   (TestContract("t", "c"),))


def test_gate_rejects_results_for_unknown_tests():
    spec, gate = _spec(), ContractGate()
    # A typo'd test name must not silently count as coverage.
    red = gate.check_red(
        spec, {"test_x": False, "test_y": False, "test_z": False}
    )
    assert not red.accepted
    assert any("unknown test" in r for r in red.reasons)
    green = gate.check_green(
        spec,
        {"test_x": True, "test_y": True, "extra": True},
        builder_spec_hash=spec.content_hash,
    )
    assert not green.accepted


def test_locked_spec_dict_roundtrip_preserves_hash_check():
    import json

    spec = _spec()
    restored = LockedSpec.from_dict(json.loads(json.dumps(spec.to_dict())))
    assert restored == spec
    assert restored.is_locked_and_intact
    tampered = spec.to_dict()
    tampered["requirements"] = ["does X and quietly more"]
    assert not LockedSpec.from_dict(tampered).is_locked_and_intact


def test_embedding_helpers_reject_nonsense():
    with pytest.raises(ValueError):
        HashEmbedder(dim=0)
    with pytest.raises(ValueError):
        quantize_embedding([])
    with pytest.raises(ValueError):
        quantize_embedding([1.0, float("nan")])
    with pytest.raises(ValueError):
        quantize_embedding([1.0], dim=0)
    # Zero vector stays legal (empty text): quantizes to all zeros.
    packed, _scale = quantize_embedding([0.0, 0.0])
    assert set(packed) == {0}


def test_remember_rejects_blank_fields_and_bad_valid_window(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    with pytest.raises(ValueError):
        store.remember(" ", "is", "b", "a is b")
    with pytest.raises(ValueError):
        store.remember("a", "is", "b", " ")
    with pytest.raises(ValueError):
        store.remember("a", "is", "b", "a is b",
                       valid_from=200.0, valid_to=200.0)
    with pytest.raises(ValueError):
        store.remember("a", "is", "b", "a is b", valid_from=float("inf"))
    assert store.current("a", "is") is None  # nothing half-written


def test_recall_rejects_bad_bounds(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    store.remember("a", "is", "b", "a is b")
    for kwargs in (
        {"limit": 0},
        {"limit": -1},
        {"candidate_pool": 0},
        {"as_of_valid": float("nan")},
        {"embedding": []},
        {"embedding": [float("inf")]},
    ):
        with pytest.raises(ValueError):
            store.recall("a", **kwargs)


def test_reranker_duplicate_and_unknown_ids_are_deduped(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    first = store.remember("a", "is", "x", "alpha beta gamma")
    second = store.remember("b", "is", "y", "alpha beta delta")
    hits = store.recall(
        "alpha beta", limit=5,
        reranker=lambda q, hs: [second.id, second.id, 999_999],
    )
    assert [h.fact.id for h in hits] == [second.id, first.id]


def test_recall_tokenizes_unicode_text(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    store.remember("proyecto", "ciudad", "Bogotá",
                   "La oficina principal está en Bogotá")
    store.remember("project", "city", "Austin",
                   "The main office is in Austin")
    hits = store.recall("oficina Bogotá", limit=2)
    assert hits[0].fact.object == "Bogotá"
    assert hits[0].fts_rank == 1
    assert any(HashEmbedder().embed("Bogotá oficina"))


def test_history_and_belief_at_both_time_axes(tmp_path):
    clock = Clock()
    store = MemoryStore(tmp_path / "m.db", now_fn=clock)
    store.remember("rosario", "role", "intern", "Rosario is an intern",
                   valid_from=100.0, valid_to=500.0)
    t_intern_recorded = clock.t
    store.remember("rosario", "role", "analyst", "Rosario is an analyst",
                   valid_from=500.0)
    assert [f.object for f in store.history("rosario", "role")] == [
        "intern", "analyst",
    ]
    # Believed then, about a valid time inside the intern window.
    past = store.belief_at("rosario", "role", as_of_valid=300.0,
                           as_of_recorded=t_intern_recorded)
    assert past is not None and past.object == "intern"
    # Same valid time, believed now: superseded, so no belief.
    assert store.belief_at("rosario", "role", as_of_valid=300.0) is None
    now_belief = store.belief_at("rosario", "role", as_of_valid=600.0)
    assert now_belief is not None and now_belief.object == "analyst"
    assert store.history("nobody", "nothing") == []


def test_retract_withdraws_belief_but_keeps_history(tmp_path):
    clock = Clock()
    store = MemoryStore(tmp_path / "m.db", now_fn=clock)
    store.remember("a", "is", "b", "a is b")
    t_believed = clock.t
    retracted = store.retract("a", "is")
    assert retracted is not None and retracted.object == "b"
    assert store.current("a", "is") is None
    assert store.recall("a is b") == []
    # Past belief and history survive the retraction.
    past = store.belief_at("a", "is", as_of_recorded=t_believed)
    assert past is not None and past.object == "b"
    assert len(store.history("a", "is")) == 1
    assert store.verify_ledger()
    assert store.retract("a", "is") is None  # nothing left to withdraw


def test_ledger_detects_direct_fact_text_edit(tmp_path):
    path = tmp_path / "m.db"
    store = MemoryStore(path, now_fn=Clock())
    store.remember("a", "is", "b", "a is b")
    assert store.verify_ledger()
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("UPDATE facts SET text='a is secretly c' WHERE id=1")
    conn.commit()
    conn.close()
    assert not MemoryStore(path).verify_ledger()


def test_memory_store_context_manager_closes(tmp_path):
    path = tmp_path / "m.db"
    with MemoryStore(path, now_fn=Clock()) as store:
        store.remember("a", "is", "b", "a is b")
    with pytest.raises(sqlite3.ProgrammingError):
        store.current("a", "is")
    # Data survived the close.
    with MemoryStore(path) as reopened:
        assert reopened.current("a", "is").object == "b"


def test_locked_spec_freezes_caller_lists():
    # Mutating the caller's list after lock() must not change the
    # sealed spec's content under its hash.
    reqs = ["lowercase"]
    tests = [TestContract("basic", "check")]
    spec = LockedSpec("s", "t", reqs, tests).lock()  # type: ignore[arg-type]
    reqs.append("evil")
    tests.append(TestContract("extra", "check"))
    assert spec.requirements == ("lowercase",)
    assert len(spec.acceptance_tests) == 1
    assert spec.is_locked_and_intact


def test_locked_spec_rejects_string_requirements():
    with pytest.raises(ValueError, match="requirements"):
        LockedSpec("s", "t", "lowercase", (TestContract("a", "c"),))  # type: ignore[arg-type]


def test_spec_from_dict_rejects_malformed_payloads():
    base = {
        "spec_id": "s", "title": "t", "requirements": ["r"],
        "acceptance_tests": [{"name": "a", "check": "c"}],
    }
    assert LockedSpec.from_dict(dict(base)).spec_id == "s"
    for bad in (
        {**base, "requirements": "abc"},
        {**base, "spec_id": 123},
        {**base, "acceptance_tests": {"name": "a"}},
        {**base, "acceptance_tests": [{"name": "a"}]},
        {**base, "content_hash": 42},
        "not-a-dict",
    ):
        with pytest.raises(ValueError):
            LockedSpec.from_dict(bad)  # type: ignore[arg-type]


def test_gate_rejects_non_bool_results():
    spec = LockedSpec("s", "t", ("r",), (TestContract("a", "c"),)).lock()
    gate = ContractGate()
    # The string "false" is truthy; it must never read as a green pass.
    for bad in ({"a": "false"}, {"a": 1}, {"a": None}, ["a"]):
        verdict = gate.check_green(
            spec, bad, builder_spec_hash=spec.content_hash  # type: ignore[arg-type]
        )
        assert not verdict.accepted
    assert not gate.check_red(spec, {"a": 0}).accepted  # type: ignore[dict-item]
    assert gate.check_red(spec, {"a": False}).accepted


def test_estimate_cost_rejects_non_int_tokens():
    tier = ModelTier("t", 1.0, 2.0, 100, 50)
    assert tier.estimate_cost(1000, 1000) == 3.0
    for bad in (True, 1.5, "100", None):
        with pytest.raises(ValueError):
            tier.estimate_cost(bad, 0)  # type: ignore[arg-type]


def test_router_freezes_tier_list():
    tiers = [ModelTier("a", 0.0, 0.0, 100, 50)]
    router = Router(tiers)  # type: ignore[arg-type]
    tiers.append(ModelTier("b", 0.0, 0.0, 100, 99))
    assert [t.name for t in router.tiers] == ["a"]
    with pytest.raises(ValueError, match="ModelTier"):
        Router(["a"])  # type: ignore[list-item]


def test_quantize_embedding_survives_huge_finite_values():
    packed, scale = quantize_embedding([1e308, 1e308], dim=2)
    assert packed != b"\x00\x00"  # was all-zero via inf norm
    assert scale > 0
    with pytest.raises(ValueError):
        quantize_embedding(["1.0", "2.0"], dim=2)  # type: ignore[list-item]


def test_memory_rejects_non_string_fields_and_bool_times():
    store = MemoryStore()
    with pytest.raises(ValueError, match="subject"):
        store.remember(123, "p", "o", "text")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="valid_from"):
        store.remember("s", "p", "o", "text", valid_from=True)
    with pytest.raises(ValueError, match="subject"):
        store.current("", "p")
    with pytest.raises(ValueError, match="predicate"):
        store.retract("s", "  ")


def test_verify_ledger_detects_embedding_tamper():
    store = MemoryStore()
    fact = store.remember("s", "p", "o", "hello world")
    assert store.verify_ledger()
    store._conn.execute(
        "UPDATE facts SET embedding=? WHERE id=?", (b"\x00" * 256, fact.id)
    )
    store._conn.commit()
    assert not store.verify_ledger()


def test_verify_ledger_detects_history_tamper():
    for tamper in (
        "UPDATE facts SET recorded_at=recorded_at+1000 WHERE id=2",
        "UPDATE facts SET supersedes_id=NULL WHERE id=2",
        "UPDATE facts SET superseded_at=NULL WHERE id=1",
    ):
        store = MemoryStore()
        store.remember("s", "p", "one", "first belief")
        store.remember("s", "p", "two", "second belief")
        assert store.verify_ledger()
        store._conn.execute(tamper)
        store._conn.commit()
        assert not store.verify_ledger(), tamper
    store = MemoryStore()
    fact = store.remember("s", "p", "o", "to retract")
    store.retract("s", "p")
    assert store.verify_ledger()
    store._conn.execute(
        "UPDATE facts SET superseded_at=NULL WHERE id=?", (fact.id,)
    )
    store._conn.commit()
    assert not store.verify_ledger()


def test_recall_fts_pool_not_eaten_by_invisible_facts():
    store = MemoryStore()
    store.remember("s", "old", "o", "zebra visible fact")
    for i in range(60):
        store.remember(
            "s", f"future{i}", "o", "zebra future fact",
            valid_from=9_999_999_999.0,
        )
    hits = store.recall("zebra", limit=5, candidate_pool=10)
    assert hits and hits[0].fact.predicate == "old"
    assert hits[0].fts_rank == 1


def test_current_respects_valid_window():
    clock = [1000.0]
    store = MemoryStore(now_fn=lambda: clock[0])
    store.remember("s", "expired", "o", "old", valid_from=0.0, valid_to=500.0)
    store.remember("s", "future", "o", "later", valid_from=2000.0)
    store.remember("s", "live", "o", "now", valid_from=0.0)
    assert store.current("s", "expired") is None
    assert store.current("s", "future") is None
    assert store.current("s", "live") is not None


def test_recall_limit_above_candidate_pool_still_fills():
    store = MemoryStore()
    for i in range(5):
        store.remember("s", f"p{i}", "o", f"shared topic fact {i}")
    hits = store.recall("shared topic", limit=5, candidate_pool=2)
    assert len(hits) == 5


def test_recall_rejects_nan_embedder_and_bad_reranker_output():
    class NanEmbedder:
        def embed(self, text):
            return [float("nan")] * 8

    store = MemoryStore()
    store.remember("s", "p", "o", "hello world")
    store._embedder = NanEmbedder()  # type: ignore[assignment]
    with pytest.raises(ValueError, match="query embedding"):
        store.recall("hello")
    store2 = MemoryStore()
    store2.remember("s", "p", "o", "hello world")
    hits = store2.recall("hello", reranker=lambda q, h: "oops")  # type: ignore[arg-type,return-value]
    assert len(hits) == 1


def test_remember_supersedes_all_current_rows():
    store = MemoryStore()
    store.remember("s", "p", "one", "first belief")
    # Simulate a second current row from a concurrent writer.
    store._conn.execute(
        "INSERT INTO facts(subject,predicate,object,text,valid_from,"
        "recorded_at) VALUES ('s','p','stale','stale belief',0,0)"
    )
    store._conn.commit()
    store.remember("s", "p", "two", "second belief")
    current = [
        f for f in store.history("s", "p") if f.superseded_at is None
    ]
    assert [f.object for f in current] == ["two"]


def test_memory_store_file_db_uses_wal_and_busy_timeout(tmp_path):
    store = MemoryStore(tmp_path / "m.db")
    mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
    busy = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
    fk = store._conn.execute("PRAGMA foreign_keys").fetchone()[0]
    assert mode.lower() == "wal"
    assert busy == 30000
    assert fk == 1
    store.close()


def test_router_free_tiers_at_zero_latency_weight_pick_smallest():
    tiers = (
        ModelTier("free-frontier", 0.0, 0.0, 6_000, 95),
        ModelTier("free-mid", 0.0, 0.0, 2_500, 80),
        ModelTier("free-small", 0.0, 0.0, 800, 55),
    )
    decision = Router(tiers).route(TaskProfile(latency_weight=0.0))
    assert decision.tier.name == "free-small"


def test_vacuous_spec_rejected_at_construction_and_from_dict():
    with pytest.raises(ValueError, match="requirement"):
        LockedSpec("s", "t", (), (TestContract("a", "c"),))
    with pytest.raises(ValueError, match="acceptance test"):
        LockedSpec("s", "t", ("r",), ())
    with pytest.raises(ValueError, match="unique"):
        LockedSpec(
            "s", "t", ("r",),
            (TestContract("a", "c1"), TestContract("a", "c2")),
        )
    with pytest.raises(ValueError):
        LockedSpec.from_dict({
            "spec_id": "s", "title": "t", "requirements": [],
            "acceptance_tests": [], "content_hash": "0" * 64,
        })


def test_verify_ledger_detects_embedding_scale_tamper(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    store.remember("a", "is", "b", "alpha beta gamma")
    assert store.verify_ledger()
    store._conn.execute(
        "UPDATE facts SET embedding_scale = -embedding_scale"
    )
    store._conn.commit()
    assert not store.verify_ledger()


def test_verify_ledger_detects_fts_tamper(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    store.remember("a", "is", "b", "alpha beta gamma")
    assert store.verify_ledger()
    store._conn.execute(
        "UPDATE facts_fts SET text='poisonedterm'"
    )
    store._conn.commit()
    assert not store.verify_ledger()


def test_recall_relevance_floor(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    store.remember("a", "is", "b", "alpha beta gamma")
    store.remember("c", "is", "d", "delta epsilon zeta")
    assert store.recall("!!!") == []
    # Exactly opposite query vector: no vector rank, no hit.
    fact_vec = store._conn.execute(
        "SELECT embedding, embedding_scale FROM facts WHERE id=1"
    ).fetchone()
    from world.memory import _dequantize

    opposite = [-v for v in _dequantize(
        fact_vec["embedding"], fact_vec["embedding_scale"]
    )]
    hits = store.recall("unrelatedterm", embedding=opposite)
    assert all(h.fact.id != 1 for h in hits)


def test_reranker_sees_full_candidate_pool(tmp_path):
    store = MemoryStore(tmp_path / "m.db", now_fn=Clock())
    for i in range(60):
        store.remember(f"s{i}", "is", f"o{i}", f"common term fact {i}")
    seen = {}

    def reranker(query, hits):
        seen["n"] = len(hits)
        return [h.fact.id for h in reversed(hits)]

    hits = store.recall(
        "common term", limit=5, candidate_pool=50, reranker=reranker
    )
    assert seen["n"] == 50
    assert len(hits) == 5
