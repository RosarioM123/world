"""Dec 31 session 2: memory import/CLI, kernel budget, hardening."""

from __future__ import annotations

import hashlib
import json

from world.memory import _GENESIS, MemoryStore


def _plant_ledger(store: MemoryStore, event: str, payload: dict) -> None:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    ts = 1.0
    digest = hashlib.sha256(
        f"{_GENESIS}|{ts}|{event}|{body}".encode()
    ).hexdigest()
    store._conn.execute(
        "INSERT INTO memory_ledger(ts, event, payload, prev_hash, hash)"
        " VALUES (?, ?, ?, ?, ?)",
        (ts, event, body, _GENESIS, digest),
    )
    store._conn.commit()


def test_verify_ledger_malformed_payloads_return_false_not_crash():
    # A hash-valid but shape-invalid payload is tampering/corruption;
    # verification must answer False, never raise KeyError.
    for event, payload in (
        ("retract", {"superseded_at": 1.0}),  # no fact_id
        ("retract", {"fact_id": "1", "superseded_at": 1.0}),
        ("retract", {"fact_id": True, "superseded_at": 1.0}),
        ("remember", {"fact_id": 1, "text_hash": "x"}),  # no subject...
    ):
        store = MemoryStore()
        _plant_ledger(store, event, payload)
        assert store.verify_ledger() is False, (event, payload)


def _seeded_store() -> MemoryStore:
    clock = iter([100.0, 100.0, 200.0, 200.0, 300.0, 300.0, 400.0, 400.0])
    store = MemoryStore(now_fn=lambda: next(clock, 500.0))
    store.remember("rosario", "city", "nyc", "Rosario lives in NYC")
    store.remember("rosario", "city", "boston", "Rosario moved to Boston")
    store.remember("world", "status", "alpha", "World is alpha software")
    store.retract("world", "status")
    return store


def test_import_facts_round_trips_export_with_history():
    source = _seeded_store()
    dump = source.export_facts()
    restored = MemoryStore()
    assert restored.import_facts(dump) == len(dump) == 3
    assert restored.verify_ledger() is True
    history = restored.history("rosario", "city")
    assert [f.object for f in history] == ["nyc", "boston"]
    assert history[1].supersedes_id == history[0].id
    assert history[0].superseded_at == history[1].recorded_at
    # Retracted belief stays retracted; past belief still answerable.
    assert restored.current("world", "status") is None
    assert restored.belief_at(
        "rosario", "city", as_of_valid=150.0, as_of_recorded=150.0
    ).object == "nyc"
    assert restored.recall("Boston")[0].fact.object == "boston"


def test_import_facts_refuses_non_empty_store():
    import pytest

    restored = MemoryStore()
    restored.remember("a", "b", "c", "already here")
    with pytest.raises(ValueError, match="empty store"):
        restored.import_facts(_seeded_store().export_facts())


def test_import_facts_validation_is_all_or_nothing():
    import copy

    import pytest

    good = _seeded_store().export_facts()
    bad_variants = []
    v = copy.deepcopy(good); v[1]["surprise"] = 1; bad_variants.append(v)
    v = copy.deepcopy(good); v[0]["text"] = "  "; bad_variants.append(v)
    v = copy.deepcopy(good); v[0]["valid_from"] = float("nan"); bad_variants.append(v)
    v = copy.deepcopy(good); v[0]["recorded_at"] = True; bad_variants.append(v)
    v = copy.deepcopy(good); v[1]["supersedes_id"] = 999; bad_variants.append(v)
    v = copy.deepcopy(good); v[1]["id"] = v[0]["id"]; bad_variants.append(v)
    v = copy.deepcopy(good); v[0]["superseded_at"] = 1.0; bad_variants.append(v)
    v = copy.deepcopy(good); v[2]["valid_to"] = v[2]["valid_from"]; bad_variants.append(v)
    bad_variants.append("not-a-list")
    bad_variants.append([{"subject": "x"}])
    for bad in bad_variants:
        store = MemoryStore()
        with pytest.raises(ValueError):
            store.import_facts(bad)  # type: ignore[arg-type]
        assert store.stats()["facts"] == 0
        # Store stays usable after a rejected import.
        assert store.import_facts(good) == 3
        assert store.verify_ledger() is True


def test_subjects_maps_the_store():
    store = _seeded_store()
    assert store.subjects() == [
        {"subject": "rosario", "facts": 2, "current": 1,
         "predicates": ["city"]},
        {"subject": "world", "facts": 1, "current": 0,
         "predicates": ["status"]},
    ]
    assert MemoryStore().subjects() == []


def test_cli_memory_import_subjects_round_trip(tmp_path, capsys):
    from world.cli import main

    source = _seeded_store()
    dump_file = tmp_path / "dump.json"
    dump_file.write_text(json.dumps(source.export_facts()))
    db = tmp_path / "restored.db"
    assert main([
        "memory", "import", "--db", str(db), "--file", str(dump_file),
    ]) == 0
    assert json.loads(capsys.readouterr().out)["imported"] == 3
    assert main(["memory", "verify", "--db", str(db)]) == 0
    capsys.readouterr()
    assert main(["memory", "subjects", "--db", str(db)]) == 0
    subjects = json.loads(capsys.readouterr().out)
    assert [s["subject"] for s in subjects] == ["rosario", "world"]
    # Re-import into the now-populated store is refused, not merged.
    assert main([
        "memory", "import", "--db", str(db), "--file", str(dump_file),
    ]) == 1
    # Malformed dump: clean error, no .db left behind.
    bad = tmp_path / "bad.json"
    bad.write_text('{"not": "a list"}')
    fresh = tmp_path / "fresh.db"
    assert main([
        "memory", "import", "--db", str(fresh), "--file", str(bad),
    ]) == 1
    assert not fresh.exists()


def test_cli_memory_history_and_current(tmp_path, capsys):
    from world.cli import main

    db = tmp_path / "m.db"
    store = MemoryStore(db)
    store.remember("rosario", "city", "nyc", "Rosario lives in NYC")
    store.remember("rosario", "city", "boston", "Rosario moved to Boston")
    store.close()
    assert main([
        "memory", "history", "--db", str(db), "rosario", "city",
    ]) == 0
    history = json.loads(capsys.readouterr().out)
    assert [h["object"] for h in history] == ["nyc", "boston"]
    assert history[0]["superseded_at"] is not None
    assert main([
        "memory", "current", "--db", str(db), "rosario", "city",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["object"] == "boston"
    assert main([
        "memory", "current", "--db", str(db), "nobody", "city",
    ]) == 0
    assert json.loads(capsys.readouterr().out) is None
