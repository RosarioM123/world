"""Jan 1 session 2: recovery follow-ups and probe-backlog hardening."""

from __future__ import annotations

from typing import Self

import pytest


class LyingStr(str):
    """Stored text differs from what str methods report."""

    def __new__(cls, real: str) -> Self:
        return super().__new__(cls, real)

    def replace(self, *args: object, **kwargs: object) -> str:  # type: ignore[override]
        return "safe"

    def __contains__(self, item: object) -> bool:
        return False

    def startswith(self, *args: object, **kwargs: object) -> bool:  # type: ignore[override]
        return False

    def strip(self, *args: object, **kwargs: object) -> str:  # type: ignore[override]
        return "safe"


def test_model_spec_lying_str_cannot_traverse_cache(tmp_path):
    # A name subclass with lying replace/__contains__/startswith
    # accepted "../evil" as the cache directory name.
    from world.local_models import ModelSpec, ensure_model_files

    with pytest.raises(ValueError, match="ModelSpec"):
        ModelSpec(name=LyingStr("../evil"), repo="a/b")
    with pytest.raises(ValueError, match="ModelSpec"):
        ModelSpec(name="m", repo=LyingStr("../evil"))
    with pytest.raises(ValueError, match="ModelSpec"):
        ModelSpec(name="m", repo="a/b", onnx_path=LyingStr("../../evil"))
    # A spec mutated after construction is re-validated from its
    # stored fields before any download path is built.
    spec = ModelSpec(name="m", repo="a/b")
    object.__setattr__(spec, "name", "../evil")
    with pytest.raises(ValueError, match="ModelSpec"):
        ensure_model_files(spec, cache_dir=tmp_path)
    assert not (tmp_path.parent / "evil").exists()
    # Valid specs store plain strings.
    ok = ModelSpec(name=LyingStr("m"), repo="a/b")
    assert type(ok.name) is str and ok.name == "m"


def _ledger_row(tx_id, payload, *, entity="node_rotterdam_hub",
                action="ALLOCATE", status="COMMITTED", prev=None,
                timestamp="2027-01-01T00:00:00+00:00"):
    from world_sdk.ledger import _hash_record

    return {
        "transaction_id": tx_id,
        "timestamp": timestamp,
        "entity_id": entity,
        "action": action,
        "payload": payload,
        "previous_hash": prev,
        "record_hash": _hash_record(
            timestamp, entity, action, payload, prev, status
        ),
        "status": status,
    }


def test_sdk_import_rejects_non_json_payload_before_insert(tmp_path):
    # A correct-hash row with a non-JSON payload imported cleanly,
    # wiped entities to seed in rebuild, and broke replay_to for
    # good. Validation must happen before the row lands.
    import json

    from world_sdk.ledger import LocalLedger

    ledger = LocalLedger(tmp_path / "l.db")
    ledger.register_entity("extra", 10.0, 20.0)
    before = ledger.latest_height
    for bad in ("not json", "[1,2]", '"text"', "123", "null"):
        row = _ledger_row(before + 1, bad,
                          prev=ledger.get_ledger(limit=1)[0]["record_hash"])
        with pytest.raises(ValueError, match="payload"):
            ledger.import_ledger_rows([row])
    assert ledger.latest_height == before
    assert ledger.get_entity("extra") is not None
    assert ledger.verify_chain() == (True, None)
    # A well-formed payload still imports.
    good = _ledger_row(
        before + 1,
        json.dumps({"intent": {"entity_id": "extra"},
                    "target_capacity": 9.0, "target_cash": 19.0}),
        entity="extra",
        prev=ledger.get_ledger(limit=1)[0]["record_hash"],
    )
    assert ledger.import_ledger_rows([good]) == 1
    assert ledger.get_entity("extra")["capacity"] == 9.0


def test_sdk_import_rejects_string_numeric_payload_fields(tmp_path):
    # A string target_capacity imported and crashed the next
    # intent (str + float); bool/NaN/inf targets poison state
    # the same way. Numeric payload fields must be finite
    # numbers or null before insert.
    import json

    from world_sdk.ledger import LocalLedger

    ledger = LocalLedger(tmp_path / "l.db")
    ledger.intent("node_rotterdam_hub", "ALLOCATE", {"capacity": -1.0})
    prev = ledger.get_ledger(limit=1)[0]["record_hash"]
    bad_payloads = [
        {"intent": {"entity_id": "node_rotterdam_hub"},
         "target_capacity": "999", "target_cash": 1.0},
        {"intent": {"entity_id": "node_rotterdam_hub"},
         "target_capacity": 1.0, "target_cash": True},
        {"action": "REGISTER_ENTITY", "entity_id": "x",
         "initial_capacity": "10", "initial_liquidity": 1.0},
        {"action": "LOCK_ENTITY", "entity_id": "x",
         "previous_capacity": None, "previous_cash": "5"},
    ]
    for payload in bad_payloads:
        row = _ledger_row(99, json.dumps(payload), prev=prev)
        with pytest.raises(ValueError, match="payload"):
            ledger.import_ledger_rows([row])
    # NaN/Infinity are not strict JSON numbers either.
    for raw in ('{"target_capacity": NaN}', '{"target_cash": Infinity}'):
        row = _ledger_row(99, raw, prev=prev)
        with pytest.raises(ValueError, match="payload"):
            ledger.import_ledger_rows([row])
    assert ledger.latest_height == 1
    # Null targets (unknown-entity REJECTED rows) still import.
    ok = _ledger_row(
        2,
        json.dumps({"intent": {"entity_id": "ghost"},
                    "target_capacity": None, "target_cash": None}),
        entity="ghost", status="REJECTED", prev=prev,
    )
    assert ledger.import_ledger_rows([ok]) == 1


def test_sdk_rebuild_entities_is_transactional(tmp_path):
    # Rebuild deleted entities and committed the seed before
    # replaying; a replay crash left materialized state wiped
    # even though the ledger was intact.
    import sqlite3

    from world_sdk.ledger import LocalLedger

    path = tmp_path / "l.db"
    ledger = LocalLedger(path)
    ledger.register_entity("extra", 10.0, 20.0)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO state_ledger (transaction_id, timestamp,"
            " entity_id, action, payload, previous_hash,"
            " record_hash, status) VALUES (99, 't', 'extra',"
            " 'ALLOCATE', 'not json', NULL, 'x', 'COMMITTED')"
        )
    with pytest.raises(ValueError):
        ledger._rebuild_entities()
    assert ledger.get_entity("extra") is not None
    assert ledger.get_entity("extra")["capacity"] == 10.0


def test_client_import_timestamps_only_for_landed_rows(tmp_path):
    # Skipped/forged duplicate rows overwrote the timestamp
    # index, and a bad timestamp raised only after the ledger
    # row had landed.
    import json

    from world_sdk import WorldClient

    client = WorldClient(tmp_path / "l.db", tmp_path / "i.db")
    payload = json.dumps({"intent": {"entity_id": "node_rotterdam_hub"},
                          "target_capacity": 999.0,
                          "target_cash": 50000.0})
    row = _ledger_row(1, payload, timestamp="2027-01-01T00:00:00+00:00")
    assert client.import_ledger_rows([row]) == 1
    assert client.index.resolve("2027-06-01T00:00:00+00:00") == 1
    # Forged duplicate: same id, different time/hash, skipped by
    # the ledger; its timestamp must not enter the index.
    forged = _ledger_row(1, payload, timestamp="2026-01-01T00:00:00+00:00")
    assert client.import_ledger_rows([forged]) == 0
    assert client.index.resolve("2026-06-01T00:00:00+00:00") is None
    # Bad timestamp fails before the row lands.
    bad = _ledger_row(2, payload, timestamp="not-a-time",
                      prev=row["record_hash"])
    with pytest.raises(ValueError):
        client.import_ledger_rows([bad])
    assert client.latest_height() == 1


def test_surrogate_text_rejected_before_commit(isolated_db, tmp_path):
    # A lone-surrogate note/actor committed via the engine, then
    # every render of that row 500'd on UTF-8 encoding and a
    # retry duplicated it. Reject non-UTF-8 text up front.
    from world_engine.core.engine import (
        IntentTransaction,
        execute_deterministic_transition,
        get_ledger,
        register_entity,
    )
    from world_sdk.ledger import LocalLedger

    bad = "bad\ud800note"
    for kwargs in ({"note": bad}, {"actor": bad},
                   {"idempotency_key": bad}):
        with pytest.raises(ValueError, match="UTF-8"):
            execute_deterministic_transition(IntentTransaction(
                "node_rotterdam_hub", "ALLOCATE", 0.0, 0.0, **kwargs))
    with pytest.raises(ValueError, match="UTF-8"):
        execute_deterministic_transition(IntentTransaction(
            bad, "ALLOCATE", 0.0, 0.0))
    with pytest.raises(ValueError, match="UTF-8"):
        register_entity("x", 1.0, 1.0, actor=bad)
    assert get_ledger() == []
    ledger = LocalLedger(tmp_path / "l.db")
    with pytest.raises(ValueError, match="UTF-8"):
        ledger.intent("node_rotterdam_hub", "ALLOCATE", note=bad)
    with pytest.raises(ValueError, match="UTF-8"):
        ledger.register_entity("y", 1.0, 1.0, actor=bad)
    assert ledger.latest_height == 0


def test_get_ledger_bad_params_are_400_not_500(tmp_path, monkeypatch):
    # Empty entity_id and a cursor past SQLite int64 reached
    # get_ledger's ValueError uncaught and 500'd.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api.main import app

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "api.db"))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get(
            "/api/v1/ledger", params={"entity_id": ""}
        ).status_code == 400
        assert client.get(
            "/api/v1/ledger", params={"cursor": 2**70}
        ).status_code == 400
        assert client.get("/api/v1/ledger").status_code == 200


def test_replay_apply_must_be_bool(isolated_db):
    # replay_ledger(apply="false") performed the repair: any
    # truthy string flipped a verify-only call into a write.
    from world_engine.core.engine import replay_ledger

    for bad in ("false", "true", 1, 0, None, []):
        with pytest.raises(ValueError, match="apply"):
            replay_ledger(apply=bad)  # type: ignore[arg-type]
    assert replay_ledger()["applied"] is False
    assert replay_ledger(apply=True)["applied"] is True


def test_import_transcript_dry_run_must_be_bool(isolated_db):
    # dry_run="false" silently previewed instead of importing;
    # dry_run=0/"yes" coerced the other way.
    from world_engine.ingestion.transcript import import_transcript

    text = "Decision: we will ship the ledger on Friday.\n"
    for bad in ("false", "true", 1, 0, None):
        with pytest.raises(ValueError, match="dry_run"):
            import_transcript(text, dry_run=bad)  # type: ignore[arg-type]
    assert import_transcript(text, dry_run=True)["dry_run"] is True


def test_cli_memory_read_does_not_create_tables_in_foreign_db(tmp_path):
    # memory stats/verify/recall on a foreign world DB created
    # memory tables inside it instead of refusing.
    import sqlite3

    from world.cli import main

    foreign = tmp_path / "foreign.db"
    with sqlite3.connect(foreign) as conn:
        conn.execute("CREATE TABLE versions (id INTEGER)")
    assert main(["memory", "stats", "--db", str(foreign)]) == 1
    with sqlite3.connect(foreign) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"versions"}
    # A real store still reads fine.
    real = tmp_path / "mem.db"
    assert main(["memory", "remember", "--db", str(real),
                 "rosario", "likes", "tea", "Rosario likes tea"]) == 0
    assert main(["memory", "stats", "--db", str(real)]) == 0


def test_whitespace_only_names_rejected(isolated_db, tmp_path):
    # Whitespace-only entity/action/actor committed as invisible
    # identities nobody can address again.
    from world_engine.core.engine import (
        IntentTransaction,
        execute_deterministic_transition,
        lock_entity,
        register_entity,
    )
    from world_sdk.ledger import LocalLedger

    for kwargs in ({"entity_id": "  "}, {"action": " \t"}):
        base = {"entity_id": "node_rotterdam_hub", "action": "ALLOCATE"}
        base.update(kwargs)
        with pytest.raises(ValueError, match="non-empty"):
            execute_deterministic_transition(IntentTransaction(
                base["entity_id"], base["action"], 0.0, 0.0))
    with pytest.raises(ValueError, match="non-empty"):
        execute_deterministic_transition(IntentTransaction(
            "node_rotterdam_hub", "ALLOCATE", 0.0, 0.0, actor="  "))
    with pytest.raises(ValueError, match="non-empty"):
        register_entity("  ", 1.0, 1.0)
    with pytest.raises(ValueError, match="non-empty"):
        register_entity("x", 1.0, 1.0, actor=" ")
    with pytest.raises(ValueError, match="non-empty"):
        lock_entity("  ")
    ledger = LocalLedger(tmp_path / "l.db")
    with pytest.raises(ValueError, match="non-empty"):
        ledger.intent("  ", "ALLOCATE")
    with pytest.raises(ValueError, match="non-empty"):
        ledger.intent("node_rotterdam_hub", "ALLOCATE", actor=" ")
    with pytest.raises(ValueError, match="non-empty"):
        ledger.register_entity(" ", 1.0, 1.0)


def test_rogue_attack_padded_target_still_targets_entity(isolated_db):
    # rogue_agent_attack(" node_rotterdam_hub ") attacked a
    # padded unknown id: every verdict REJECTED, but the real
    # node was never tested and the audit rows name a ghost.
    from world_engine.core.engine import rogue_agent_attack

    outcomes = rogue_agent_attack("  node_rotterdam_hub  ")
    assert outcomes[0]["intent"]["entity_id"] == "node_rotterdam_hub"
    assert all(o["verdict"]["status"] == "REJECTED" for o in outcomes)


def test_rate_limit_enabled_env_spellings(monkeypatch):
    # WORLD_RATE_LIMIT_ENABLED=true silently disabled limiting:
    # only the exact string "1" enabled it.
    from types import SimpleNamespace

    from world_engine.api.middleware import (
        _check_rate_limit,
        reset_rate_limiter,
    )

    def req():
        return SimpleNamespace(
            method="POST",
            url=SimpleNamespace(path="/api/v1/rogue-attack"),
            headers={},
            client=SimpleNamespace(host="203.0.113.9"),
        )

    monkeypatch.setenv("WORLD_RATE_LIMIT_ROGUE_PER_MIN", "1")
    for enabled in ("1", "true", "TRUE", "yes", "on", " true "):
        reset_rate_limiter()
        monkeypatch.setenv("WORLD_RATE_LIMIT_ENABLED", enabled)
        assert _check_rate_limit(req()) is None
        limited = _check_rate_limit(req())
        assert limited is not None and limited.status_code == 429, enabled
    for disabled in ("0", "false", "no", "off"):
        reset_rate_limiter()
        monkeypatch.setenv("WORLD_RATE_LIMIT_ENABLED", disabled)
        assert _check_rate_limit(req()) is None
        assert _check_rate_limit(req()) is None, disabled
    # Garbage fails safe: limiting stays on.
    reset_rate_limiter()
    monkeypatch.setenv("WORLD_RATE_LIMIT_ENABLED", "banana")
    assert _check_rate_limit(req()) is None
    assert _check_rate_limit(req()) is not None
    reset_rate_limiter()


def test_client_ip_skips_empty_xff_entries():
    # "X-Forwarded-For: , 203.0.113.9" bucketed every such
    # caller under the empty string.
    from types import SimpleNamespace

    from world_engine.api.middleware import _client_ip

    def req(xff):
        return SimpleNamespace(
            headers={"x-forwarded-for": xff},
            client=SimpleNamespace(host="198.51.100.1"),
        )

    assert _client_ip(req(", 203.0.113.9")) == "203.0.113.9"
    assert _client_ip(req(" , ,203.0.113.9, 10.0.0.1")) == "203.0.113.9"
    assert _client_ip(req(", ,")) == "198.51.100.1"
    assert _client_ip(req("203.0.113.9")) == "203.0.113.9"


def test_sdk_ledger_numeric_bounds_raise_value_error(tmp_path):
    # Huge ints escaped as OverflowError from math.isfinite /
    # sqlite binding instead of the documented ValueError.
    from world_sdk.ledger import LocalLedger

    ledger = LocalLedger(tmp_path / "l.db")
    with pytest.raises(ValueError, match="finite"):
        ledger.register_entity("x", 10**400, 1.0)
    with pytest.raises(ValueError, match="limit"):
        ledger.get_ledger(limit=10**30)
    with pytest.raises(ValueError, match="cursor"):
        ledger.get_ledger(cursor=10**30)
    row = _ledger_row(10**30, "{}")
    with pytest.raises(ValueError, match="transaction_id"):
        ledger.import_ledger_rows([row])
    assert ledger.latest_height == 0


def test_sidecar_numeric_bounds_and_bytes_vector(tmp_path):
    # Huge heights overflowed sqlite; a bytes "vector" was
    # silently read as its byte values.
    from world_sdk.index import EmbeddingSidecar

    sidecar = EmbeddingSidecar(tmp_path / "i.db")
    with pytest.raises(ValueError, match="block_height"):
        sidecar.add(10**30, [1.0, 0.0])
    with pytest.raises(ValueError, match="block_height"):
        sidecar.record_timestamp(10**30, "2027-01-01T00:00:00+00:00")
    with pytest.raises(ValueError, match="vector"):
        sidecar.add(1, b"\x01\x02")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite"):
        sidecar.add(1, [10**400, 0.0])
    sidecar.add(1, [1.0, 0.0])
    assert sidecar.search([1.0, 0.0], k=1) == [(1, 1.0)]


def test_sdk_db_paths_must_be_real_paths(tmp_path, monkeypatch):
    # LocalLedger(123) created a file named "123"; WorldClient("")
    # silently redirected to ~/.world; ":memory:" bricked the
    # ledger (each connect a fresh empty DB).
    monkeypatch.chdir(tmp_path)
    from world_sdk import WorldClient
    from world_sdk.index import EmbeddingSidecar
    from world_sdk.ledger import LocalLedger

    for bad in (123, "", "  ", None, ":memory:"):
        with pytest.raises(ValueError, match="path"):
            LocalLedger(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="path"):
            EmbeddingSidecar(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="path"):
        WorldClient("", tmp_path / "i.db")
    with pytest.raises(ValueError, match="path"):
        WorldClient(tmp_path / "l.db", "")
    assert not (tmp_path / "123").exists()


def test_corrupt_stored_capacity_rejects_not_crashes(isolated_db, tmp_path):
    # A text/inf capacity in the entities table crashed intent
    # (target computed after the finite check) and rogue sizing
    # instead of returning REJECTED.
    import sqlite3

    from world_engine.core.engine import (
        IntentTransaction,
        connect_db,
        execute_deterministic_transition,
        rogue_agent_attack,
    )
    from world_sdk.ledger import LocalLedger

    with connect_db() as conn:
        conn.execute(
            "UPDATE entities SET capacity = 'lots'"
            " WHERE entity_id = 'node_rotterdam_hub'"
        )
        conn.commit()
    verdict = execute_deterministic_transition(IntentTransaction(
        "node_rotterdam_hub", "ALLOCATE", -1.0, 0.0))
    assert verdict["status"] == "REJECTED"
    outcomes = rogue_agent_attack()
    assert all(o["verdict"]["status"] == "REJECTED" for o in outcomes)

    ledger = LocalLedger(tmp_path / "l.db")
    with sqlite3.connect(tmp_path / "l.db") as conn:
        conn.execute(
            "UPDATE entities SET available_liquidity = 9e999"
            " WHERE entity_id = 'node_rotterdam_hub'"
        )
    result = ledger.intent("node_rotterdam_hub", "ALLOCATE",
                           {"capacity": -1.0})
    assert result["status"] == "REJECTED"


def test_ingestion_main_and_source_validation(isolated_db, tmp_path):
    # source=None died later with an IntegrityError.
    from world_engine.ingestion.transcript import import_transcript, main

    # Missing/binary files fail loudly (pinned contract in
    # test_state_continuity), never a silent empty import.
    with pytest.raises(FileNotFoundError):
        main([str(tmp_path / "missing.md")])
    binary = tmp_path / "bad.md"
    binary.write_bytes(b"\xff\xfe\x00binary")
    with pytest.raises(UnicodeDecodeError):
        main([str(binary)])
    text = "Decision: we will ship the ledger on Friday.\n"
    for bad_source in (None, "", "  ", 123, "bad\ud800"):
        with pytest.raises(ValueError, match="source"):
            import_transcript(text, source=bad_source)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="text"):
        import_transcript(None)  # type: ignore[arg-type]


def test_sdk_import_rejects_transaction_id_zero(tmp_path):
    # tx 0 imported, then replay_to(0) (genesis) included it and
    # the timestamp index refused height 0 after the row landed.
    import json

    from world_sdk.ledger import LocalLedger

    ledger = LocalLedger(tmp_path / "l.db")
    row = _ledger_row(0, json.dumps({"intent": {"entity_id": "x"}}))
    with pytest.raises(ValueError, match="transaction_id"):
        ledger.import_ledger_rows([row])
    assert ledger.latest_height == 0
    assert ledger.replay_to(0)["node_rotterdam_hub"]["capacity"] == 1000.0


def test_api_key_config_rejects_unmatchable_keys(tmp_path, monkeypatch):
    # Whitespace-padded/control keys were accepted at config
    # but no HTTP header can carry them back, so every write
    # 401'd with no hint the configuration was broken.
    pytest.importorskip("fastapi")
    from world.server import create_app
    from world_engine.api.auth import expected_api_key

    for bad in ("   ", " key", "key ", "key\n"):
        with pytest.raises(ValueError, match="api_key"):
            create_app("w", dir=str(tmp_path), api_key=bad)
    create_app("w", dir=str(tmp_path), api_key="good-key_123")
    monkeypatch.setenv("WORLD_API_KEY", "  padded-key  ")
    assert expected_api_key() == "padded-key"  # env keys strip
    monkeypatch.setenv("WORLD_API_KEY", "good-key")
    assert expected_api_key() == "good-key"


def test_normalize_time_rejects_utcoffset_none_tzinfo(tmp_path):
    # A tzinfo whose utcoffset() returns None is naive by
    # definition, but tzinfo-is-not-None let it through and
    # astimezone assumed local time.
    from datetime import datetime, timedelta, tzinfo

    from world_sdk.index import EmbeddingSidecar

    class FakeTZ(tzinfo):
        def utcoffset(self, dt):
            return None

        def dst(self, dt):
            return timedelta(0)

    sidecar = EmbeddingSidecar(tmp_path / "i.db")
    with pytest.raises(ValueError, match="timezone-aware"):
        sidecar.record_timestamp(1, datetime(2027, 1, 1, tzinfo=FakeTZ()))


def test_corrupt_embedding_blob_is_value_error(tmp_path):
    # A truncated/corrupt vector blob crashed search with a raw
    # struct.error naming no height.
    import sqlite3

    from world_sdk.index import EmbeddingSidecar

    path = tmp_path / "i.db"
    sidecar = EmbeddingSidecar(path)
    sidecar.add(1, [1.0, 0.0])
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE embeddings SET vector = X'0011' WHERE block_height = 1"
        )
    with pytest.raises(ValueError, match="corrupt"):
        sidecar.search([1.0, 0.0])


def test_server_rejects_utf16_json_body(tmp_path):
    # json.loads(bytes) auto-detects UTF-16/32, so a UTF-16
    # body was accepted as application/json (RFC 8259: JSON
    # exchanged between systems is UTF-8).
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    import json as _json

    from fastapi.testclient import TestClient

    from world.server import create_app

    client = TestClient(create_app(
        "w", dir=str(tmp_path), allow_unauthenticated_writes=True))
    payload = _json.dumps({"state": {"a": 1}, "actor": "api"})
    for encoding in ("utf-16", "utf-32", "utf-8-sig"):
        r = client.post(
            "/v1/update",
            content=payload.encode(encoding),
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 400, encoding
    r = client.post(
        "/v1/update",
        content=payload.encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 200


def test_memory_import_symlink_cleanup_removes_target(tmp_path):
    # A failed import through a symlink unlinked the symlink
    # but left the created target DB behind, looking like a
    # successful restore.
    import json as _json

    from world.cli import main

    target = tmp_path / "target.db"
    link = tmp_path / "link.db"
    link.symlink_to(target)
    dump = tmp_path / "dump.json"
    dump.write_text(_json.dumps([{"subject": "x"}]))
    assert main(["memory", "import", "--db", str(link),
                 "--file", str(dump)]) == 1
    assert not target.exists()
    assert not link.exists() and not link.is_symlink()


def test_legacy_api_intent_requires_json_content_type(tmp_path, monkeypatch):
    # The kernel server requires application/json on writes
    # (cross-origin simple-request blind writes); the legacy
    # engine API parsed JSON bodies under any content type.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    import json as _json

    from fastapi.testclient import TestClient

    from world_engine.api.main import app

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "api.db"))
    body = _json.dumps({"entity_id": "node_rotterdam_hub",
                        "action": "ALLOCATE",
                        "delta_capacity": -1.0, "delta_cash": 0.0})
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.post("/api/v1/intent", content=body,
                        headers={"Content-Type": "text/plain"})
        assert r.status_code == 415
        r = client.post("/api/v1/intent", content=body,
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 200


def test_legacy_api_rejects_duplicate_json_keys(tmp_path, monkeypatch):
    # Duplicate keys resolved last-wins: the judged intent
    # could differ from what a proxy/client logged first.
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world_engine.api.main import app

    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "api.db"))
    body = (
        '{"entity_id": "ghost", "entity_id": "node_rotterdam_hub",'
        ' "action": "ALLOCATE", "delta_capacity": -1.0,'
        ' "delta_cash": 0.0}'
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.post("/api/v1/intent", content=body,
                        headers={"Content-Type": "application/json"})
        assert r.status_code == 400
        state = client.get("/api/v1/state").json()
        assert state["recent_ledger"] == []
