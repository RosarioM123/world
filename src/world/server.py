"""HTTP server for the WORLD primitive.

Wraps a :class:`~world.core.World` with an API-key gate and per-IP rate
limiting on writes. Invariants are declared once here so every remote writer
is judged by the same rules; the server is the uniform-enforcement point
that in-process callables alone cannot provide.

Authentication fails closed: when no API key is configured, write
routes return 401 unless unauthenticated writes were explicitly
allowed (``allow_unauthenticated_writes=True``, or ``world serve
--allow-unauthenticated`` for local development). A missing key must
never silently disable authentication. Read routes stay open either
way.

Abuse surface (Prompt 8): write bodies are capped at
``max_body_bytes`` (default 1 MiB, 413 over it) and a body nested
too deeply for the JSON parser or the canonicalizer is a 400, not
a 500; read routes have their own per-IP rate budget
(``read_limit_per_min``, default 300; ``/health`` is exempt as a
liveness probe); a negative history ``limit`` is a 400; a null
checkpoint ``name`` is a 400, not a 500 on checkpoint or a silent
re-commit of the tip on resume; malformed query and path params
are 422s in the app's ``{"error": ..., "detail": ...}`` shape, not
FastAPI's default detail list; and every
401 and 429 is logged with the client IP and route path, because
the verdict log records proposals only and denials would otherwise
leave no trace.

Actor attribution: the ``actor`` field of a write body is
self-asserted. Nothing authenticates that the named actor made the
write, and the verdict log records the claim, not an identity. The
one exception is a server configured with ``actor=...`` (Prompt 3
F4): that server-side label overrides any body-supplied actor on
writes, so at least a dedicated single-purpose server's log cannot
be made to name someone else. It is still one shared label, not
per-user identity or authorization (ADR 0006 remains open).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
import sqlite3
import time
from collections import deque
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .core import ConflictError, Invariant, InvariantViolation, World

log = logging.getLogger("world.server")

#: Largest request body a write route accepts (1 MiB by default).
#: States larger than this are outside every shipped example and demo;
#: a deployment that needs larger states raises the cap explicitly
#: (``create_app(max_body_bytes=...)`` or ``world serve
#: --max-body-bytes``) instead of accepting unbounded bodies.
_DEFAULT_MAX_BODY_BYTES = 1_048_576

#: Hard cap on tracked IPs per rate limiter. Past it, new IPs share
#: one overflow bucket instead of growing the table 1:1 with
#: distinct IPs inside a window (IPv6 rotation, botnets, spoofed
#: X-Forwarded-For behind a trusting proxy).
_LIMITER_MAX_IPS = 10_000
_LIMITER_OVERFLOW = "\x00overflow"


def _log_safe(value: object) -> str:
    """One-line form for log interpolation.

    Rejection reasons, client IPs (X-Forwarded-For), and request
    paths are attacker-controlled; a newline in any of them
    forged extra server log lines.
    """
    return "".join(
        ch if ch == " " or ch.isprintable() else f"\\x{ord(ch):02x}"
        for ch in str(value)
    )


def _bad_request(detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=400, content={"error": "bad_request", "detail": detail}
    )


async def _read_body(
    request: Request, *, max_body_bytes: int
) -> dict[str, Any] | JSONResponse:
    """Parse a POST body as a JSON object, or return the 400/413 to send.

    Unvalidated bodies used to reach the core and fail there with 500s
    (malformed JSON, a JSON array body, a non-string ``note``); a
    mistyped ``expected_version`` surfaced as a misleading 409.
    Bodies over ``max_body_bytes`` are refused with 413 before parsing,
    and a body nested too deeply for the JSON parser is a 400, not a
    500 (Prompt 8: an unbounded body and a 120 KB 20,000-level body
    both faulted the server before this guard).

    The Content-Type must be application/json (415 otherwise). A
    cross-origin "simple request" needs no CORS preflight only for
    text/plain, form-urlencoded, and multipart bodies, so without
    this check any web page could blind-write to an unauthenticated
    local-dev server; requiring JSON forces a preflight the server
    never approves. Read routes are unaffected.
    """
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != "application/json":
        return JSONResponse(
            status_code=415,
            content={
                "error": "unsupported_media_type",
                "detail": "write routes require Content-Type application/json",
            },
        )
    # Reject on the declared length before reading any body bytes, so
    # an oversized upload is refused up front; the streaming cap below
    # covers chunked or lying clients, aborting as soon as the cap is
    # crossed instead of buffering the whole body first.
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_len = int(declared)
        except ValueError:
            declared_len = -1
        if declared_len > max_body_bytes:
            return JSONResponse(
                status_code=413,
                content={
                    "error": "payload_too_large",
                    "detail": (
                        f"body is {declared_len} bytes, limit is {max_body_bytes}"
                    ),
                },
            )
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_body_bytes:
            return JSONResponse(
                status_code=413,
                content={
                    "error": "payload_too_large",
                    "detail": f"body is over {max_body_bytes} bytes",
                },
            )
        chunks.append(chunk)
    raw = b"".join(chunks)

    def reject_duplicates(pairs):
        out = {}
        for key, item in pairs:
            if key in out:
                raise ValueError(f"duplicate key {key!r}")
            out[key] = item
        return out

    def reject_constant(name: str):
        raise ValueError(f"non-JSON constant {name}")

    try:
        # Duplicate keys used to resolve last-wins silently, so the
        # judged state could differ from what a client (or a proxy
        # logging the first value) believed was sent.
        # Decode UTF-8 explicitly: json.loads(bytes) auto-detects
        # UTF-16/32 (and a BOM), accepting bodies no JSON client
        # should send and proxies may log differently.
        body = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=reject_duplicates,
            parse_constant=reject_constant,
        )
    except (ValueError, UnicodeDecodeError):
        return _bad_request("body must be valid JSON without duplicate keys")
    except RecursionError:
        return _bad_request("body is nested too deeply")
    if not isinstance(body, dict):
        return _bad_request("body must be a JSON object")
    return body


_STRICT_INT_RE = re.compile(r"-?(0|[1-9][0-9]*)")


def _strict_int_param(value: str | None, name: str) -> int | None | JSONResponse:
    """Parse an integer query/path param strictly, or a 422 response.

    FastAPI/pydantic int parsing accepts "1_0", "1.0" spellings and
    surrounding whitespace, so a malformed version silently read a
    different row than the client named. Only canonical decimal
    (optional minus, no leading zeros except zero itself) passes.
    """
    if value is None:
        return None
    if _STRICT_INT_RE.fullmatch(value) is None:
        return JSONResponse(
            status_code=422,
            content={
                "error": "bad_request",
                "detail": f"query.{name}: input should be a valid integer",
            },
        )
    digits = value.lstrip("-")
    if len(digits) > 19:
        # Beyond SQLite range either way; avoid int conversion
        # limits on absurd digit counts.
        return -(10**19) if value.startswith("-") else 10**19
    return int(value)


def _unknown_query(request: Request, allowed: set[str]) -> JSONResponse | None:
    """400 for unknown or duplicated query params.

    A typo like ?versoin=1 used to be ignored and return the latest
    state, dropping the guard the client thought it had set.
    """
    seen: set[str] = set()
    # multi_items, not iteration over query_params: the mapping
    # view yields each key once, so ?version=1&version=2 was
    # never seen as a duplicate and the first value silently won.
    for key, _value in request.query_params.multi_items():
        if key in seen:
            return _bad_request(f"duplicate query parameter {key!r}")
        seen.add(key)
        if key not in allowed:
            return _bad_request(f"unknown query parameter {key!r}")
    return None


def _unknown_body(body: dict[str, Any], allowed: set[str]) -> JSONResponse | None:
    """400 for unknown body keys, same typo-guard reasoning as query."""
    unknown = sorted(set(body) - allowed)
    if unknown:
        return _bad_request(f"unknown body field {unknown[0]!r}")
    return None


def _is_str_or_null(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _is_int_or_null(value: Any) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


def _normalize_host(raw: str) -> str:
    """Canonical host for allowlist comparison, or "" if malformed.

    One normalizer for config and request: entries were only
    strip/lowered while the request side stripped brackets/port,
    so natural forms (example.com., example.com:8000, [::1],
    münchen.de) silently never matched and locked everyone out.
    """
    host = raw.strip().lower()
    if not host or any(c in host for c in " /@*\\"):
        return ""
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return ""
        rest = host[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return ""
        host = host[1:end]
    elif host.count(":") == 1:
        name, _, port = host.partition(":")
        if not port.isdigit():
            return ""
        host = name
    # Bare IPv6 (multiple colons) stays whole; DNS names lose the
    # trailing root dot and IDNA-encode unicode labels.
    if ":" not in host:
        host = host.rstrip(".")
        if not host:
            return ""
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return ""
    return host


def create_app(
    name: str,
    *,
    dir: str | None = None,
    invariants: list[Invariant] | tuple[Invariant, ...] = (),
    api_key: str | None = None,
    write_limit_per_min: int = 60,
    read_limit_per_min: int = 300,
    max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES,
    trust_forwarded_for: bool = False,
    allow_unauthenticated_writes: bool = False,
    actor: str | None = None,
    allowed_hosts: list[str] | tuple[str, ...] | None = None,
) -> FastAPI:
    # Fail fast on configuration that would otherwise surface as a
    # per-request 500 (a string rate limit crashes the limiter's
    # comparison) or as a server that can never serve (a body cap
    # below 1 rejects every request).
    for param, value in (
        ("write_limit_per_min", write_limit_per_min),
        ("read_limit_per_min", read_limit_per_min),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{param} must be an int, got {type(value).__name__}")
        if value < 0:
            raise ValueError(f"{param} must be >= 0, got {value}")
    if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int):
        raise TypeError(
            f"max_body_bytes must be an int, got {type(max_body_bytes).__name__}"
        )
    if max_body_bytes < 1:
        raise ValueError(f"max_body_bytes must be >= 1, got {max_body_bytes}")
    if api_key is not None and not isinstance(api_key, str):
        raise TypeError(
            f"api_key must be a string or None, got {type(api_key).__name__}"
        )
    if api_key == "":
        # An empty key would match a missing header and silently
        # disable authentication; fail closed at configuration time.
        raise ValueError(
            "api_key must not be empty: an empty key disables "
            "authentication; pass None for no key"
        )
    if api_key is not None:
        api_key = str.__str__(api_key)
        try:
            str.encode(api_key, "utf-8")
        except UnicodeEncodeError:
            # No HTTP header can carry a lone surrogate, so this
            # key could never match and every write would 401
            # with no hint the configuration itself is broken.
            raise ValueError("api_key must not contain lone surrogates") from None
        if api_key != api_key.strip() or any(
            ord(c) < 0x20 or ord(c) == 0x7F for c in api_key
        ):
            # Header values are whitespace-trimmed on the wire
            # and cannot carry control chars: a padded/control
            # key can never match, so name it at configuration
            # time instead of 401ing every write forever.
            # (Non-ASCII keys stay allowed: latin-1 transported
            # UTF-8 bytes can match, pinned by existing tests.)
            raise ValueError(
                "api_key must not have leading/trailing whitespace "
                "or control characters"
            )
    for param, flag in (
        ("trust_forwarded_for", trust_forwarded_for),
        ("allow_unauthenticated_writes", allow_unauthenticated_writes),
    ):
        if not isinstance(flag, bool):
            # A string "false" is truthy: it used to enable
            # unauthenticated writes and X-Forwarded-For trust.
            raise TypeError(f"{param} must be a bool, got {type(flag).__name__}")
    if actor is not None and not isinstance(actor, str):
        raise TypeError(f"actor must be a string or None, got {type(actor).__name__}")
    if actor is not None:
        actor = str.__str__(actor)
        if not actor:
            raise ValueError("actor must not be empty")
        if len(actor) > 200:
            # Core caps actors at 200; without this the server
            # starts healthy and rejects 100% of writes.
            raise ValueError("actor is too long (max 200)")
        try:
            str.encode(actor, "utf-8")
        except UnicodeEncodeError:
            # A surrogate actor fails every write at the core
            # metadata check; name it at configuration time.
            raise ValueError("actor must not contain lone surrogates") from None
    host_allowlist: frozenset[str] | None = None
    if allowed_hosts is not None:
        # DNS rebinding: a site resolving to 127.0.0.1 reaches a
        # loopback server same-origin, reading state (reads are
        # unauthenticated) and writing in unauthenticated mode.
        # The Host header still names the attacker's domain, so
        # an allowlist closes it. None keeps the old behavior
        # for embedders behind their own proxy checks.
        if isinstance(allowed_hosts, (str, bytes)) or not isinstance(
            allowed_hosts, (list, tuple)
        ):
            raise TypeError("allowed_hosts must be a list or tuple of hostnames")
        if not allowed_hosts:
            raise ValueError("allowed_hosts must not be empty; pass None to disable")
        cleaned = []
        for host in allowed_hosts:
            if not isinstance(host, str) or not str.__str__(host).strip():
                raise ValueError("allowed_hosts entries must be nonempty strings")
            normalized = _normalize_host(str.__str__(host))
            if not normalized:
                raise ValueError(
                    f"allowed_hosts entry {host!r} is not a hostname "
                    "(no scheme, path, port-only, or wildcard)"
                )
            cleaned.append(normalized)
        host_allowlist = frozenset(cleaned)
    work = World(name, dir=dir, invariants=invariants)
    # No docs/openapi routes: they were unauthenticated and
    # un-rate-limited surface area describing the API to anyone.
    app = FastAPI(
        title="world",
        version="0.2.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # No trailing-slash redirect: the 307 Location is built
        # from the Host header and sends write clients (with
        # their API key and body) to a second request.
        redirect_slashes=False,
    )

    def _request_host(request: Request) -> str:
        return _normalize_host(request.headers.get("host", ""))

    if host_allowlist is not None:

        @app.middleware("http")
        async def _host_guard(request: Request, call_next):
            if request.url.path == "/health":
                return await call_next(request)
            raw = request.headers.get("host", "")
            host = _request_host(request)
            if host not in host_allowlist:
                log.warning("rejected request with Host %r", _log_safe(raw))
                return JSONResponse(
                    status_code=403,
                    content={
                        "error": "forbidden_host",
                        "detail": "Host header is not in the allowlist",
                    },
                )
            return await call_next(request)

    @app.exception_handler(sqlite3.Error)
    async def _storage_error_handler(
        request: Request, exc: sqlite3.Error
    ) -> JSONResponse:
        # A storage failure mid-flight (directory removed, disk full)
        # is a server fault, not a client error: answer 500 in the
        # app error shape instead of FastAPI's bare plain-text 500,
        # and log it in the app log so an operator can see it
        # (Prompt 8). The detail is sqlite's own message; no state
        # content is ever included.
        log.error(
            "storage error on %s: %s", _log_safe(request.url.path), _log_safe(exc)
        )
        return JSONResponse(
            status_code=500,
            content={"error": "storage_error", "detail": str(exc)},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        # Unknown routes and wrong methods used FastAPI's default
        # {"detail": ...} shape, unlike every other error this
        # API returns; unify them, keeping the Allow header.
        error = {
            404: "not_found",
            405: "method_not_allowed",
        }.get(exc.status_code, "http_error")
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": error, "detail": str(exc.detail)},
            headers=getattr(exc, "headers", None) or {},
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # FastAPI's default 422 body is {"detail": [...]}; the rest of
        # this API answers {"error": ..., "detail": ...}, so malformed
        # query and path params use the same shape (Prompt 8). The
        # status stays 422; only the body unifies. Invariant
        # rejections are explicit JSONResponse returns, not raised
        # validation errors, so their {"status": "REJECTED"} shape is
        # unaffected.
        detail = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
            for err in exc.errors()
        )
        return JSONResponse(
            status_code=422,
            content={"error": "bad_request", "detail": detail},
        )

    if api_key:
        log.info("API-key gate enabled for world %r", name)
    elif allow_unauthenticated_writes:
        log.warning(
            "no API key and allow_unauthenticated_writes set: "
            "write endpoints are unauthenticated"
        )
    else:
        log.warning(
            "no API key configured: write endpoints fail closed (401); "
            "pass allow_unauthenticated_writes=True to open them"
        )

    def _client_ip(request: Request) -> str:
        # X-Forwarded-For is client-controlled: honor it only behind a
        # trusted reverse proxy that sets it. Otherwise any client can
        # spoof a fresh IP per request and walk past the rate limit.
        if trust_forwarded_for:
            fwd = request.headers.get("x-forwarded-for")
            if fwd:
                first = fwd.split(",")[0].strip()
                if first:
                    try:
                        # Normalize (and bound) the key: an arbitrary
                        # unvalidated string was stored per client.
                        return str(ipaddress.ip_address(first))
                    except ValueError:
                        pass  # fall through to the connection IP
                # An empty first entry (", 1.2.3.4") used to bucket
                # every such client under the shared key "", so
                # unrelated clients rate-limited each other while
                # the real client IP went uncounted. Fall through
                # to the connection IP.
        return request.client.host if request.client else "unknown"

    def _make_limiter(limit_per_min: int):
        """Per-IP sliding-window limiter with its own bounded hit table.

        A limit of 0 or less disables the limiter. The table is bounded
        by periodic eviction of stale entries, so the limiter itself
        cannot grow without bound under a many-IP flood.
        """
        hits: dict[str, deque[float]] = {}
        last_sweep = 0.0

        def limited(ip: str) -> bool:
            nonlocal last_sweep
            if limit_per_min <= 0:
                return False
            now = time.monotonic()
            if now - last_sweep >= 60:
                last_sweep = now
                stale = [k for k, dq in hits.items() if not dq or dq[-1] <= now - 60]
                for k in stale:
                    del hits[k]
            if ip not in hits and len(hits) >= _LIMITER_MAX_IPS:
                # Shared overflow, not eviction: evicting a tracked
                # IP would let an attacker reset their own bucket.
                ip = _LIMITER_OVERFLOW
            dq = hits.setdefault(ip, deque())
            while dq and dq[0] <= now - 60:
                dq.popleft()
            if len(dq) >= limit_per_min:
                return True
            dq.append(now)
            return False

        return limited

    _write_limited = _make_limiter(write_limit_per_min)
    # Reads are unauthenticated and some (verify, history) cost O(chain
    # length), so they get their own, larger budget instead of sharing
    # the write budget or running unlimited (Prompt 8). /health stays
    # unlimited: it is a liveness probe and costs nothing.
    _read_limited = _make_limiter(read_limit_per_min)

    def _deny(ip: str, path: str, status: int, hint: str) -> JSONResponse:
        # Denials are logged: the verdict log records proposals only,
        # and 401s short-circuit before it, so without this an abuse
        # attempt leaves no trace in server logs (Prompt 8). The
        # response shape is unchanged: 401 keeps the "unauthorized"
        # error with a hint, 429 keeps "rate_limited" with Retry-After.
        log.warning(
            "denied %s from %s: %s (%s)",
            status,
            _log_safe(ip),
            _log_safe(path),
            _log_safe(hint),
        )
        if status == 429:
            return JSONResponse(
                status_code=429,
                content={"error": "rate_limited", "retry_after": 60},
                headers={"Retry-After": "60"},
            )
        return JSONResponse(
            status_code=status, content={"error": "unauthorized", "hint": hint}
        )

    async def _guard(request: Request) -> JSONResponse | None:
        """Auth + rate limit for write routes. Returns a response to short-circuit."""
        ip = _client_ip(request)
        path = request.url.path
        # Rate limit first so failed-auth attempts count toward the
        # write budget; otherwise key guessing is unlimited.
        if _write_limited(ip):
            return _deny(ip, path, 429, "rate_limited")
        if api_key is not None:
            got = request.headers.get("x-api-key", "")
            # Compare encoded bytes: compare_digest on str raises
            # TypeError for non-ASCII input, turning a wrong key into
            # a 500. Header bytes arrive latin-1 decoded; encoding
            # both sides the same way keeps the comparison exact for
            # the bytes the client actually sent when the configured
            # key is ASCII, and never crashes for non-ASCII keys.
            got_bytes = got.encode("utf-8", "surrogatepass")
            key_bytes = api_key.encode("utf-8", "surrogatepass")
            # Hash both sides first: compare_digest on the raw
            # bytes returns early on a length mismatch, leaking
            # the configured key length through timing. Digests
            # are fixed-length, so the comparison is not.
            if not hmac.compare_digest(
                hashlib.sha256(got_bytes).digest(),
                hashlib.sha256(key_bytes).digest(),
            ):
                return _deny(ip, path, 401, "provide X-API-Key")
        elif not allow_unauthenticated_writes:
            # Fail closed: no key configured and unauthenticated writes
            # were not explicitly allowed. Missing configuration must
            # not silently grant write access.
            return _deny(
                ip,
                path,
                401,
                "server has no API key configured and "
                "unauthenticated writes are not allowed",
            )
        return None

    def _read_guard(request: Request) -> JSONResponse | None:
        """Rate limit for read routes. Returns a response to short-circuit."""
        ip = _client_ip(request)
        if _read_limited(ip):
            return _deny(ip, request.url.path, 429, "rate_limited")
        return None

    @app.get("/health")
    def health(request: Request) -> Any:
        unknown = _unknown_query(request, set())
        if unknown is not None:
            return unknown
        if (
            host_allowlist is not None
            and _request_host(request) not in host_allowlist
        ):
            # Liveness only for non-allowlisted Hosts: the exempt
            # path must not leak the world name/version or touch
            # the DB for a DNS-rebinding probe.
            return {"ok": True}
        try:
            version = work.version
        except ValueError as e:
            return _bad_request(str(e))
        return {"ok": True, "world": work.name, "version": version}

    @app.get("/v1/state")
    def get_state(
        request: Request, version: str | None = None, checkpoint: str | None = None
    ) -> JSONResponse:
        denied = _read_guard(request)
        if denied is not None:
            return denied
        unknown = _unknown_query(request, {"version", "checkpoint"})
        if unknown is not None:
            return unknown
        parsed_version = _strict_int_param(version, "version")
        if isinstance(parsed_version, JSONResponse):
            return parsed_version
        version_int = parsed_version
        if version_int is not None and checkpoint is not None:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "bad_request",
                    "detail": "version or checkpoint, not both",
                },
            )
        if checkpoint is not None:
            # Route through state(checkpoint=...) so the F3a pin check
            # runs: resolving the checkpoint to a seq here and reading
            # by version would serve a repointed checkpoint silently.
            try:
                # One read for state and seq: resolving the seq
                # separately could label this state with a
                # repointed checkpoint's seq.
                state, seq = work._checkpoint_state(checkpoint)
            except KeyError as e:
                return JSONResponse(
                    status_code=404,
                    content={"error": "not_found", "detail": str(e)},
                )
            except ValueError as e:
                # A stored state too deep for this interpreter is a
                # clean client error, not a 500 (Day 27 19:00).
                return _bad_request(str(e))
            except InvariantViolation as e:
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": "checkpoint_pin_mismatch",
                        "detail": str(e),
                    },
                )
            return JSONResponse(
                status_code=200, content={"version": seq, "state": state}
            )
        try:
            current_version = work.version
        except ValueError as e:
            # Schema tampering must be the same clean 400 every
            # other route returns, not a bare 500 here.
            return _bad_request(str(e))
        if version_int is None and current_version == 0:
            # An empty world has no committed row; state() with no
            # version returns {} in core, so mirror that over HTTP
            # instead of 404ing on version 0.
            return JSONResponse(status_code=200, content={"version": 0, "state": {}})
        seq = current_version if version_int is None else version_int
        try:
            state = work.state(version=seq)
        except KeyError as e:
            return JSONResponse(
                status_code=404, content={"error": "not_found", "detail": str(e)}
            )
        except ValueError as e:
            # Same too-deep stored state as the checkpoint branch.
            return _bad_request(str(e))
        return JSONResponse(status_code=200, content={"version": seq, "state": state})

    @app.post("/v1/update")
    async def post_update(request: Request) -> JSONResponse:
        denied = await _guard(request)
        if denied is not None:
            return denied
        unknown = _unknown_query(request, set())
        if unknown is not None:
            return unknown
        body = await _read_body(request, max_body_bytes=max_body_bytes)
        if isinstance(body, JSONResponse):
            return body
        unknown = _unknown_body(
            body, {"state", "actor", "note", "expected_version", "idempotency_key"}
        )
        if unknown is not None:
            return unknown
        if not isinstance(body.get("state"), dict):
            return _bad_request("state must be an object")
        if not _is_str_or_null(body.get("actor")):
            return _bad_request("actor must be a string")
        if not isinstance(body.get("note", ""), str):
            # note:null is not "no note" on update (resume keeps its
            # null-means-default contract); it used to reach the core
            # as None and 500 on the type check there.
            return _bad_request("note must be a string")
        if not _is_int_or_null(body.get("expected_version")):
            return _bad_request("expected_version must be an integer")
        if not _is_str_or_null(body.get("idempotency_key")):
            return _bad_request("idempotency_key must be a string")
        try:
            seq = work.update(
                body["state"],
                actor=actor if actor is not None else body.get("actor"),
                note=body.get("note", ""),
                expected_version=body.get("expected_version"),
                idempotency_key=body.get("idempotency_key"),
            )
        except RecursionError:
            # A body that parses but is too deeply nested for the
            # canonicalizer is a client error, not a 500 (Prompt 8).
            return _bad_request("state is nested too deeply")
        except ValueError as e:
            # _canonical reports a too-deep (or non-finite-float)
            # state as ValueError; that is a client error too, not
            # a 500 (Day 27 13:00). Input-shape ValueErrors are
            # already rejected above, so only serialization failures
            # reach here.
            return _bad_request(str(e))
        except ConflictError as e:
            return JSONResponse(
                status_code=409, content={"error": "conflict", "detail": str(e)}
            )
        except InvariantViolation as e:
            # A rejection is the audit event this product exists to
            # record; it must be visible in the server log, not only
            # in the verdict log an operator has to poll (Prompt 8).
            log.warning(
                "rejected verdict on /v1/update: seq %s (%s)",
                e.seq,
                _log_safe(e.reason),
            )
            return JSONResponse(
                status_code=422,
                content={"seq": e.seq, "status": "REJECTED", "reason": e.reason},
            )
        return JSONResponse(
            status_code=200, content={"seq": seq, "status": "COMMITTED"}
        )

    @app.post("/v1/checkpoint")
    async def post_checkpoint(request: Request) -> JSONResponse:
        denied = await _guard(request)
        if denied is not None:
            return denied
        unknown = _unknown_query(request, set())
        if unknown is not None:
            return unknown
        body = await _read_body(request, max_body_bytes=max_body_bytes)
        if isinstance(body, JSONResponse):
            return body
        unknown = _unknown_body(body, {"name"})
        if unknown is not None:
            return unknown
        if not isinstance(body.get("name", ""), str):
            # A null name is not "no name": it used to 500 here (the
            # core regex got None) and silently re-commit the tip on
            # resume. Missing name still resolves to "" below.
            return _bad_request("name must be a string")
        cp_name = body.get("name", "")
        try:
            seq = work.checkpoint(cp_name)
        except ValueError as e:
            return JSONResponse(
                status_code=400, content={"error": "bad_request", "detail": str(e)}
            )
        return JSONResponse(status_code=200, content={"name": cp_name, "seq": seq})

    @app.post("/v1/resume")
    async def post_resume(request: Request) -> JSONResponse:
        denied = await _guard(request)
        if denied is not None:
            return denied
        unknown = _unknown_query(request, set())
        if unknown is not None:
            return unknown
        body = await _read_body(request, max_body_bytes=max_body_bytes)
        if isinstance(body, JSONResponse):
            return body
        unknown = _unknown_body(
            body, {"name", "actor", "note", "expected_version", "idempotency_key"}
        )
        if unknown is not None:
            return unknown
        if not isinstance(body.get("name", ""), str):
            # Same null-name guard as the checkpoint route: a null
            # name used to silently re-commit the current tip.
            return _bad_request("name must be a string")
        if not _is_str_or_null(body.get("actor")):
            return _bad_request("actor must be a string")
        if not _is_str_or_null(body.get("note")):
            return _bad_request("note must be a string")
        if not _is_int_or_null(body.get("expected_version")):
            return _bad_request("expected_version must be an integer")
        if not _is_str_or_null(body.get("idempotency_key")):
            return _bad_request("idempotency_key must be a string")
        try:
            seq = work.resume(
                body.get("name", ""),
                actor=actor if actor is not None else body.get("actor"),
                note=body.get("note"),
                expected_version=body.get("expected_version"),
                idempotency_key=body.get("idempotency_key"),
            )
        except KeyError as e:
            return JSONResponse(
                status_code=404, content={"error": "not_found", "detail": str(e)}
            )
        except RecursionError:
            # Resume reads the checkpoint state and re-commits it, so
            # a too-deep stored state reaches here the same way it
            # reaches post_update (Day 27 19:00).
            return _bad_request("state is nested too deeply")
        except ValueError as e:
            # _loads_state reports a too-deep stored state as
            # ValueError, and _canonical reports the re-commit the
            # same way; both are client errors, not 500s.
            return _bad_request(str(e))
        except ConflictError as e:
            return JSONResponse(
                status_code=409, content={"error": "conflict", "detail": str(e)}
            )
        except InvariantViolation as e:
            if e.seq is None:
                # No verdict was appended: this is the checkpoint
                # pin check in state(checkpoint=...) refusing a
                # repointed checkpoint before anything was judged.
                # Report it in the same shape as
                # GET /v1/state?checkpoint= instead of a REJECTED
                # verdict with seq null.
                log.warning(
                    "checkpoint pin mismatch on /v1/resume: %s",
                    _log_safe(e.reason),
                )
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": "checkpoint_pin_mismatch",
                        "detail": str(e),
                    },
                )
            log.warning(
                "rejected verdict on /v1/resume: seq %s (%s)",
                e.seq,
                _log_safe(e.reason),
            )
            return JSONResponse(
                status_code=422,
                content={"seq": e.seq, "status": "REJECTED", "reason": e.reason},
            )
        return JSONResponse(
            status_code=200, content={"seq": seq, "status": "COMMITTED"}
        )

    @app.get("/v1/history")
    def get_history(
        request: Request,
        limit: str | None = None,
        since_seq: str | None = None,
    ) -> Any:
        denied = _read_guard(request)
        if denied is not None:
            return denied
        unknown = _unknown_query(request, {"limit", "since_seq"})
        if unknown is not None:
            return unknown
        parsed_limit = _strict_int_param(limit, "limit")
        if isinstance(parsed_limit, JSONResponse):
            return parsed_limit
        parsed_since = _strict_int_param(since_seq, "since_seq")
        if isinstance(parsed_since, JSONResponse):
            return parsed_since
        # Reads are unauthenticated: no default/maximum meant one
        # request serialized the whole verdict log, however long.
        # Default and cap at 1000 rows; since_seq pages the rest.
        # Reject over-cap instead of clamping so an audit client
        # never silently receives a truncated log.
        limit_int = 1000 if parsed_limit is None else parsed_limit
        if limit_int < 0:
            return _bad_request("limit must be zero or more")
        if limit_int > 1000:
            return _bad_request(
                "limit must be at most 1000; page with since_seq"
            )
        if parsed_since is not None and parsed_since < 0:
            return _bad_request("since_seq must be zero or more")
        try:
            return {
                "history": work.history(
                    limit=limit_int, since_seq=parsed_since
                )
            }
        except ValueError as e:
            # BLOB or otherwise corrupt stored columns are a clean
            # error in the app shape, not a serialization 500.
            return _bad_request(str(e))

    @app.get("/v1/proposals/{seq}")
    def get_proposal(request: Request, seq: str) -> JSONResponse:
        denied = _read_guard(request)
        if denied is not None:
            return denied
        unknown = _unknown_query(request, set())
        if unknown is not None:
            return unknown
        parsed_seq = _strict_int_param(seq, "seq")
        if isinstance(parsed_seq, JSONResponse) or parsed_seq is None:
            return JSONResponse(
                status_code=422,
                content={
                    "error": "bad_request",
                    "detail": "path.seq: input should be a valid integer",
                },
            )
        try:
            proposal = work.proposal(parsed_seq)
        except KeyError as e:
            return JSONResponse(
                status_code=404, content={"error": "not_found", "detail": str(e)}
            )
        except ValueError as e:
            # A stored state too deep for this interpreter is a clean
            # client error, not a 500 (Day 27 19:00).
            return _bad_request(str(e))
        return JSONResponse(status_code=200, content={"proposal": proposal})

    @app.get("/v1/checkpoints")
    def get_checkpoints(request: Request) -> Any:
        denied = _read_guard(request)
        if denied is not None:
            return denied
        unknown = _unknown_query(request, set())
        if unknown is not None:
            return unknown
        try:
            return {"checkpoints": work.checkpoints()}
        except ValueError as e:
            return _bad_request(str(e))

    @app.get("/v1/verify")
    def get_verify(request: Request) -> Any:
        denied = _read_guard(request)
        if denied is not None:
            return denied
        unknown = _unknown_query(request, set())
        if unknown is not None:
            return unknown
        try:
            return {"ok": work.verify()}
        except ValueError as e:
            return _bad_request(str(e))

    return app
