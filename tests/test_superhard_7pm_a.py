"""Super hard mode 19:00 session, area A probe fixes."""

import pytest

from world.core import InvariantViolation
from world.invariants import monotonic, type_stable


def test_scoped_type_stable_catches_nested_container_kind_change():
    # Pattern-scoped must be at least as strong as unscoped inside
    # the covered subtree: a.b dict -> list was invisible scoped
    # because only leaves (plus the named container) were targets.
    old = {"a": {"b": {"c": 1}}}
    new = {"a": {"b": [1]}}
    with pytest.raises(InvariantViolation, match=r"a\.b"):
        type_stable("a")(old, new)
    with pytest.raises(InvariantViolation):
        type_stable()(old, new)


def test_scoped_monotonic_catches_number_hidden_under_container():
    old = {"a": {"b": 10}}
    for new in ({"a": {"b": {"c": 0}}}, {"a": {"b": [0]}}):
        with pytest.raises(InvariantViolation, match=r"a\.b"):
            monotonic("a")(old, new)


def test_scoped_invariants_still_allow_growth_inside_subtree():
    type_stable("a")({"a": {"b": {}}}, {"a": {"b": {"c": 1}, "d": [1]}})
    monotonic("a")({"a": {"b": 10}}, {"a": {"b": 10, "c": {"d": 0}}})
    # Outside the covered subtree nothing is judged.
    type_stable("a")({"a": 1, "x": {"y": 1}}, {"a": 2, "x": [1]})
    monotonic("a")({"a": 1, "x": 10}, {"a": 2, "x": {"y": 0}})


def _client(tmp_path, **kw):
    from fastapi.testclient import TestClient

    from world.server import create_app

    kw.setdefault("allow_unauthenticated_writes", True)
    return TestClient(
        create_app("srv", dir=str(tmp_path), **kw), raise_server_exceptions=False
    )


def test_write_routes_require_json_content_type(tmp_path):
    # A cross-origin simple request can only send text/plain,
    # form-urlencoded, or multipart without a preflight; requiring
    # application/json stops blind writes to unauthenticated
    # local-dev mode from any web page.
    from world.core import World

    c = _client(tmp_path)
    for route, body in (
        ("/v1/update", b'{"state": {"a": 1}}'),
        ("/v1/checkpoint", b'{"name": "c1"}'),
        ("/v1/resume", b'{"name": "c1"}'),
    ):
        for ctype in ("text/plain", "application/x-www-form-urlencoded",
                      "multipart/form-data; boundary=x"):
            r = c.post(route, content=body, headers={"Content-Type": ctype})
            assert r.status_code == 415, (route, ctype, r.text)
            assert r.json()["error"] == "unsupported_media_type"
    assert World("srv", dir=str(tmp_path)).version == 0
    # JSON with parameters and case variations still works; GETs
    # are unaffected by the write content-type rule.
    r = c.post(
        "/v1/update",
        content=b'{"state": {"a": 1}}',
        headers={"Content-Type": "Application/JSON; charset=utf-8"},
    )
    assert r.status_code == 200
    assert c.get("/v1/state", headers={"Content-Type": "text/plain"}).status_code == 200
    assert c.get("/health").status_code == 200
