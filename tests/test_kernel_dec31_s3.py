"""Dec 31 session 3: memory CLI write path, kernel ergonomics, hardening."""

from __future__ import annotations

import json

import pytest

from world.memory import MemoryStore


def test_cosine_extreme_magnitudes():
    # Finite-but-huge query embeddings overflowed dot/norm to
    # inf/inf = NaN, so recall silently dropped the vector rank;
    # tiny vectors underflowed to a 0 norm and scored 0.
    from world.memory import _cosine

    assert _cosine([1e308, 1e308], [1e308, 0.0]) == pytest.approx(
        0.7071, abs=1e-3
    )
    assert _cosine([1e-308, 0.0], [1e-308, 0.0]) == pytest.approx(1.0)
    store = MemoryStore()
    store.remember("a", "p", "o", "hello world text")
    from world.memory import HashEmbedder
    scaled = [v * 1e308 for v in HashEmbedder().embed("hello world text")]
    hits = store.recall("hello", embedding=scaled)
    assert hits and hits[0].vector_rank is not None


def test_huge_int_times_and_limits_fail_cleanly():
    # math.isfinite(10**400) raises OverflowError, and a huge
    # recall limit overflowed SQLite's INTEGER binding; both must
    # be the layer's usual ValueError, not a crash type callers
    # do not catch.
    store = MemoryStore()
    with pytest.raises(ValueError):
        store.remember("a", "p", "o", "text", valid_from=10**400)
    with pytest.raises(ValueError):
        store.belief_at("a", "p", as_of_valid=10**400)
    store.remember("a", "p", "o", "hello world text")
    with pytest.raises(ValueError):
        store.recall("hello", limit=10**30)
    with pytest.raises(ValueError):
        store.recall("hello", candidate_pool=10**30)


def test_memory_store_constructor_validates_inputs(tmp_path, monkeypatch):
    # MemoryStore(123) silently created a file literally named
    # "123"; a non-embedder / non-callable clock crashed later at
    # first write with AttributeError/TypeError.
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        MemoryStore(123)  # type: ignore[arg-type]
    assert not (tmp_path / "123").exists()
    with pytest.raises(ValueError):
        MemoryStore(embedder=object())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        MemoryStore(now_fn=42)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        MemoryStore("")


def test_padded_subject_predicate_identity_canonicalizes():
    # " alice " and "alice" were two different subjects: a write
    # under one was invisible to reads under the other, and the
    # supersede chain split across spellings.
    store = MemoryStore()
    store.remember(" alice ", " role ", "x", "Alice is x")
    assert store.current("alice", "role").object == "x"
    store.remember("alice", "role", "y", "Alice is y")
    history = store.history(" alice", "role ")
    assert [f.object for f in history] == ["x", "y"]
    assert history[1].supersedes_id == history[0].id
    assert [s["subject"] for s in store.subjects()] == ["alice"]
    assert store.export_facts(subject=" alice ")[0]["subject"] == "alice"
    assert store.retract("alice ", " role").object == "y"
    assert store.current("alice", "role") is None
