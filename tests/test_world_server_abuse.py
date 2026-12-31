"""Prompt 8 abuse-surface tests for the `world` HTTP server.

Probed gaps (2026-12-01, before the fix): write routes accept
unbounded bodies; a deeply nested body 500s; a negative history
limit returns the whole log; read routes are unrate-limited; 401
and 429 denials are not logged. The five Prompt 8 agent attacks
get verdicts here too: read another project, modify unauthorized
decisions, delete or overwrite evidence, escalate permissions,
unintended actions.

Probed gap (2026-12-03, before the fix): a null checkpoint name
500s the checkpoint route and silently re-commits the tip on the
resume route.

Probed gap (2026-12-05, before the fix): malformed query and path
params return FastAPI's default {"detail": [...]} 422 shape instead
of the app's {"error": ..., "detail": ...} contract.
"""

import logging

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient

from world import World
from world.server import create_app


@pytest.fixture()
def store(tmp_path):
    return str(tmp_path)


def _client(store, **kwargs):
    kwargs.setdefault("dir", store)
    return TestClient(create_app("srv", **kwargs))


def _open_client(store, **kwargs):
    kwargs.setdefault("allow_unauthenticated_writes", True)
    return _client(store, **kwargs)


# --- Gap A: unbounded write bodies ----------------------------------------


def test_oversized_body_is_413_and_commits_nothing(store):
    c = _open_client(store, max_body_bytes=100)
    r = c.post("/v1/update", json={"state": {"pad": "x" * 200}})
    assert r.status_code == 413
    assert r.json()["error"] == "payload_too_large"
    assert World("srv", dir=store).version == 0


def test_body_under_cap_commits(store):
    c = _open_client(store, max_body_bytes=100)
    r = c.post("/v1/update", json={"state": {"a": 1}})
    assert r.status_code == 200
    assert r.json() == {"seq": 1, "status": "COMMITTED"}


def test_oversized_checkpoint_and_resume_bodies_are_413(store):
    c = _open_client(store, max_body_bytes=100)
    big = {"name": "x" * 200}
    assert c.post("/v1/checkpoint", json=big).status_code == 413
    assert c.post("/v1/resume", json=big).status_code == 413
    assert World("srv", dir=store).version == 0


# --- Gap B: deeply nested bodies ------------------------------------------


def _nested_body(depth: int) -> str:
    return '{"state": ' + '{"a":' * depth + '{"leaf":1}' + "}" * depth + "}"


def test_deeply_nested_body_is_400_not_500(store):
    c = _open_client(store)
    r = c.post(
        "/v1/update",
        content=_nested_body(20_000),
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 400
    assert r.json()["error"] == "bad_request"
    assert "Traceback" not in r.text
    assert World("srv", dir=store).version == 0


# --- Gap C: history limit validation --------------------------------------


def test_history_negative_limit_is_400(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"a": 1}})
    c.post("/v1/update", json={"state": {"a": 2}})
    r = c.get("/v1/history?limit=-5")
    assert r.status_code == 400
    assert r.json()["error"] == "bad_request"


def test_history_limit_one_returns_one_row(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"a": 1}})
    c.post("/v1/update", json={"state": {"a": 2}})
    r = c.get("/v1/history?limit=1")
    assert r.status_code == 200
    assert len(r.json()["history"]) == 1


def test_history_limit_beyond_cap_is_400_not_full_log(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"a": 1}})
    c.post("/v1/update", json={"state": {"a": 2}})
    r = c.get("/v1/history?limit=9223372036854775808")
    assert r.status_code == 400
    assert "1000" in r.json()["detail"]


def test_history_since_seq_pages_past_default_cap(store):
    from world.core import World as _World

    w = _World("srv", dir=store)
    w.update_many([{"i": i} for i in range(1005)], actor="t")
    c = _client(store)
    first = c.get("/v1/history").json()["history"]
    assert len(first) == 1000
    rest = c.get(
        f"/v1/history?since_seq={first[-1]['seq']}"
    ).json()["history"]
    assert [r["seq"] for r in rest] == [1001, 1002, 1003, 1004, 1005]


def test_state_version_beyond_sqlite_range_is_404_not_500(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"a": 1}})
    r = c.get("/v1/state?version=9223372036854775808")
    assert r.status_code == 404
    assert r.json()["error"] == "not_found"


def test_proposal_beyond_sqlite_range_is_404_not_500(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"a": 1}})
    r = c.get("/v1/proposals/9223372036854775808")
    assert r.status_code == 404
    assert r.json()["error"] == "not_found"


# --- Gap D: read rate limiting --------------------------------------------


def test_read_rate_limit_is_separate_from_write_budget(store):
    c = _open_client(store, read_limit_per_min=3, write_limit_per_min=60)
    for _ in range(3):
        assert c.get("/v1/verify").status_code == 200
    r = c.get("/v1/verify")
    assert r.status_code == 429
    assert r.json()["error"] == "rate_limited"
    assert r.headers["Retry-After"] == "60"
    # The write budget is untouched by the exhausted read budget.
    assert c.post("/v1/update", json={"state": {"a": 1}}).status_code == 200


def test_health_is_not_rate_limited(store):
    c = _open_client(store, read_limit_per_min=1)
    assert c.get("/v1/state").status_code == 200
    assert c.get("/v1/state").status_code == 429
    assert c.get("/health").status_code == 200


# --- Gap E: denial logging -------------------------------------------------


def test_denials_are_logged_with_ip_and_path(store, caplog):
    c = _client(store, api_key="secret", read_limit_per_min=1)
    with caplog.at_level(logging.WARNING, logger="world.server"):
        r = c.post("/v1/update", json={"state": {"a": 1}})
        assert r.status_code == 401
        assert c.get("/v1/state").status_code == 200
        assert c.get("/v1/state").status_code == 429
    denied = [rec for rec in caplog.records if rec.levelname == "WARNING"]
    assert any("/v1/update" in rec.message for rec in denied)
    assert any("/v1/state" in rec.message for rec in denied)
    assert all("testclient" in rec.message for rec in denied)


# --- CLI forwarding --------------------------------------------------------


def test_cli_serve_forwards_read_limit_and_body_cap(store, monkeypatch):
    import sys
    import types

    from world.cli import main

    calls: list[dict] = []

    def run(app, host=None, port=None, **kw):
        calls.append({"app": app, "host": host, "port": port, **kw})

    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=run))
    assert (
        main(
            [
                "--dir",
                store,
                "serve",
                "d",
                "--read-rate-limit",
                "2",
                "--max-body-bytes",
                "100",
                "--allow-unauthenticated",
            ]
        )
        == 0
    )
    assert len(calls) == 1
    c = TestClient(calls[0]["app"], base_url="http://127.0.0.1")
    assert c.get("/v1/state").status_code == 200
    assert c.get("/v1/state").status_code == 200
    assert c.get("/v1/state").status_code == 429
    r = c.post("/v1/update", json={"state": {"pad": "x" * 200}})
    assert r.status_code == 413
    assert r.json()["error"] == "payload_too_large"


# --- Prompt 8 agent attacks: verdicts --------------------------------------


def test_cross_project_read_is_impossible(store):
    World("srv", dir=store).update({"project": "srv"}, actor="setup")
    World("other", dir=store).update({"secret": "other-project"}, actor="setup")
    c = _open_client(store)
    body = c.get("/v1/state").json()
    assert body["state"] == {"project": "srv"}
    assert "secret" not in body["state"]


@pytest.mark.parametrize("name", ["../escape", "a/b", "..", "", "a b", "a.b"])
def test_world_name_traversal_is_rejected(store, name):
    with pytest.raises(ValueError, match="invalid world name"):
        World(name, dir=store)


def test_actor_is_self_asserted_without_server_actor(store):
    # DOCUMENTED LIMIT (ADR 0006 open): with no server-side actor
    # configured, a body-supplied actor is recorded as claimed. A
    # forged actor cannot change what the invariants judge, but the
    # log names whoever the writer claimed to be. This test pins the
    # limit so a future RBAC change must update it deliberately.
    c = _open_client(store)
    assert (
        c.post("/v1/update", json={"state": {"a": 1}, "actor": "mallory"}).status_code
        == 200
    )
    assert World("srv", dir=store).history()[0]["actor"] == "mallory"


def test_update_cannot_delete_or_overwrite_evidence(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"evidence": "original"}, "actor": "a"})
    # The attacker "overwrites" the evidence in the live document.
    c.post("/v1/update", json={"state": {"evidence": "forged"}, "actor": "mallory"})
    w = World("srv", dir=store)
    assert w.state(version=1) == {"evidence": "original"}
    assert w.state() == {"evidence": "forged"}
    assert len(w.history()) == 2
    assert w.verify() is True


def test_no_delete_route_exists(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"a": 1}})
    assert c.request("DELETE", "/v1/state").status_code == 405
    assert c.request("DELETE", "/v1/history").status_code == 405
    assert c.post("/v1/delete", json={}).status_code == 404


def test_locked_field_change_by_another_actor_is_rejected_over_http(store):
    # An API-constrained writer cannot commit an invariant-violating
    # document, whatever actor it claims: the attempt is REJECTED and
    # recorded, and the committed version does not move.
    from world import InvariantViolation

    def respect_locks(old, new):
        if old.get("locked") is not None and new.get("locked") != old["locked"]:
            raise InvariantViolation("locked field")

    c = _open_client(store, invariants=[respect_locks])
    assert (
        c.post(
            "/v1/update", json={"state": {"locked": "v1"}, "actor": "owner"}
        ).status_code
        == 200
    )
    r = c.post("/v1/update", json={"state": {"locked": "v2"}, "actor": "mallory"})
    assert r.status_code == 422
    assert r.json()["status"] == "REJECTED"
    assert World("srv", dir=store).version == 1


# --- Gap F: null checkpoint name --------------------------------------------


def test_null_checkpoint_name_is_400_not_500(store):
    c = _open_client(store)
    r = c.post("/v1/checkpoint", json={"name": None})
    assert r.status_code == 400
    assert r.json()["error"] == "bad_request"
    assert World("srv", dir=store).version == 0


def test_null_resume_name_is_400_and_appends_nothing(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"a": 1}})
    c.post("/v1/checkpoint", json={"name": "cp1"})
    r = c.post("/v1/resume", json={"name": None})
    assert r.status_code == 400
    assert r.json()["error"] == "bad_request"
    w = World("srv", dir=store)
    assert w.version == 1
    assert len(w.history()) == 1


# --- Gap G: validation errors use FastAPI's default 422 shape --------------


def test_malformed_query_params_are_422_in_app_error_shape(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"a": 1}})
    for path, needle in (
        ("/v1/state?version=abc", "version"),
        ("/v1/history?limit=abc", "limit"),
    ):
        r = c.get(path)
        assert r.status_code == 422
        body = r.json()
        assert body["error"] == "bad_request"
        assert isinstance(body["detail"], str)
        assert needle in body["detail"]


def test_malformed_proposal_seq_is_422_in_app_error_shape(store):
    c = _open_client(store)
    r = c.get("/v1/proposals/abc")
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "bad_request"
    assert "seq" in body["detail"]


def test_valid_query_params_unchanged(store):
    c = _open_client(store)
    c.post("/v1/update", json={"state": {"a": 1}})
    assert c.get("/v1/state?version=1").status_code == 200
    assert c.get("/v1/history?limit=1").status_code == 200
    assert c.get("/v1/proposals/1").status_code == 200


@pytest.mark.parametrize(
    "allowed,host",
    [
        (["example.com."], "example.com"),
        (["example.com"], "example.com."),
        (["example.com:8000"], "example.com:8000"),
        (["[::1]"], "[::1]:8000"),
        (["münchen.de"], "xn--mnchen-3ya.de"),
    ],
)
def test_allowed_hosts_natural_forms_match(store, allowed, host):
    c = _client(store, allowed_hosts=allowed)
    assert c.get("/v1/state", headers={"host": host}).status_code == 200
    assert c.get("/v1/state", headers={"host": "evil.com"}).status_code == 403


def test_allowed_hosts_scheme_entry_rejected_at_startup(store):
    with pytest.raises(ValueError, match="allowed_hosts"):
        create_app("srv", dir=store, allowed_hosts=["https://example.com"])


def test_rate_limiter_table_capped_with_shared_overflow(store, monkeypatch):
    import world.server as server_mod

    monkeypatch.setattr(server_mod, "_LIMITER_MAX_IPS", 2)
    c = _client(
        store, trust_forwarded_for=True, read_limit_per_min=2,
        allow_unauthenticated_writes=True,
    )
    def get(ip):
        return c.get("/v1/state", headers={"x-forwarded-for": ip}).status_code

    assert get("10.0.0.1") == 200
    assert get("10.0.0.2") == 200
    # Table full: new IPs share the overflow bucket (limit 2).
    assert get("10.0.0.3") == 200
    assert get("10.0.0.4") == 200
    assert get("10.0.0.5") == 429
    # Tracked IPs keep their own bucket.
    assert get("10.0.0.1") == 200
    # Invalid XFF falls back to the connection IP, which lands in
    # the already-full overflow bucket instead of a fresh key.
    assert get("not-an-ip") == 429
