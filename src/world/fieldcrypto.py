"""Per-field authenticated encryption for WORLD states (stdlib-only).

Construction (documented, not novel):
  - Subkeys: ``k_enc = HMAC(master, b"world-enc-v1")``,
    ``k_mac = HMAC(master, b"world-mac-v1")`` (domain separation).
  - Stream cipher: ``keystream_i = HMAC(k_enc, nonce || i)`` (CTR mode
    with HMAC-SHA256 as the block function), XORed with the plaintext.
  - Authentication: ``tag = HMAC(k_mac, len-prefixed nonce, ciphertext,
    and aad)`` (encrypt-then-MAC, envelope version ``world-enc-v2``).
    The length prefixes stop a truncated ciphertext from authenticating
    under an extended AAD, which the v1 concatenation allowed. Decrypt
    still accepts v1 envelopes so stored ciphertext stays readable;
    new envelopes are always v2. Decryption rejects forged or
    transplanted envelopes instead of returning garbage.

This is the standard encrypt-then-MAC pattern from the applied-crypto
literature; it is NOT AES-GCM (no AES in the stdlib). The 32-byte
per-block keystream and 256-bit tags give ample margins for field-sized
payloads. Keys are 32 random bytes; generate with ``secrets.token_bytes``.

The envelope binds ``aad`` (associated data, e.g. the world name and
field path) so an encrypted field cannot be silently transplanted into
another world or field.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import secrets

NONCE_BYTES = 16
MAC_BYTES = 32


class DecryptionError(ValueError):
    """The envelope is forged, tampered, or the key is wrong."""


def _require_bytes(value: bytes, label: str) -> bytes:
    """Raw bytes of a bytes-like value.

    A memoryview over a non-byte format (array('I'), array('H'))
    must convert by its raw bytes: iterating it yields element
    ints, so encrypt used to truncate or crash on values over 255
    and len() counted elements, not bytes. ``tobytes()`` is the
    raw conversion for every format and shape.
    """
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, memoryview):
        try:
            return value.tobytes()
        except ValueError as e:
            raise TypeError(f"{label} must be bytes: {e}") from e
    raise TypeError(f"{label} must be bytes, got {type(value).__name__}")


def _require_key(value: bytes, label: str = "master_key") -> bytes:
    """Bytes-like only: ``bytes(32)`` is a zero key, not a caller key."""
    return _require_bytes(value, label)


def _subkey(master_key: bytes, label: bytes) -> bytes:
    return hmac.new(_require_key(master_key), label, hashlib.sha256).digest()


def _mac_input(nonce: bytes, ct: bytes, aad: bytes) -> bytes:
    """Length-prefixed MAC input (v2): field boundaries are unambiguous."""
    out = bytearray(b"world-enc-v2")
    for part in (nonce, ct, aad):
        out += len(part).to_bytes(8, "big") + part
    return bytes(out)


def _keystream(k_enc: bytes, nonce: bytes, nbytes: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < nbytes:
        out.extend(
            hmac.new(
                k_enc,
                nonce + counter.to_bytes(8, "big"),
                hashlib.sha256,
            ).digest()
        )
        counter += 1
    return bytes(out[:nbytes])


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _unb64(s: str) -> bytes:
    # validate=True: junk suffixes are malformed, not silently ignored.
    # Canonical form only: flipping unused trailing bits in the last
    # character decodes to the same bytes, so two different envelope
    # texts authenticated identically. Re-encoding must reproduce
    # the input exactly, as with the rotation-certificate hex rule.
    raw = base64.b64decode(s.encode("ascii"), validate=True)
    if _b64(raw) != s:
        raise ValueError("non-canonical base64")
    return raw


def encrypt(master_key: bytes, plaintext: bytes, aad: bytes) -> dict:
    """Encrypt; returns a JSON-serializable envelope dict."""
    master = _require_key(master_key)
    if len(master) < 16:
        raise ValueError("master key must be at least 16 bytes")
    plain = _require_bytes(plaintext, "plaintext")
    aad_bytes = _require_bytes(aad, "aad")
    k_enc = _subkey(master, b"world-enc-v1")
    k_mac = _subkey(master, b"world-mac-v1")
    nonce = secrets.token_bytes(NONCE_BYTES)
    ct = bytes(a ^ b for a, b in zip(plain, _keystream(k_enc, nonce, len(plain))))
    tag = hmac.new(k_mac, _mac_input(nonce, ct, aad_bytes), hashlib.sha256).digest()
    return {
        "__enc": "world-enc-v2",
        "nonce": _b64(nonce),
        "ct": _b64(ct),
        "tag": _b64(tag),
    }


def decrypt(master_key: bytes, envelope: dict, aad: bytes) -> bytes:
    """Decrypt; raises DecryptionError on any failure."""
    if not isinstance(envelope, dict):
        raise DecryptionError(
            f"malformed envelope: expected a dict, got {type(envelope).__name__}"
        )
    master = _require_key(master_key)
    if len(master) < 16:
        # encrypt refuses keys under 16 bytes, so no legitimately
        # produced envelope (v1 or v2) was made with one; accepting
        # a 1-byte or empty key here only authenticated envelopes
        # forged around a guessable key.
        raise ValueError("master key must be at least 16 bytes")
    aad_bytes = _require_bytes(aad, "aad")
    version = envelope.get("__enc")
    if version not in ("world-enc-v1", "world-enc-v2"):
        raise DecryptionError("not a world-enc envelope")
    unknown = set(envelope) - {"__enc", "nonce", "ct", "tag", "key_id", "key_fp"}
    if unknown:
        # Extra keys are unauthenticated metadata riding on an
        # authenticated envelope; only the documented key_id/key_fp
        # annotations may accompany the ciphertext fields.
        raise DecryptionError(
            f"malformed envelope: unknown keys {sorted(map(str, unknown))}"
        )
    try:
        for name in ("nonce", "ct", "tag"):
            if type(envelope[name]) is not str:
                raise DecryptionError(f"malformed envelope: {name} must be a string")
        nonce = _unb64(envelope["nonce"])
        ct = _unb64(envelope["ct"])
        tag = _unb64(envelope["tag"])
    except DecryptionError:
        raise
    except (KeyError, TypeError, ValueError) as e:
        raise DecryptionError(f"malformed envelope: {e}") from e
    if len(nonce) != NONCE_BYTES or len(tag) != MAC_BYTES:
        raise DecryptionError("malformed envelope fields")
    k_enc = _subkey(master, b"world-enc-v1")
    k_mac = _subkey(master, b"world-mac-v1")
    if version == "world-enc-v2":
        mac_data = _mac_input(nonce, ct, aad_bytes)
    else:
        # Legacy v1 concatenation, accepted only for stored envelopes.
        mac_data = nonce + ct + aad_bytes
    expect = hmac.new(k_mac, mac_data, hashlib.sha256).digest()
    if not hmac.compare_digest(expect, tag):
        raise DecryptionError(
            "authentication failed: wrong key, tampered ciphertext, "
            "or transplanted envelope"
        )
    return bytes(a ^ b for a, b in zip(ct, _keystream(k_enc, nonce, len(ct))))


def is_envelope(value) -> bool:
    """Marker check: True for any dict claiming to be an envelope.

    Decrypt/redact paths use this so a damaged envelope errors loudly
    instead of passing as plaintext. Encrypt paths use
    :func:`is_full_envelope` so marker-only plaintext still encrypts.
    """
    return isinstance(value, dict) and value.get("__enc") in (
        "world-enc-v1",
        "world-enc-v2",
    )


def is_full_envelope(value) -> bool:
    """True only for a complete, well-formed envelope shape."""
    if not is_envelope(value):
        return False
    if set(value) - {"__enc", "nonce", "ct", "tag", "key_id", "key_fp"}:
        return False
    try:
        return (
            type(value["nonce"]) is str
            and type(value["ct"]) is str
            and type(value["tag"]) is str
            and len(_unb64(value["nonce"])) == NONCE_BYTES
            and len(_unb64(value["tag"])) == MAC_BYTES
            and _unb64(value["ct"]) is not None
        )
    except (KeyError, TypeError, ValueError):
        return False


def key_fingerprint(key: bytes) -> str:
    return hashlib.sha256(_require_key(key, "key")).hexdigest()[:16]


def _reject_surrogates(value: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("value must not contain lone surrogates") from None


def _require_strict_json(value) -> None:
    """Strict JSON only, iteratively.

    ``json.dumps`` coerces int/bool keys to strings, tuples to
    lists, and emits NaN/Infinity as non-JSON tokens, so two
    different values could encrypt to identical plaintext bytes
    and decrypt to a third value. Reject instead of coercing.
    """
    seen: set[int] = set()
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list)):
            if id(node) in seen:
                raise ValueError("value must not contain cycles or shared nodes")
            seen.add(id(node))
        if isinstance(node, dict):
            for key, item in node.items():
                # Exact str only: a str subclass key used to pass
                # here while a str subclass value was rejected, and
                # a surrogate key encoded to an escaped form that
                # decoded back to a lone surrogate.
                if type(key) is not str:
                    raise TypeError(
                        f"value keys must be strings, got {type(key).__name__}"
                    )
                _reject_surrogates(key)
                stack.append(item)
        elif isinstance(node, list):
            stack.extend(node)
        elif type(node) is str:
            _reject_surrogates(node)
        elif isinstance(node, bool) or node is None or type(node) is int:
            pass
        elif type(node) is float:
            if not math.isfinite(node):
                raise ValueError("value numbers must be finite")
        else:
            raise TypeError(f"value must be strict JSON, got {type(node).__name__}")


def encode_value(value) -> bytes:
    _require_strict_json(value)
    # Iterative encoding, byte-identical to
    # json.dumps(value, sort_keys=True) for strict JSON, so deep
    # values do not die with RecursionError.
    parts: list[str] = []
    stack: list[tuple[str, object]] = [("value", value)]
    while stack:
        kind, node = stack.pop()
        if kind == "text":
            parts.append(node)  # type: ignore[arg-type]
        elif isinstance(node, dict):
            items = sorted(node.items())
            stack.append(("text", "}"))
            for index in range(len(items) - 1, -1, -1):
                key, item = items[index]
                if index < len(items) - 1:
                    stack.append(("text", ", "))
                stack.append(("value", item))
                stack.append(("text", json.dumps(key) + ": "))
            stack.append(("text", "{"))
        elif isinstance(node, list):
            stack.append(("text", "]"))
            for index in range(len(node) - 1, -1, -1):
                if index < len(node) - 1:
                    stack.append(("text", ", "))
                stack.append(("value", node[index]))
            stack.append(("text", "["))
        else:
            parts.append(json.dumps(node, allow_nan=False))
    return "".join(parts).encode("utf-8")


def decode_value(raw: bytes):
    raw_bytes = _require_bytes(raw, "raw")

    def reject_constant(name: str):
        raise ValueError(f"non-JSON constant {name} in encoded value")

    def reject_duplicates(pairs):
        out = {}
        for key, item in pairs:
            if key in out:
                raise ValueError(f"duplicate key {key!r} in encoded value")
            out[key] = item
        return out

    try:
        value = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=reject_constant,
            object_pairs_hook=reject_duplicates,
        )
    except RecursionError as exc:
        raise ValueError("encoded value is nested too deeply") from exc
    _require_strict_json(value)
    return value
