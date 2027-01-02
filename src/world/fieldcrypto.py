"""Per-field authenticated encryption for WORLD states (stdlib-only).

Construction (documented, not novel):
  - Subkeys: ``k_enc = HMAC(SHA256(master), b"world-enc-v1")``,
    ``k_mac = HMAC(SHA256(master), b"world-mac-v1")`` (domain
    separation). The master is hashed first because HMAC
    zero-pads short keys to the block size: used raw, distinct
    keys differing only by trailing zero bytes were equivalent
    while their fingerprints differed (envelope v3; v2/v1
    envelopes still decrypt under the legacy raw derivation).
  - Stream cipher: ``keystream_i = HMAC(k_enc, nonce || i)`` (CTR mode
    with HMAC-SHA256 as the block function), XORed with the plaintext.
  - Authentication: ``tag = HMAC(k_mac, len-prefixed nonce, ciphertext,
    and aad)`` (encrypt-then-MAC, envelope version ``world-enc-v3``).
    The length prefixes stop a truncated ciphertext from authenticating
    under an extended AAD, which the v1 concatenation allowed. Decrypt
    still accepts v1 envelopes so stored ciphertext stays readable;
    new envelopes are always v3. Decryption rejects forged or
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


def _subkey(master_key: bytes, label: bytes, *, legacy: bool = False) -> bytes:
    master = _require_key(master_key)
    if not legacy:
        # Normalize: HMAC zero-pads keys shorter than the block
        # size, so b"K"*16 and b"K"*16 + 48 zero bytes derived
        # identical subkeys. Hashing first makes every distinct
        # master key derive distinct subkeys.
        master = hashlib.sha256(master).digest()
    return hmac.new(master, label, hashlib.sha256).digest()


def _mac_input(
    nonce: bytes,
    ct: bytes,
    aad: bytes,
    version: bytes = b"world-enc-v3",
    key_id: bytes = b"",
) -> bytes:
    """Length-prefixed MAC input: field boundaries are unambiguous."""
    out = bytearray(version)
    parts = (nonce, ct, aad, key_id) if version == b"world-enc-v4" else (
        nonce, ct, aad,
    )
    for part in parts:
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


def _snapshot_envelope(envelope: dict) -> dict:
    """Plain copy of an envelope dict through unbound slots.

    A dict subclass overriding get() claimed world-enc-v2 while
    storing a bogus version marker, and decrypt believed the
    override. Stored items and plain key text decide.
    """
    out: dict = {}
    for key, value in dict.items(envelope):
        plain_key = str.__str__(key) if isinstance(key, str) else key
        if plain_key in out:
            raise DecryptionError("malformed envelope: duplicate keys")
        out[plain_key] = value
    return out


def _annotation_error(envelope: dict) -> str | None:
    """Why key_id/key_fp annotations are malformed, or None.

    The annotations ride outside the MAC, so their shape is
    checked strictly and decrypt additionally binds key_fp to
    the actual key: a transplanted fingerprint must not make
    callers select or trust the wrong key.
    """
    if "key_id" in envelope:
        key_id = envelope["key_id"]
        if type(key_id) is not str or not key_id or len(key_id) > 200:
            return (
                "malformed envelope: key_id must be a nonempty "
                "string of at most 200 characters"
            )
        try:
            key_id.encode("utf-8")
        except UnicodeEncodeError:
            return "malformed envelope: key_id must not contain lone surrogates"
    if "key_fp" in envelope:
        key_fp = envelope["key_fp"]
        if (
            type(key_fp) is not str
            or len(key_fp) != 16
            or any(char not in "0123456789abcdef" for char in key_fp)
        ):
            return "malformed envelope: key_fp must be a 16-char hex fingerprint"
    return None


def encrypt(
    master_key: bytes,
    plaintext: bytes,
    aad: bytes,
    *,
    key_id: str | None = None,
) -> dict:
    """Encrypt; returns a JSON-serializable envelope dict.

    With ``key_id``, a v4 envelope binds the id into the MAC: a
    standalone caller selecting a key by key_id cannot be
    misdirected by a swapped annotation. Without it, v3 as
    before (core binds its key_id through the AAD instead).
    """
    if key_id is not None:
        probe = {"key_id": key_id}
        error = _annotation_error(probe)
        if error is not None:
            raise ValueError(error)
    master = _require_key(master_key)
    if len(master) < 16:
        raise ValueError("master key must be at least 16 bytes")
    plain = _require_bytes(plaintext, "plaintext")
    aad_bytes = _require_bytes(aad, "aad")
    k_enc = _subkey(master, b"world-enc-v1")
    k_mac = _subkey(master, b"world-mac-v1")
    nonce = secrets.token_bytes(NONCE_BYTES)
    ct = bytes(a ^ b for a, b in zip(plain, _keystream(k_enc, nonce, len(plain))))
    if key_id is not None:
        tag = hmac.new(
            k_mac,
            _mac_input(
                nonce, ct, aad_bytes, b"world-enc-v4",
                key_id.encode("utf-8"),
            ),
            hashlib.sha256,
        ).digest()
        return {
            "__enc": "world-enc-v4",
            "nonce": _b64(nonce),
            "ct": _b64(ct),
            "tag": _b64(tag),
            "key_id": key_id,
        }
    tag = hmac.new(k_mac, _mac_input(nonce, ct, aad_bytes), hashlib.sha256).digest()
    return {
        "__enc": "world-enc-v3",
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
    envelope = _snapshot_envelope(envelope)
    annotation_error = _annotation_error(envelope)
    if annotation_error is not None:
        raise DecryptionError(annotation_error)
    if "key_fp" in envelope and envelope["key_fp"] != key_fingerprint(master):
        raise DecryptionError(
            "authentication failed: key_fp does not match the decryption key"
        )
    version = envelope.get("__enc")
    if version not in (
        "world-enc-v1", "world-enc-v2", "world-enc-v3", "world-enc-v4",
    ):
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
    legacy = version not in ("world-enc-v3", "world-enc-v4")
    k_enc = _subkey(master, b"world-enc-v1", legacy=legacy)
    k_mac = _subkey(master, b"world-mac-v1", legacy=legacy)
    if version == "world-enc-v4":
        if "key_id" not in envelope:
            raise DecryptionError(
                "malformed envelope: v4 envelope must carry key_id"
            )
        mac_data = _mac_input(
            nonce, ct, aad_bytes, b"world-enc-v4",
            envelope["key_id"].encode("utf-8"),
        )
    elif version in ("world-enc-v2", "world-enc-v3"):
        mac_data = _mac_input(nonce, ct, aad_bytes, version.encode("ascii"))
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
    if not isinstance(value, dict):
        return False
    marker = dict.get(value, "__enc")
    return isinstance(marker, str) and str.__str__(marker) in (
        "world-enc-v1",
        "world-enc-v2",
        "world-enc-v3",
        "world-enc-v4",
    )


def is_full_envelope(value) -> bool:
    """True only for a complete, well-formed envelope shape."""
    if not is_envelope(value):
        return False
    try:
        value = _snapshot_envelope(value)
    except DecryptionError:
        return False
    if set(value) - {"__enc", "nonce", "ct", "tag", "key_id", "key_fp"}:
        return False
    if _annotation_error(value) is not None:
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
    raw = _require_key(key, "key")
    if len(raw) < 16:
        # encrypt/decrypt refuse keys under 16 bytes; a
        # fingerprint for one implied a usable key existed.
        raise ValueError("key must be at least 16 bytes")
    return hashlib.sha256(raw).hexdigest()[:16]


def _reject_surrogates(value: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("value must not contain lone surrogates") from None


def _snapshot_strict_json(value):
    """Plain strict-JSON copy, iteratively, or raise.

    ``json.dumps`` coerces int/bool keys to strings, tuples to
    lists, and emits NaN/Infinity as non-JSON tokens, so two
    different values could encrypt to identical plaintext bytes
    and decrypt to a third value. Reject instead of coercing.
    Containers are read through unbound slots: a dict subclass
    whose items() lied encoded a value it did not store.
    Integers are capped at 4096 bits, matching the other
    modules, so encoding never dies on the digit limit.
    """
    seen: set[int] = set()
    copies: dict[int, object] = {}
    order: list = []
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list)):
            if id(node) in seen:
                raise ValueError("value must not contain cycles or shared nodes")
            seen.add(id(node))
            order.append(node)
            if isinstance(node, dict):
                for key, item in dict.items(node):
                    if type(key) is not str:
                        raise TypeError(
                            f"value keys must be strings, got {type(key).__name__}"
                        )
                    _reject_surrogates(key)
                    stack.append(item)
            else:
                stack.extend(
                    list.__getitem__(node, i) for i in range(list.__len__(node))
                )
        elif type(node) is str:
            _reject_surrogates(node)
        elif isinstance(node, bool) or node is None or type(node) is int:
            if type(node) is int and node.bit_length() > 4096:
                raise ValueError("value integer is too large to represent")
        elif type(node) is float:
            if not math.isfinite(node):
                raise ValueError("value numbers must be finite")
        else:
            raise TypeError(f"value must be strict JSON, got {type(node).__name__}")
    for node in reversed(order):
        if isinstance(node, dict):
            copies[id(node)] = {
                key: copies.get(id(item), item) for key, item in dict.items(node)
            }
        else:
            copies[id(node)] = [
                copies.get(id(item), item)
                for item in (
                    list.__getitem__(node, i) for i in range(list.__len__(node))
                )
            ]
    return copies.get(id(value), value)


def _require_strict_json(value) -> None:
    _snapshot_strict_json(value)


def encode_value(value) -> bytes:
    value = _snapshot_strict_json(value)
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

    def parse_int(text: str) -> int:
        if len(text.lstrip("-")) > 1234:
            raise ValueError("encoded value integer is too large to represent")
        return int(text)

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
            parse_int=parse_int,
            object_pairs_hook=reject_duplicates,
        )
    except RecursionError as exc:
        raise ValueError("encoded value is nested too deeply") from exc
    _require_strict_json(value)
    return value
