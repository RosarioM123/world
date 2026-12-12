"""T7 security depth: constant-time API key comparison.

compare_digest on raw bytes leaks the configured key length
through timing (it returns early on length mismatch). Hashing
both sides first makes the compared values fixed-length.
"""

import inspect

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
