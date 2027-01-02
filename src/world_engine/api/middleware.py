"""Request ID, structured access logging, and the JSON error envelope.

Every response carries an X-Request-ID header (echoing the caller's value
when one is supplied). Every failure, including validation errors,
unhandled exceptions, and 404s, returns the same envelope:

    {"error": {"code": "<machine-readable code>",
               "message": "<human-readable text>",
               "request_id": "<id or null>"}}
"""

import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

request_id_ctx: ContextVar[str] = ContextVar("world_request_id", default="")

_STATUS_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    413: "payload_too_large",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
}


def error_envelope(code: str, message: str, status: int) -> JSONResponse:
    """Build the uniform failure payload for any status code."""
    return JSONResponse(
        status_code=status,
        content={
            "error": {
                "code": code,
                "message": message,
                "request_id": request_id_ctx.get() or None,
            }
        },
    )


# ---------------------------------------------------------------------------
# Rate limiting: per-IP sliding-window token bucket on the write routes
# plus the one expensive read (GET /replay).
#
# stdlib-only by design (the project keeps the server stdlib-pure outside
# fastapi/uvicorn). Buckets live in memory, so limits are per-process: fine
# for the single-worker demo service, not for a multi-worker deployment.
# Set WORLD_RATE_LIMIT_ENABLED=0 to disable (e.g. for load tests).
# ---------------------------------------------------------------------------

_RATE_WINDOW_S = 60.0

# Canonical route -> (env var overriding the limit, default reqs per window).
# The deprecated /api/* aliases are normalized to /api/v1/* before lookup,
# so both mounts share one bucket.
# Expensive reads: GET /replay re-verifies and replays the whole
# chain per request, so it gets a budget even though cheap reads
# (/state, /ledger) stay unrated for dashboard polling.
_READ_LIMITS: dict[str, tuple[str, int]] = {
    "/api/v1/replay": ("WORLD_RATE_LIMIT_REPLAY_PER_MIN", 30),
}

_WRITE_LIMITS: dict[str, tuple[str, int]] = {
    "/api/v1/intent": ("WORLD_RATE_LIMIT_INTENT_PER_MIN", 120),
    "/api/v1/entities": ("WORLD_RATE_LIMIT_ENTITY_PER_MIN", 60),
    "/api/v1/entities/lock": ("WORLD_RATE_LIMIT_LOCK_PER_MIN", 60),
    "/api/v1/entities/unlock": ("WORLD_RATE_LIMIT_UNLOCK_PER_MIN", 60),
    "/api/v1/rogue-attack": ("WORLD_RATE_LIMIT_ROGUE_PER_MIN", 5),
}

_rate_buckets: dict[tuple[str, str], deque[float]] = {}
_rate_lock = threading.Lock()
# Hard cap on distinct (ip, route) buckets: X-Forwarded-For is
# trusted here, so rotating it within one window otherwise grew
# the table without bound (expired-bucket cleanup cannot help
# inside the window). Past the cap, new IPs share one overflow
# bucket per route instead of evicting a tracked IP, which would
# let an attacker reset their own bucket. Mirrors server.py.
_RATE_MAX_BUCKETS = 4096
_RATE_OVERFLOW_IP = "\x00overflow"


def reset_rate_limiter() -> None:
    """Clear all rate-limit buckets. Used by tests; not part of the API."""
    with _rate_lock:
        _rate_buckets.clear()


def _canonical_write_route(path: str) -> str | None:
    """Map a request path to its canonical write route, or None if unrated."""
    if path.startswith("/api/") and not path.startswith("/api/v1"):
        path = "/api/v1" + path[len("/api") :]
    if path in _WRITE_LIMITS:
        return path
    # Lock/unlock carry the entity id in the path; they are write
    # routes and were the only POSTs with no rate limit at all.
    parts = path.split("/")
    if (
        len(parts) == 6
        and parts[:4] == ["", "api", "v1", "entities"]
        and parts[4]
        and parts[5] in ("lock", "unlock")
    ):
        return f"/api/v1/entities/{parts[5]}"
    return None


def _client_ip(request: Request) -> str:
    # Behind Render (or any proxy) the real client is in X-Forwarded-For.
    # Trusting it lets a hostile client rotate IPs, but the alternative is
    # rate-limiting the whole proxy as one client; for a demo gate this is
    # the standard tradeoff.
    xff = request.headers.get("x-forwarded-for")
    if xff:
        # First non-empty entry: ", 203.0.113.9" bucketed every
        # such caller under the empty string.
        for entry in xff.split(","):
            entry = entry.strip()
            if entry:
                return entry[:64]
    return request.client.host if request.client else "unknown"


def _rate_limit_enabled() -> bool:
    """Parse WORLD_RATE_LIMIT_ENABLED, failing safe (enabled).

    Only the exact string "1" used to enable limiting, so the
    natural spellings true/yes/on silently disabled it. Known
    falsy spellings disable; anything unrecognized keeps the
    limiter on rather than opening the write routes.
    """
    raw = os.environ.get("WORLD_RATE_LIMIT_ENABLED", "1")
    value = raw.strip().lower()
    if value in ("0", "false", "no", "off"):
        return False
    if value not in ("1", "true", "yes", "on"):
        logger.warning(
            "unrecognized WORLD_RATE_LIMIT_ENABLED=%r; limiting stays on",
            raw,
        )
    return True


def _check_rate_limit(request: Request) -> JSONResponse | None:
    """Return a 429 envelope when the caller is over budget, else None."""
    if not _rate_limit_enabled():
        return None
    if request.method == "POST":
        route = _canonical_write_route(request.url.path)
        limits = _WRITE_LIMITS
    elif request.method == "GET":
        path = request.url.path
        if path.startswith("/api/") and not path.startswith("/api/v1"):
            path = "/api/v1" + path[len("/api") :]
        route = path if path in _READ_LIMITS else None
        limits = _READ_LIMITS
    else:
        return None
    if route is None:
        return None
    env_var, default = limits[route]
    try:
        limit = int(os.environ.get(env_var, str(default)))
    except ValueError:
        limit = default
    if limit <= 0:
        return None

    key = (_client_ip(request), route)
    now = time.monotonic()
    with _rate_lock:
        if key not in _rate_buckets and len(_rate_buckets) >= _RATE_MAX_BUCKETS:
            key = (_RATE_OVERFLOW_IP, route)
        bucket = _rate_buckets.setdefault(key, deque())
        cutoff = now - _RATE_WINDOW_S
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(bucket[0] + _RATE_WINDOW_S - now) + 1)
            response = error_envelope(
                "rate_limited",
                "Rate limit exceeded for this endpoint; try again later.",
                429,
            )
            response.headers["Retry-After"] = str(retry_after)
            return response
        bucket.append(now)
        # Opportunistic memory bound: drop fully-expired buckets when the
        # table grows past a few thousand distinct (ip, route) pairs.
        if len(_rate_buckets) > _RATE_MAX_BUCKETS:
            expired = [k for k, b in _rate_buckets.items() if not b or b[-1] <= cutoff]
            for k in expired:
                del _rate_buckets[k]
    return None


# Query params each canonical route accepts. Unknown or
# duplicated params are 400, like the kernel server: a typo'd
# ?limt=1 or ?limit=1&limit=500 otherwise silently drops or
# overrides the guard the client thought it had set.
_ALLOWED_QUERY: dict[str, frozenset[str]] = {
    "/api/v1/state": frozenset({"limit"}),
    "/api/v1/intent": frozenset(),
    "/api/v1/rogue-attack": frozenset({"entity_id"}),
    "/api/v1/entities": frozenset(),
    "/api/v1/ledger": frozenset({"entity_id", "limit", "cursor"}),
    "/api/v1/replay": frozenset(),
}


def _bad_query(request: Request) -> JSONResponse | None:
    path = request.url.path
    if path.startswith("/api/") and not path.startswith("/api/v1"):
        path = "/api/v1" + path[len("/api") :]
    allowed = _ALLOWED_QUERY.get(path)
    if allowed is None:
        parts = path.split("/")
        if (
            len(parts) == 6
            and parts[:4] == ["", "api", "v1", "entities"]
            and parts[4]
            and parts[5] in ("lock", "unlock")
        ):
            allowed = frozenset()
        else:
            return None  # unknown route: let it 404 normally
    seen: set[str] = set()
    for key, _value in request.query_params.multi_items():
        if key in seen:
            return error_envelope(
                "bad_request", f"duplicate query parameter {key!r}", 400
            )
        seen.add(key)
        if key not in allowed:
            return error_envelope(
                "bad_request", f"unknown query parameter {key!r}", 400
            )
    return None


def install(app: FastAPI) -> None:
    """Attach middleware and exception handlers to the application."""

    @app.middleware("http")
    async def json_content_type(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        bad_query = _bad_query(request)
        if bad_query is not None:
            return bad_query
        # Bodyless write routes must not silently ignore a body:
        # POST /rogue-attack {"entity_id": "huge"} returned 200
        # and attacked the seed node, because entity_id is
        # query-only. Reject instead of guessing.
        if request.method == "POST" and _canonical_write_route(
            request.url.path
        ) in (
            "/api/v1/rogue-attack",
            "/api/v1/entities/lock",
            "/api/v1/entities/unlock",
        ):
            declared = request.headers.get("content-length")
            try:
                declared_len = int(declared) if declared is not None else 0
            except ValueError:
                declared_len = 0
            # Chunked encoding carries no Content-Length, so the
            # header check alone let a body through. Inspect the
            # stream itself: any non-empty chunk is a body.
            has_body = declared_len > 0
            if not has_body:
                async for chunk in request.stream():
                    if chunk:
                        has_body = True
                        break
            if has_body:
                return error_envelope(
                    "bad_request",
                    "this route takes no request body; "
                    "pass parameters as query string",
                    400,
                )
        # JSON-body write routes require application/json, like
        # the kernel server: a cross-origin simple request can
        # only send text/plain/form/multipart without preflight,
        # and FastAPI's bare 422 for those hid the reason.
        if request.method == "POST" and _canonical_write_route(
            request.url.path
        ) in ("/api/v1/intent", "/api/v1/entities"):
            media_type = (
                request.headers.get("content-type", "")
                .split(";")[0]
                .strip()
                .lower()
            )
            if media_type != "application/json":
                return error_envelope(
                    "unsupported_media_type",
                    "write routes require Content-Type application/json",
                    415,
                )
            # Body cap, like the kernel server's 1 MiB: without it
            # an unbounded body was fully buffered (and parsed
            # below) before pydantic could reject it. Declared
            # length is refused up front; the streaming read aborts
            # as soon as the cap is crossed.
            try:
                max_body = int(os.environ.get("WORLD_MAX_BODY_BYTES", ""))
            except ValueError:
                max_body = 1_048_576
            if max_body <= 0:
                max_body = 1_048_576
            declared = request.headers.get("content-length")
            try:
                declared_len = int(declared) if declared is not None else -1
            except ValueError:
                declared_len = -1
            if declared_len > max_body:
                return error_envelope(
                    "payload_too_large",
                    f"body is {declared_len} bytes, limit is {max_body}",
                    413,
                )
            chunks: list[bytes] = []
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > max_body:
                    return error_envelope(
                        "payload_too_large",
                        f"body exceeds {max_body} bytes",
                        413,
                    )
                chunks.append(chunk)
            raw = b"".join(chunks)
            # Duplicate keys resolved last-wins in pydantic: the
            # judged intent could differ from what a client or
            # proxy logging the first value believed was sent.

            def reject_duplicates(pairs):
                out = {}
                for key, item in pairs:
                    if key in out:
                        raise ValueError(f"duplicate key {key!r}")
                    out[key] = item
                return out

            try:
                json.loads(
                    raw.decode("utf-8"),
                    object_pairs_hook=reject_duplicates,
                )
            except ValueError as exc:
                if "duplicate key" in str(exc):
                    return error_envelope(
                        "bad_request",
                        "body must be valid JSON without duplicate keys",
                        400,
                    )
                # Other malformed JSON keeps FastAPI's 422 below.
            except UnicodeDecodeError:
                pass

            async def receive():
                return {
                    "type": "http.request",
                    "body": raw,
                    "more_body": False,
                }

            request._receive = receive
            # BaseHTTPMiddleware replays the cached body downstream;
            # stream() does not populate it the way body() did.
            request._body = raw
        return await call_next(request)

    # Registered first so it runs *inside* request_context below: the
    # 429 envelope then carries the request ID like every other failure.
    @app.middleware("http")
    async def rate_limit(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        return await call_next(request)

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        request_id_ctx.set(rid)
        path = request.url.path
        if path.startswith("/api/") and not path.startswith("/api/v1"):
            logger.warning(
                json.dumps(
                    {
                        "event": "deprecated_route",
                        "request_id": rid,
                        "method": request.method,
                        "path": path,
                        "hint": "use /api/v1/* instead",
                    }
                )
            )
        start = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        response.headers["X-Request-ID"] = rid
        logger.info(
            json.dumps(
                {
                    "event": "request",
                    "request_id": rid,
                    "method": request.method,
                    "path": path,
                    "status": response.status_code,
                    "duration_ms": duration_ms,
                }
            )
        )
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        # Handlers may pass {"code": ..., "message": ...} as the detail to
        # get a semantic error code; otherwise derive one from the status.
        detail = exc.detail
        if isinstance(detail, dict):
            code = str(detail.get("code", "http_error"))
            message = str(detail.get("message", ""))
        else:
            code = _STATUS_CODES.get(exc.status_code, "http_error")
            message = str(detail)
        return error_envelope(code, message, exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return error_envelope("validation_error", "Request body failed validation", 422)

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception(
            json.dumps(
                {
                    "event": "unhandled_exception",
                    "request_id": request_id_ctx.get() or None,
                    "path": request.url.path,
                }
            )
        )
        return error_envelope("internal_error", "Internal server error", 500)
