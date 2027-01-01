"""Jan 1 session 3: probe-driven hardening and capability work."""

from __future__ import annotations

import re
from pathlib import Path

import pytest


def test_dashboard_uses_versioned_api_routes():
    # The shipped dashboard fetched the deprecated /api/* aliases,
    # which are slated for removal; the canonical /api/v1/* routes
    # serve identical shapes from the same router.
    html = (
        Path(__file__).resolve().parents[1] / "static" / "dashboard.html"
    ).read_text(encoding="utf-8")
    fetches = re.findall(r"fetch\('([^']+)'", html)
    assert fetches, "dashboard should fetch its data"
    assert all(path.startswith("/api/v1/") for path in fetches), fetches


def test_replay_read_is_rate_limited(tmp_path, monkeypatch):
    # GET /replay runs full-chain verify + replay per request and
    # was the one expensive unauthenticated read with no limit.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api import middleware as mw
    from world_engine.api.main import app

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "world_rl.db"))
    monkeypatch.delenv("WORLD_API_KEY", raising=False)
    monkeypatch.setenv("WORLD_RATE_LIMIT_ENABLED", "1")
    monkeypatch.setenv("WORLD_RATE_LIMIT_REPLAY_PER_MIN", "2")
    mw.reset_rate_limiter()
    try:
        with TestClient(app) as c:
            assert c.get("/api/v1/replay").status_code == 200
            # Deprecated alias shares the same bucket.
            assert c.get("/api/replay").status_code == 200
            r = c.get("/api/v1/replay")
            assert r.status_code == 429
            assert r.json()["error"]["code"] == "rate_limited"
            assert int(r.headers["Retry-After"]) >= 1
            # Cheap reads stay unrated.
            assert c.get("/api/v1/state").status_code == 200
    finally:
        mw.reset_rate_limiter()


def test_rogue_attack_never_commits_on_huge_entity(tmp_path, monkeypatch):
    # Float spacing swallowed the +999999 overshoot at capacity
    # ~1e22+, so the "illegal" drain landed exactly on zero and
    # COMMITTED, draining the entity it was meant to test.
    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "rogue.db"))
    from world_engine.core import engine

    engine.init_db()
    engine.register_entity("huge", capacity=1.7976931348623157e308,
                           liquidity=1e23)
    outcomes = engine.rogue_agent_attack("huge")
    assert [o["verdict"]["status"] for o in outcomes] == ["REJECTED"] * 3
    after = engine.get_entity("huge")
    assert after["capacity"] == 1.7976931348623157e308
    assert after["available_liquidity"] == 1e23


def test_rogue_spoof_target_is_verified_absent(tmp_path, monkeypatch):
    # The spoof attack used a fixed id; registering that id made
    # the "spoof" a legal credit that COMMITTED.
    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "rogue2.db"))
    from world_engine.core import engine

    engine.init_db()
    engine.register_entity("node_does_not_exist", capacity=5.0,
                           liquidity=5.0)
    outcomes = engine.rogue_agent_attack()
    assert [o["verdict"]["status"] for o in outcomes] == ["REJECTED"] * 3
    after = engine.get_entity("node_does_not_exist")
    assert after["capacity"] == 5.0 and after["available_liquidity"] == 5.0


def test_engine_api_trailing_slash_is_404_not_host_redirect(
    tmp_path, monkeypatch
):
    # Starlette's slash redirect builds Location from the Host
    # header: POST /api/v1/intent/ with a hostile Host returned
    # 307 to that origin, resending body and X-API-Key there.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api.main import app

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "slash.db"))
    monkeypatch.delenv("WORLD_API_KEY", raising=False)
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post(
            "/api/v1/intent/",
            json={"entity_id": "x", "action": "A",
                  "delta_capacity": 0, "delta_cash": 0},
            headers={"Host": "attacker.example"},
            follow_redirects=False,
        )
        assert r.status_code == 404
        assert "attacker.example" not in r.headers.get("location", "")
        r = c.get("/api/v1/state/", headers={"Host": "attacker.example"},
                  follow_redirects=False)
        assert r.status_code == 404


def test_engine_api_body_size_cap_413(tmp_path, monkeypatch):
    # No cap anywhere in the engine API: a multi-MB note was fully
    # buffered and duplicate-key-parsed before pydantic rejected
    # it. The kernel server caps at 1 MiB with 413.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api.main import app

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "body.db"))
    monkeypatch.delenv("WORLD_API_KEY", raising=False)
    monkeypatch.setenv("WORLD_MAX_BODY_BYTES", "1024")
    big = {"entity_id": "x", "action": "A", "delta_capacity": 0,
           "delta_cash": 0, "note": "n" * 4096}
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post("/api/v1/intent", json=big)
        assert r.status_code == 413
        assert r.json()["error"]["code"] == "payload_too_large"
        # Under the cap still reaches validation/handler.
        small = dict(big, note="ok")
        assert c.post("/api/v1/intent", json=small).status_code != 413


def test_rate_limit_buckets_bounded_under_rotating_xff(monkeypatch):
    # Cleanup only deleted expired buckets, so rotating
    # X-Forwarded-For within one window grew the table without
    # bound. New IPs past the cap share one overflow bucket.
    from types import SimpleNamespace

    from world_engine.api import middleware as mw

    monkeypatch.setenv("WORLD_RATE_LIMIT_ENABLED", "1")
    monkeypatch.setattr(mw, "_RATE_MAX_BUCKETS", 8)
    mw.reset_rate_limiter()
    try:
        for i in range(200):
            req = SimpleNamespace(
                method="POST",
                url=SimpleNamespace(path="/api/v1/intent"),
                headers={"x-forwarded-for": f"203.0.113.{i}"},
                client=SimpleNamespace(host="127.0.0.1"),
            )
            mw._check_rate_limit(req)  # type: ignore[arg-type]
        assert len(mw._rate_buckets) <= 9  # cap + shared overflow
    finally:
        mw.reset_rate_limiter()


@pytest.mark.parametrize("bad", [":memory:", "", "   ", " :memory: "])
def test_world_db_path_must_be_real_file(bad, monkeypatch):
    # WORLD_DB_PATH=:memory: init "succeeded" (tables in a
    # throwaway DB) and every later operation crashed with
    # "no such table"; "" did the same, "   " created a file
    # named three spaces. The SDK rejects these; the engine
    # env path never got the same validation.
    from world_engine.core import engine

    monkeypatch.setenv("WORLD_DB_PATH", bad)
    with pytest.raises(ValueError, match="WORLD_DB_PATH"):
        engine.init_db()


@pytest.mark.parametrize("bad_id", ["a/b", "a\x00b", "a\nb", "a\x7fb"])
def test_entity_id_with_slash_or_control_rejected(bad_id, tmp_path, monkeypatch):
    # "a/b" registered fine (201) but lock/unlock address entities
    # by path segment, so it could never be locked via the API.
    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "ent.db"))
    from world_engine.core import engine
    from world_sdk.ledger import LocalLedger

    engine.init_db()
    with pytest.raises(ValueError, match="Invalid entity"):
        engine.register_entity(bad_id, capacity=1.0, liquidity=1.0)
    ledger = LocalLedger(tmp_path / "sdk.db")
    with pytest.raises(ValueError, match="Invalid entity"):
        ledger.register_entity(bad_id, capacity=1.0, liquidity=1.0)


def test_lock_whitespace_entity_id_is_400_not_409(tmp_path, monkeypatch):
    # _lock_error mapped every non-"Unknown entity" ValueError to
    # 409, so a malformed (whitespace) id read as a lock conflict.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api.main import app

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "lock.db"))
    monkeypatch.delenv("WORLD_API_KEY", raising=False)
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post("/api/v1/entities/%20%20/lock")
        assert r.status_code == 400
        r = c.post("/api/v1/entities/nope/lock")
        assert r.status_code == 404


def test_ledger_exact_page_has_no_phantom_cursor(tmp_path, monkeypatch):
    # next_cursor was set whenever the page was full, so an exact
    # multiple of the limit emitted a cursor to an empty page.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api.main import app
    from world_engine.core import engine

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "page.db"))
    monkeypatch.delenv("WORLD_API_KEY", raising=False)
    engine.init_db()
    engine.register_entity("node_a", capacity=1.0, liquidity=1.0)
    engine.register_entity("node_b", capacity=1.0, liquidity=1.0)
    total = len(engine.get_ledger(limit=1000))
    assert total >= 2
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get(f"/api/v1/ledger?limit={total}")
        assert r.status_code == 200
        assert len(r.json()["ledger"]) == total
        assert r.json()["next_cursor"] is None
        # A genuinely partial page still yields a working cursor.
        r = c.get("/api/v1/ledger?limit=1")
        cursor = r.json()["next_cursor"]
        assert cursor is not None
        r2 = c.get(f"/api/v1/ledger?limit=1&cursor={cursor}")
        assert r2.json()["ledger"]


def _craft_engine_row(tmp_path, monkeypatch, *, payload, action="REGISTER_ENTITY",
                      entity="crafted", status="COMMITTED"):
    """Insert one hash-valid ledger row with a crafted payload."""
    import sqlite3

    from world_engine.core import engine

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "craft.db"))
    engine.init_db()
    ts = "2027-01-01T00:00:00+00:00"
    record_hash = engine._hash_record(ts, entity, action, payload, None, status)
    conn = sqlite3.connect(tmp_path / "craft.db")
    conn.execute(
        "INSERT INTO state_ledger (timestamp, entity_id, action, payload,"
        " previous_hash, record_hash, status) VALUES (?,?,?,?,NULL,?,?)",
        (ts, entity, action, payload, record_hash, status),
    )
    conn.commit()
    conn.close()
    return engine


def test_replay_reports_malformed_payload_instead_of_crashing(
    tmp_path, monkeypatch
):
    # Hash-valid REGISTER row missing initial_capacity: verify
    # passed, replay raised KeyError, GET /replay 500'd. The
    # operator diagnostic must report, not crash.
    engine = _craft_engine_row(
        tmp_path, monkeypatch, payload='{"action": "REGISTER_ENTITY"}'
    )
    assert engine.verify_chain() == (True, None)
    report = engine.replay_ledger()
    assert report["chain_ok"] is True
    assert any("malformed" in s for s in report["skipped_actions"])
    # Repair must not run off an incomplete simulation.
    report = engine.replay_ledger(apply=True)
    assert report["applied"] is False


def test_replay_non_json_payload_is_reported(tmp_path, monkeypatch):
    engine = _craft_engine_row(tmp_path, monkeypatch, payload="not json")
    report = engine.replay_ledger()
    assert any("malformed" in s for s in report["skipped_actions"])


def test_verify_chain_blob_payload_returns_false(tmp_path, monkeypatch):
    # BLOB payload raised TypeError inside _hash_record instead
    # of returning (False, tx_id).
    import sqlite3

    from world_engine.core import engine

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "blob.db"))
    engine.init_db()
    conn = sqlite3.connect(tmp_path / "blob.db")
    conn.execute(
        "INSERT INTO state_ledger (timestamp, entity_id, action, payload,"
        " previous_hash, record_hash, status) VALUES (?,?,?,?,NULL,?,?)",
        ("2027-01-01T00:00:00+00:00", "e", "ALLOCATE", b"\x00\x01",
         "0" * 64, "COMMITTED"),
    )
    conn.commit()
    conn.close()
    ok, bad = engine.verify_chain()
    assert ok is False and bad is not None
    assert engine.replay_ledger()["chain_ok"] is False


def test_sdk_import_rejects_row_payload_identity_mismatch(tmp_path):
    # Row entity_id="row_ent", payload entity_id="payload_ent"
    # imported cleanly; SDK replay materialized payload_ent
    # while engine replay trusted the row id, so the same file
    # diverged between implementations.
    import json as _json

    from world_sdk.ledger import LocalLedger, _hash_record

    def row(payload, *, entity="row_ent", action="REGISTER_ENTITY"):
        payload_json = _json.dumps(payload, sort_keys=True)
        ts = "2027-01-01T00:00:00+00:00"
        return {
            "transaction_id": 1,
            "timestamp": ts,
            "entity_id": entity,
            "action": action,
            "payload": payload_json,
            "previous_hash": None,
            "record_hash": _hash_record(
                ts, entity, action, payload_json, None, "COMMITTED"
            ),
            "status": "COMMITTED",
        }

    ledger = LocalLedger(tmp_path / "sdk.db")
    with pytest.raises(ValueError, match="entity_id"):
        ledger.import_ledger_rows([row({
            "action": "REGISTER_ENTITY", "entity_id": "payload_ent",
            "initial_capacity": 1.0, "initial_liquidity": 1.0,
        })])
    with pytest.raises(ValueError, match="entity_id"):
        ledger.import_ledger_rows([row({
            "intent": {"entity_id": "other_ent"},
            "target_capacity": 1.0, "target_cash": 1.0,
        }, action="ALLOCATE")])
    with pytest.raises(ValueError, match="action"):
        ledger.import_ledger_rows([row({
            "action": "LOCK_ENTITY", "entity_id": "row_ent",
        })])
    # Consistent row still imports.
    assert ledger.import_ledger_rows([row({
        "action": "REGISTER_ENTITY", "entity_id": "row_ent",
        "initial_capacity": 1.0, "initial_liquidity": 1.0,
    })]) == 1


def test_client_intent_verdict_survives_sidecar_failure(tmp_path):
    # The ledger committed, then record_timestamp raised on a
    # broken sidecar: caller saw failure and a retry committed
    # again. The sidecar is documented disposable; it must not
    # be able to fail a committed write.
    from world_sdk.client import WorldClient

    client = WorldClient(tmp_path / "ledger.db", tmp_path / "index.db")
    (tmp_path / "index.db").unlink()
    (tmp_path / "index.db").mkdir()
    verdict = client.intent(
        "node_rotterdam_hub", "ALLOCATE", deltas={"capacity": -1.0}
    )
    assert verdict["status"] == "COMMITTED"
    assert client.ledger.latest_height == 1
    # register_entity has the same shape.
    result = client.register_entity("node_new", capacity=1.0, liquidity=1.0)
    assert result["entity_id"] == "node_new"


def test_rebuild_timestamp_index_from_ledger(tmp_path):
    # Docs call the sidecar disposable/rebuildable, but a fresh
    # sidecar against an existing ledger made state_at_time
    # raise for real history with no repair path.
    from world_sdk.client import WorldClient

    client = WorldClient(tmp_path / "ledger.db", tmp_path / "index.db")
    client.intent("node_rotterdam_hub", "ALLOCATE",
                  deltas={"capacity": -1.0})
    client.register_entity("node_new", capacity=1.0, liquidity=1.0)
    # Lose the sidecar entirely.
    (tmp_path / "index.db").unlink()
    fresh = WorldClient(tmp_path / "ledger.db", tmp_path / "index.db")
    with pytest.raises(ValueError, match="No block recorded"):
        fresh.state_at_time("2999-01-01T00:00:00+00:00")
    assert fresh.rebuild_timestamp_index() == 2
    state = fresh.state_at_time("2999-01-01T00:00:00+00:00")
    assert "node_new" in state
    # Idempotent: rebuilding again records the same rows.
    assert fresh.rebuild_timestamp_index() == 2


def test_embedding_search_rejects_mixed_dimension_rows(tmp_path):
    # A row corrupted to dim=3 in a dim-2 sidecar scored ~0
    # silently: _cosine's zip truncated the dot product while
    # the norm kept the extra component.
    import sqlite3
    import struct

    from world_sdk.index import EmbeddingSidecar

    sidecar = EmbeddingSidecar(tmp_path / "idx.db")
    sidecar.add(1, [1.0, 0.0])
    sidecar.add(2, [0.0, 1.0])
    conn = sqlite3.connect(tmp_path / "idx.db")
    conn.execute(
        "UPDATE embeddings SET dim=3, vector=? WHERE block_height=2",
        (struct.pack("<3d", 0.0, 1.0, 999.0),),
    )
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="corrupt embedding"):
        sidecar.search([0.0, 1.0])


def test_embedding_vector_rejects_mapping(tmp_path):
    # add(3, {1: "a", 2: "b"}) stored the dict keys as the
    # vector (1.0, 2.0).
    from world_sdk.index import EmbeddingSidecar

    sidecar = EmbeddingSidecar(tmp_path / "idx.db")
    with pytest.raises(ValueError, match="Invalid vector"):
        sidecar.add(3, {1: "a", 2: "b"})  # type: ignore[arg-type]
    sidecar.add(1, [1.0, 2.0])
    with pytest.raises(ValueError, match="Invalid vector"):
        sidecar.search({1: "a", 2: "b"})  # type: ignore[arg-type]


def test_cli_memory_write_refuses_foreign_db(tmp_path):
    # Read commands refuse foreign DBs untouched, but remember
    # created facts/memory_ledger tables inside a world DB and
    # import left them behind on failure.
    import sqlite3

    from world.cli import main
    from world.core import World

    w = World("w", dir=str(tmp_path))
    world_db = tmp_path / "w.db"
    w.update({"a": 1}, actor="test")
    assert main([
        "memory", "remember", "--db", str(world_db),
        "subj", "pred", "obj", "some text",
    ]) == 1
    conn = sqlite3.connect(world_db)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "facts" not in tables and "memory_ledger" not in tables
    # A fresh path still creates a store.
    fresh = tmp_path / "mem.db"
    assert main([
        "memory", "remember", "--db", str(fresh),
        "subj", "pred", "obj", "some text",
    ]) == 0
    assert fresh.is_file()


def test_client_intent_returns_transaction_id_and_timestamp(tmp_path):
    # LocalLedger.intent returns both; the client stripped them,
    # forcing callers to re-query to correlate a verdict with
    # its block.
    from world_sdk.client import WorldClient

    client = WorldClient(tmp_path / "ledger.db", tmp_path / "index.db")
    verdict = client.intent(
        "node_rotterdam_hub", "ALLOCATE", deltas={"capacity": -1.0}
    )
    assert verdict["transaction_id"] == 1
    assert isinstance(verdict["timestamp"], str) and verdict["timestamp"]
    assert client.state_at_block(verdict["transaction_id"])


def test_cli_empty_import_and_update_many_refused(tmp_path):
    # Empty import exited 0, printed "imported 0 versions", and
    # created the target world; empty update-many printed [].
    # Both read as success for what is almost certainly a wrong
    # or truncated file.
    from world.cli import main

    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    store = str(tmp_path / "store")
    assert main(["--dir", store, "import", "w2",
                 "--file", str(empty)]) == 1
    assert not (tmp_path / "store" / "w2.db").exists()
    assert main(["--dir", store, "update-many", "w3",
                 "--file", str(empty)]) == 1
    assert not (tmp_path / "store" / "w3.db").exists()


def test_transcript_url_is_not_a_speaker_and_mustard_is_not_must():
    # "https://..." parsed as speaker "https"; substring keyword
    # matching classified "mustard" as a CONSTRAINT via "must".
    from world_engine.ingestion.transcript import parse_transcript

    items = parse_transcript(
        "https://example.com/spec is the reference for the build"
    )
    assert items and items[0]["speaker"] == "unknown"
    assert "https://example.com/spec" in items[0]["text"]
    items = parse_transcript(
        "Alice: The mustard budget for Q3 is settled and done"
    )
    assert items[0]["kind"] != "CONSTRAINT"
    # Real keywords and stems still classify.
    items = parse_transcript("Bob: We must ship the release on Friday")
    assert items[0]["kind"] == "CONSTRAINT"
    items = parse_transcript(
        "Bob: Assuming the cache holds, latency stays flat"
    )
    assert items[0]["kind"] == "ASSUMPTION"


def test_kernel_surrogate_executor_output_is_attempt_error(tmp_path):
    # A lone-surrogate output passed the str check, "passed" the
    # contract, then crashed run() at record time with a core
    # ValueError instead of retrying/escalating.
    from tests.test_kernel_loop import _task
    from world.core import World
    from world.kernel import Kernel
    from world.memory import MemoryStore

    def bad(task, tier, recalled, prior):
        return "hello-world empty-ok \ud800"

    def good(task, tier, recalled, prior):
        return "hello-world empty-ok"

    kernel = Kernel(
        memory=MemoryStore(tmp_path / "m.db"),
        world=World("k", dir=tmp_path),
        executors={"free-small": bad, "free-mid": good},
    )
    run = kernel.run(_task())
    assert run.accepted
    assert run.attempts[0].error is not None
    assert "surrogate" in run.attempts[0].error


def test_engine_api_unknown_and_duplicate_query_params_400(
    tmp_path, monkeypatch
):
    # ?limit=1&limit=500 silently took the last value and
    # ?bogus=1 was ignored; the kernel server 400s both, since a
    # typo'd guard param otherwise drops the guard silently.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api.main import app

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "q.db"))
    from world_engine.api import middleware as _mw

    _mw.reset_rate_limiter()
    monkeypatch.delenv("WORLD_API_KEY", raising=False)
    with TestClient(app, raise_server_exceptions=False) as c:
        assert c.get("/api/v1/ledger?limit=1&limit=500").status_code == 400
        assert c.get("/api/v1/state?bogus=1").status_code == 400
        assert c.get("/api/v1/ledger?limit=1").status_code == 200
        assert c.post(
            "/api/v1/rogue-attack?entity_id=node_rotterdam_hub"
        ).status_code == 200
        assert c.post("/api/v1/rogue-attack?bogus=1").status_code == 400


def test_transcript_dry_run_validates_source(tmp_path):
    # --dry-run --source "" exited 0 while the real import
    # would raise; a dry run must validate what it previews.
    from world_engine.ingestion.transcript import main

    f = tmp_path / "t.md"
    f.write_text("Alice: We decided to ship on Friday morning.\n")
    assert main(["--dry-run", "--source", "", str(f)]) == 1
    assert main(["--dry-run", "--source", "chat", str(f)]) == 0
    # Missing file still fails loudly (pinned contract).
    with pytest.raises(FileNotFoundError):
        main([str(tmp_path / "nope.md")])


def test_bodyless_post_routes_reject_json_bodies(tmp_path, monkeypatch):
    # POST /rogue-attack {"entity_id": "huge"} returned 200 and
    # attacked the seed node: entity_id is query-only and the
    # body was silently ignored. Same for lock with a body.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api.main import app

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "bodyless.db"))
    from world_engine.api import middleware as _mw

    _mw.reset_rate_limiter()
    monkeypatch.delenv("WORLD_API_KEY", raising=False)
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post("/api/v1/rogue-attack", json={"entity_id": "huge"})
        assert r.status_code == 400
        r = c.post("/api/v1/entities/node_rotterdam_hub/lock",
                   json={"actor": "x"})
        assert r.status_code == 400
        # No body still works.
        assert c.post("/api/v1/rogue-attack").status_code == 200


def test_state_entities_capped_with_truncation_flag(tmp_path, monkeypatch):
    # GET /state returned every entity unbounded (TECHNICAL_DEBT
    # L-7); a large registry made the dashboard poll huge.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api.main import app
    from world_engine.core import engine

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.delenv("WORLD_API_KEY", raising=False)
    engine.init_db()
    for name in ("node_a", "node_b", "node_c"):
        engine.register_entity(name, capacity=1.0, liquidity=1.0)
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/api/v1/state?limit=2")
        assert r.status_code == 200
        assert len(r.json()["entities"]) == 2
        assert r.json()["entities_truncated"] is True
        r = c.get("/api/v1/state")
        assert len(r.json()["entities"]) == 4  # seed + 3
        assert r.json()["entities_truncated"] is False
        assert c.get("/api/v1/state?limit=0").status_code == 422
