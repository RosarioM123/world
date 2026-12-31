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
