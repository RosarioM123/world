"""Interim API-key gate for write endpoints.

Full auth/RBAC is deferred per docs/adr/0006-auth-rbac-shape.md — the
`actor` field is self-asserted and proves nothing today. But a public
demo URL is exactly the ADR's trigger ("a second real party submits
intents"), so this module is the minimal gate: when WORLD_API_KEY is
set, the state-mutating routes (POST /intent, /entities, /rogue-attack)
require it as the X-API-Key header. Reads stay open so the demo remains
viewable.

When the variable is unset (local dev, tests), all routes stay open and
main.lifespan logs a warning. Denied callers get a 401 and no ledger row:
unlike an authenticated actor denied by policy (ADR 0006), an
unauthenticated caller has no identity worth auditing, and writing a row
for them would be the ledger graffiti this gate exists to prevent.
"""

import hmac
import logging
import os

from fastapi import Depends, Header, HTTPException

logger = logging.getLogger(__name__)


def expected_api_key() -> str | None:
    """The configured key, or None when auth is not configured.

    A whitespace-only value is a misconfiguration, not "unset":
    it returns "" so writes fail closed with 401 instead of
    silently opening. An empty/unset variable stays open for
    local dev, as documented.
    """
    raw = os.environ.get("WORLD_API_KEY", "")
    key = raw.strip()
    if raw and not key:
        logger.error(
            "WORLD_API_KEY is whitespace-only; writes will be denied "
            "until a real key is configured"
        )
        return ""
    if key and not key.isascii():
        # Headers arrive ASCII/latin-1-decoded; a non-ASCII env
        # key can never match. Fail closed like whitespace-only.
        logger.error(
            "WORLD_API_KEY is not ASCII; writes will be denied "
            "until a real key is configured"
        )
        return ""
    return key or None


def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """FastAPI dependency: reject unauthenticated writes with a 401.

    Attach via ``dependencies=[Depends(require_api_key)]`` on the route
    decorator. Read at request time (not import time) so tests can
    toggle WORLD_API_KEY with monkeypatch.
    """
    expected = expected_api_key()
    if expected is None:
        return  # auth not configured: local dev / tests stay open
    # Byte comparison: compare_digest on str raises TypeError for
    # non-ASCII headers, turning a bad key into a 500.
    if not x_api_key or not hmac.compare_digest(
        x_api_key.encode("utf-8", "surrogatepass"),
        expected.encode("utf-8", "surrogatepass"),
    ):
        raise HTTPException(
            status_code=401,
            detail={
                "code": "unauthorized",
                "message": "Missing or invalid X-API-Key header",
            },
        )


# Re-export for the common decorator spelling.
api_key_dependency = Depends(require_api_key)
