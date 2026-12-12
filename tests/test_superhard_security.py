"""T7 security depth: constant-time API key comparison.

compare_digest on raw bytes leaks the configured key length
through timing (it returns early on length mismatch). Hashing
both sides first makes the compared values fixed-length.
"""

import inspect

import pytest
from fastapi.testclient import TestClient

from world import server
from world.server import create_app


def test_api_key_comparison_hashes_both_sides(tmp_path):
    source = inspect.getsource(server.create_app)
    assert "sha256" in source
    assert "compare_digest(got_bytes, key_bytes)" not in source


def test_api_key_gate_still_exact(tmp_path):
    app = create_app("secworld", dir=str(tmp_path), api_key="correct-key")
    client = TestClient(app)
    body = {"state": {"a": 1}}
    assert client.post("/v1/update", json=body).status_code == 401
    assert (
        client.post("/v1/update", json=body, headers={"X-API-Key": "wrong"}).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/update", json=body, headers={"X-API-Key": "correct-key-x"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/update", json=body, headers={"X-API-Key": "correct-key"}
        ).status_code
        == 200
    )


def test_fastapi_docs_routes_are_disabled(tmp_path):
    app = create_app("docworld", dir=str(tmp_path), api_key="correct-key")
    client = TestClient(app)
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert client.get(path).status_code == 404, path


def test_viewer_cannot_append_signed_event(tmp_path):
    from world import ed25519
    from world.actors import Actor, ActorRegistry, PermissionDenied, Role, save_registry
    from world.core import World
    from world.signed_events import append_event

    world = World("viewer-world", dir=tmp_path)
    secret = bytes(range(32))
    registry = ActorRegistry()
    registry.register(
        Actor(
            "vera",
            roles={Role.VIEWER},
            public_key_hex=ed25519.publickey(secret).hex(),
        )
    )
    save_registry(world, registry, actor="vera")
    with pytest.raises(PermissionDenied):
        append_event(
            world,
            actor_id="vera",
            secret_key=secret,
            event_type="admin.grant",
            payload={},
            timestamp="2026-12-12T00:00:00Z",
        )
