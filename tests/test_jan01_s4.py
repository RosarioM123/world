"""Jan 1 session 4: probe-driven hardening and capability work."""

from __future__ import annotations


def test_future_or_expired_fact_does_not_supersede_current_belief():
    # Recording a scheduled move (valid next month) or a historical
    # fact stamped the current belief superseded immediately, so
    # current() returned None until the future fact became valid.
    from world.memory import MemoryStore

    now = [1000.0]
    m = MemoryStore(now_fn=lambda: now[0])
    m.remember("alice", "city", "NYC", "alice lives in NYC",
               valid_from=0)
    m.remember("alice", "city", "LA", "alice will live in LA",
               valid_from=2000)
    cur = m.current("alice", "city")
    assert cur is not None and cur.object == "NYC"
    # When the scheduled fact becomes valid it is the belief.
    now[0] = 2500.0
    cur = m.current("alice", "city")
    assert cur is not None and cur.object == "LA"
    # A historical fact likewise leaves the present belief alone,
    # while belief_at still answers for its valid window.
    now[0] = 1000.0
    m2 = MemoryStore(now_fn=lambda: now[0])
    m2.remember("bob", "city", "NYC", "bob lives in NYC", valid_from=0)
    m2.remember("bob", "city", "Boston", "bob lived in Boston",
                valid_from=100, valid_to=500)
    cur = m2.current("bob", "city")
    assert cur is not None and cur.object == "NYC"
    past = m2.belief_at("bob", "city", as_of_valid=300,
                        as_of_recorded=1000)
    assert past is not None and past.object == "Boston"
    # Export/restore round-trips a store holding a scheduled fact.
    restored = MemoryStore(now_fn=lambda: now[0])
    restored.import_facts(m.export_facts())
    assert restored.verify_ledger()
    cur = restored.current("alice", "city")
    assert cur is not None and cur.object == "NYC"


def test_verify_ledger_catches_planted_superseded_at():
    # Directly stamping superseded_at hid a current belief while
    # verify_ledger stayed green: no ledger event explained it.
    from world.memory import MemoryStore

    m = MemoryStore(now_fn=lambda: 1000.0)
    f = m.remember("carol", "city", "NYC", "carol in NYC",
                   valid_from=0)
    assert m.verify_ledger()
    m._conn.execute(
        "UPDATE facts SET superseded_at=1000 WHERE id=?", (f.id,)
    )
    m._conn.commit()
    assert m.current("carol", "city") is None
    assert not m.verify_ledger()
    # Legitimate supersede and retract still verify.
    m2 = MemoryStore(now_fn=lambda: 1000.0)
    m2.remember("dan", "city", "NYC", "dan in NYC", valid_from=0)
    m2.remember("dan", "city", "LA", "dan in LA", valid_from=0)
    assert m2.verify_ledger()
    m2.retract("dan", "city")
    assert m2.verify_ledger()
