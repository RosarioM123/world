"""Jan 1 session 3: probe-driven hardening and capability work."""

from __future__ import annotations

import re
from pathlib import Path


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
