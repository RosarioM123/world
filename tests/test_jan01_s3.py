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
