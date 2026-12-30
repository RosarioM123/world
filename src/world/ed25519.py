"""Pure-Python Ed25519 (public-domain construction after Bernstein).

Vendored so ``world`` stays stdlib-only: no ``cryptography``/``nacl``
dependency for signed checkpoints with public verifiability. Implements
signing and verification per RFC 8032; validated against the RFC 8032
section 7.1 test vectors in ``tests/test_world_signing_ed25519.py``.

Do NOT use this for high-throughput signing: it is constant-effort but
not constant-time, and runs at tens of operations per second. For bulk
use, swap in a constant-time backend behind the same function names.
"""

from __future__ import annotations

import hashlib
import os

__all__ = [
    "SCALAR_BYTES",
    "checkvalid",
    "create_keypair",
    "is_valid_public_key",
    "publickey",
    "signature",
]

SCALAR_BYTES = 32

# Field and group parameters (RFC 8032 section 5.1).
_Q = (1 << 255) - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _Q - 2, _Q)) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)
_MASK255 = (1 << 255) - 1


def _as_bytes(value: object) -> bytes | None:
    """Plain bytes for byte-like input, else None. Never raises.

    Released memoryviews raise on any access, and len() on a
    memoryview counts elements, not bytes: 32 uint16 elements
    passed a 32-byte length check while carrying 64 bytes.
    Only single-byte element views are byte strings here.
    """
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, memoryview):
        try:
            if value.ndim != 1 or value.itemsize != 1:
                return None
            return value.tobytes()
        except ValueError:
            return None
    return None


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _Q - 2, _Q) % _Q
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = (x * _I) % _Q
    if x % 2 != 0:
        x = _Q - x
    return x


# Base point, in affine coordinates.
_Bx = _xrecover(4 * pow(5, _Q - 2, _Q) % _Q)
_By = 4 * pow(5, _Q - 2, _Q) % _Q


def _to_extended(pt: tuple[int, int]) -> tuple[int, int, int, int]:
    x, y = pt
    return (x, y, 1, x * y % _Q)


def _edwards(
    p: tuple[int, int, int, int], q: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    """Extended-coordinate addition (Hisil-Wong-Carter-Dawson formula)."""
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _Q
    b = (y1 + x1) * (y2 + x2) % _Q
    c = t1 * 2 * _D % _Q * t2 % _Q
    dd = z1 * 2 * z2 % _Q
    e = (b - a) % _Q
    f = (dd - c) % _Q
    g = (dd + c) % _Q
    h = (b + a) % _Q
    return (e * f % _Q, g * h % _Q, f * g % _Q, e * h % _Q)


_IDENTITY = (0, 1, 1, 0)


def _scalarmult(p: tuple[int, int, int, int], e: int) -> tuple[int, int, int, int]:
    result = _IDENTITY
    while e > 0:
        if e & 1:
            result = _edwards(result, p)
        p = _edwards(p, p)
        e >>= 1
    return result


def _encodepoint(p: tuple[int, int, int, int]) -> bytes:
    x, y, z, _t = p
    zi = pow(z, _Q - 2, _Q)
    x = x * zi % _Q
    y = y * zi % _Q
    return ((y & _MASK255) | ((x & 1) << 255)).to_bytes(32, "little")


def _decodepoint(s: bytes) -> tuple[int, int, int, int]:
    if len(s) != 32:
        raise ValueError("encoded point must be 32 bytes")
    y = int.from_bytes(s, "little")
    sign = y >> 255
    y &= _MASK255
    if y >= _Q:
        # Non-canonical encoding: y and y - q name the same point,
        # so one key would have two byte identities.
        raise ValueError("point encoding is not canonical")
    x = _xrecover(y)
    if x == 0 and sign:
        raise ValueError("point encoding has negative zero x")
    if (x & 1) != sign:
        x = _Q - x
    if (-x * x + y * y - 1 - _D * x * x * y * y) % _Q != 0:
        raise ValueError("point is not on the curve")
    return _to_extended((x, y))


def _is_identity(p: tuple[int, int, int, int]) -> bool:
    x, y, z, _t = p
    return x % _Q == 0 and (y - z) % _Q == 0


def _in_prime_subgroup(p: tuple[int, int, int, int]) -> bool:
    """True only for non-identity points of prime order L.

    Small-order points (identity included) satisfy the verification
    equation for attacker-chosen signatures: with A = identity,
    R = S*B verifies for every message. Mixed torsion components
    are rejected too. Legitimately generated keys and R values are
    scalar multiples of the base point, so they always pass.
    """
    if _is_identity(_scalarmult(p, 8)):
        return False
    return _is_identity(_scalarmult(p, _L))


# Small-scalar bound. A public key k*B (or (L-k)*B) for small k
# has a publicly known discrete log, so anyone can forge
# signatures under it exactly as with a small-order key: choose r,
# set R = r*B and S = r + H(R, A, m) * k. Legitimately generated
# keys are clamped scalars (a multiple of 8 in [2**254, 2**255)),
# so no legit key falls within this bound of 0 or L.
#
# The bound is 2**24 (effectively 2**24 + 16383, see below),
# checked by baby-step giant-step instead of a denylist of
# encodings: baby steps j*B for j < 16384 are precomputed once
# per process, and each key then needs 1025 giant steps in each
# direction (A and -A), batch-inverted. Measured on the mission
# VM: baby table build about 0.16 s once; a distinct legit key
# adds about 20 ms over the subgroup check; repeat keys hit a
# verdict cache. A larger bound is not free in pure Python: the
# giant-step count grows linearly with bound / baby steps, and
# an attacker with optimized code can baby-step giant-step far
# past 2**24, so this remains a denylist of trivially
# brute-forceable scalars, not a proof that a key above the
# bound was generated honestly or that its discrete log is
# unknown to whoever chose it.
_SMALL_SCALAR_BOUND = 1 << 24
_BABY_STEPS = 16384
_GIANT_STEPS = _SMALL_SCALAR_BOUND // _BABY_STEPS
_baby_x_coords: frozenset[int] | None = None
_small_scalar_verdicts: dict[bytes, bool] = {}
_subgroup_verdicts: dict[bytes, bool] = {}


def _batch_affine_x(points: list[tuple[int, int, int, int]]) -> list[int]:
    """Affine x coordinates with one modular inverse total."""
    prefix: list[int] = []
    acc = 1
    for _x, _y, z, _t in points:
        acc = acc * z % _Q
        prefix.append(acc)
    inv = pow(acc, _Q - 2, _Q)
    xs = [0] * len(points)
    for index in range(len(points) - 1, -1, -1):
        x, _y, z, _t = points[index]
        zi = inv * (prefix[index - 1] if index else 1) % _Q
        inv = inv * z % _Q
        xs[index] = x * zi % _Q
    return xs


def _baby_step_x_coords() -> frozenset[int]:
    """Affine x of j*B for 0 <= j < _BABY_STEPS, cached.

    x alone identifies a point up to sign, which is exactly the
    k versus L-k ambiguity the check must cover.
    """
    global _baby_x_coords
    if _baby_x_coords is not None:
        return _baby_x_coords
    points = [_IDENTITY]
    point = _IDENTITY
    for _ in range(_BABY_STEPS - 1):
        point = _edwards(point, _BASE_EXT)
        points.append(point)
    _baby_x_coords = frozenset(_batch_affine_x(points))
    return _baby_x_coords


def _is_small_scalar_point(point: tuple[int, int, int, int]) -> bool:
    """True when point is k*B or (L-k)*B for k <= bound + baby - 1.

    Giant steps walk A - i*_BABY_STEPS*B for i in
    [0, _GIANT_STEPS]; an x-coordinate match with a baby step
    j*B means A = (i*_BABY_STEPS +/- j)*B. Walking -A as well
    covers (L-k)*B. Callers check prime-subgroup membership
    first, so the x=0 match is the identity, not the order-2
    point, and no legit key false-positives.
    """
    baby = _baby_step_x_coords()
    step = _scalarmult(_BASE_EXT, _BABY_STEPS)
    neg_step = ((-step[0]) % _Q, step[1], step[2], (-step[3]) % _Q)
    for start in (point, ((-point[0]) % _Q, point[1], point[2], (-point[3]) % _Q)):
        points = [start]
        current = start
        for _ in range(_GIANT_STEPS):
            current = _edwards(current, neg_step)
            points.append(current)
        if any(x in baby for x in _batch_affine_x(points)):
            return True
    return False


def _is_small_scalar_key(raw: bytes) -> bool:
    """True for a canonical encoding of k*B or (L-k)*B, small k."""
    cached = _small_scalar_verdicts.get(raw)
    if cached is not None:
        return cached
    try:
        point = _decodepoint(raw)
    except ValueError:
        return False
    verdict = _key_in_prime_subgroup(raw, point) and _is_small_scalar_point(point)
    if len(_small_scalar_verdicts) >= 8192:
        _small_scalar_verdicts.clear()
    _small_scalar_verdicts[raw] = verdict
    return verdict


def _key_in_prime_subgroup(raw: bytes, point: tuple[int, int, int, int]) -> bool:
    """Subgroup verdict cached by raw key bytes (bounded).

    The [L]P scalarmult is the expensive part of repeat verifies
    under the same key; the verdict for fixed bytes never changes.
    """
    cached = _subgroup_verdicts.get(raw)
    if cached is not None:
        return cached
    verdict = _in_prime_subgroup(point)
    if len(_subgroup_verdicts) >= 8192:
        _subgroup_verdicts.clear()
    _subgroup_verdicts[raw] = verdict
    return verdict


def is_valid_public_key(public_key: bytes) -> bool:
    """Canonical, on-curve, prime-subgroup public key check.

    Small-scalar keys (k*B or (L-k)*B for small k) are rejected
    too: their discrete log is public, so signatures under them
    are forgeable by anyone.
    """
    raw = _as_bytes(public_key)
    if raw is None or len(raw) != 32:
        return False
    try:
        point = _decodepoint(raw)
    except ValueError:
        return False
    if not _key_in_prime_subgroup(raw, point):
        return False
    cached = _small_scalar_verdicts.get(raw)
    if cached is not None:
        return not cached
    verdict = _is_small_scalar_point(point)
    if len(_small_scalar_verdicts) >= 8192:
        _small_scalar_verdicts.clear()
    _small_scalar_verdicts[raw] = verdict
    return not verdict


def _clamp(h: bytes) -> int:
    """Clamp the left half of SHA-512(sk) into the secret scalar."""
    v = int.from_bytes(h[:32], "little")
    v &= ~7
    v &= ~(1 << 255)
    v |= 1 << 254
    return v


def _hint(data: bytes) -> int:
    return int.from_bytes(_sha512(data), "little")


_BASE_EXT = _to_extended((_Bx, _By))


def publickey(secret_key: bytes) -> bytes:
    """Derive the 32-byte public key from a 32-byte secret seed."""
    raw_secret = _as_bytes(secret_key)
    if raw_secret is None or len(raw_secret) != 32:
        raise ValueError("secret key must be 32 bytes")
    a = _clamp(_sha512(raw_secret))
    return _encodepoint(_scalarmult(_BASE_EXT, a))


def signature(message: bytes, secret_key: bytes, public_key: bytes) -> bytes:
    """Sign ``message``; returns the 64-byte signature R || S."""
    raw_secret = _as_bytes(secret_key)
    if raw_secret is None or len(raw_secret) != 32:
        raise ValueError("secret key must be 32 bytes")
    raw_message = _as_bytes(message)
    if raw_message is None:
        raise TypeError("message must be bytes")
    raw_public = _as_bytes(public_key)
    if raw_public is None or len(raw_public) != 32:
        raise ValueError("public key must be 32 bytes")
    secret_key = raw_secret
    message = raw_message
    public_key = raw_public
    # Derive once from the clamped scalar: publickey() here would
    # redo the SHA-512 and a full scalarmult just to compare.
    h = _sha512(secret_key)
    a = _clamp(h)
    if public_key != _encodepoint(_scalarmult(_BASE_EXT, a)):
        # Signing under a foreign or small-order public key would
        # mint a signature that misattributes or never verifies.
        raise ValueError("public key does not match the secret key")
    r = _hint(h[32:] + message) % _L
    encoded_r = _encodepoint(_scalarmult(_BASE_EXT, r))
    s = (r + _hint(encoded_r + public_key + message) * a) % _L
    return encoded_r + s.to_bytes(32, "little")


def checkvalid(sig: bytes, message: bytes, public_key: bytes) -> bool:
    """Verify a signature. Returns True/False, never raises on bad input."""
    raw_sig = _as_bytes(sig)
    raw_message = _as_bytes(message)
    raw_public = _as_bytes(public_key)
    if raw_sig is None or raw_message is None or raw_public is None:
        return False
    sig = raw_sig
    message = raw_message
    public_key = raw_public
    try:
        if len(sig) != 64 or len(public_key) != 32:
            return False
        big_r = _decodepoint(sig[:32])
        a_pt = _decodepoint(public_key)
        # A must be in the prime subgroup (small-order and mixed
        # torsion keys are forgeable or misattributing) and must
        # not be a small-scalar key, whose discrete log is public
        # and equally forgeable. R only needs small-order
        # rejection: under the exact equation with a subgroup A,
        # a torsion component in R cannot be arranged without
        # the secret key.
        if _is_small_scalar_key(public_key):
            return False
        if not _key_in_prime_subgroup(public_key, a_pt) or _is_identity(
            _scalarmult(big_r, 8)
        ):
            return False
        s = int.from_bytes(sig[32:], "little")
        if s >= _L:
            return False
        h = _hint(_encodepoint(big_r) + public_key + message)
        # Check S*B == R + h*A in extended coordinates.
        lhs = _scalarmult(_BASE_EXT, s)
        rhs = _edwards(big_r, _scalarmult(a_pt, h))
        x1, y1, z1, _ = lhs
        x2, y2, z2, _ = rhs
        return (x1 * z2 - x2 * z1) % _Q == 0 and (y1 * z2 - y2 * z1) % _Q == 0
    except (TypeError, ValueError):
        return False


def create_keypair(seed: bytes | None = None) -> tuple[bytes, bytes]:
    """Generate a (secret_key, public_key) pair from an optional 32-byte seed."""
    if seed is None:
        seed = os.urandom(32)
    raw_seed = _as_bytes(seed)
    if raw_seed is None or len(raw_seed) != 32:
        raise ValueError("seed must be 32 bytes")
    sk = raw_seed
    return sk, publickey(sk)
