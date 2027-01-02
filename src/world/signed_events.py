"""Signed events: authenticated actors over a hash-linked chain.

Prompt 9 Priority 3. A signed event binds an actor id, an event
type, a JSON payload, a timestamp, and the previous event's hash
into one Ed25519 signature. Verification needs only the actor's
public key from the registry (``world.actors``), so a third party
can check who said what without trusting the server that stored
the events.

What this proves and what it does not:

- Proves: the holder of the actor's secret key signed exactly
  this payload in exactly this chain position. Tampering with
  payload, actor, type, timestamp, or order breaks verification.
- Does not prove: the payload is true, the timestamp is honest
  (it is signer-asserted), or the key was not stolen. A valid
  signature is integrity and attribution evidence, never truth.
- Revoked actors: chain verification flags events from revoked
  actors as failures. That is a policy choice, documented here:
  revocation usually means the key is no longer trusted, and
  silently accepting its events would hide exactly the signal a
  verifier needs. Callers who need historical acceptance can
  verify event by event with ``verify_event``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast

from . import ed25519
from .actors import (
    REGISTRY_KEY,
    ActorRegistry,
    Permission,
    PermissionDenied,
    _plain_registry,
)

__all__ = [
    "GENESIS_PREV_HASH",
    "ChainReport",
    "SignedEvent",
    "append_event",
    "load_events",
    "make_rotation_certificate",
    "sign_event",
    "verify_chain",
    "verify_event",
    "verify_rotation_certificate",
]

GENESIS_PREV_HASH = "0" * 64
_DOMAIN = "world.signed_event.v1"
# Bound events (world_id present) sign under a v2 domain so a
# legacy signature can never be reinterpreted as a bound one.
_DOMAIN_V2 = "world.signed_event.v2"
_HEX = frozenset("0123456789abcdef")


def _unknown_keys_text(unknown: set[Any]) -> str:
    """Sorted unknown-key labels for an error message.

    Unknown keys can mix types (1 and "x"), where sorted() on
    the raw keys raises TypeError and masks the clean ValueError
    the caller is owed. Labels are reprs, with a type-name
    fallback for a key whose repr itself raises.
    """
    labels = []
    for key in unknown:
        try:
            labels.append(repr(key))
        except Exception:  # noqa: BLE001 - hostile repr must not mask the error
            labels.append(f"<{type(key).__name__} key>")
    return "[" + ", ".join(sorted(labels)) + "]"


def _plain_str(value: Any) -> str:
    return str.__str__(value)


def _safe_repr(value: Any) -> str:
    try:
        return repr(value)
    except Exception:  # noqa: BLE001 - hostile repr must not mask errors
        return f"<{type(value).__name__}>"


def _bytes32(value: Any) -> bytes | None:
    """32 plain bytes or None; released/wrong-element views fail."""
    raw = ed25519._as_bytes(value)
    if raw is None or len(raw) != 32:
        return None
    return raw


def _require_str(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    # Plain text only: a str subclass can lie in __eq__/__hash__
    # and claim to be another actor or world while its signed
    # bytes name a different one.
    value = _plain_str(value)
    if not value.strip():
        raise ValueError(f"{name} must be nonempty")
    if value != value.strip():
        raise ValueError(f"{name} must not have surrounding whitespace")
    for char in value:
        if 0xD800 <= ord(char) <= 0xDFFF:
            raise ValueError(f"{name} must not contain lone surrogates")
        if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") or char in "\u2800\u3164\uffa0\u115f\u1160":
            raise ValueError(f"{name} must not contain control or format characters")
    if value != unicodedata.normalize("NFC", value):
        # Same identity policy as actors/transactions: a
        # decomposed actor_id displays as the composed registry
        # identity but compares unequal to it.
        raise ValueError(f"{name} must be in NFC normalized form")
    return value


def _is_canonical_signature(value: Any) -> bool:
    """Exactly 128 lowercase hex chars: the only spelling to_dict emits.

    bytes.fromhex ignores whitespace and accepts uppercase, so a
    spaced or uppercased signature verified as the same evidence
    under a different spelling. Canonical form only.
    """
    if not isinstance(value, str):
        return False
    plain = _plain_str(value)
    return len(plain) == 128 and all(char in _HEX for char in plain)


def _require_hash(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    lowered = _plain_str(value).lower()
    if len(lowered) != 64 or any(c not in _HEX for c in lowered):
        raise ValueError(f"{name} must be 64 hex characters")
    return lowered


def _validate_payload(payload: Any) -> dict[str, Any]:
    """Strict JSON only: string keys, finite numbers, no coercion.

    ``json.dumps`` stringifies int/bool/None keys, so {1: "a"} and
    {"1": "a"} used to produce identical signed bytes and one
    signature covered two different payloads. Tuples coerced to
    lists and NaN/Infinity emitted non-JSON tokens. All are
    rejected here, iteratively so deep payloads do not recurse.
    Returns an isolated deep copy.
    """
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dict")
    seen: set[int] = set()
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list)):
            if id(node) in seen:
                raise ValueError("payload must not contain cycles or shared nodes")
            seen.add(id(node))
        if isinstance(node, dict):
            # dict.items bypasses a subclass items() override.
            # Plain key text decides duplicates: a key subclass
            # with identity equality can hold two entries that
            # canonicalize to one signed key, dropping a value.
            plain_keys: set[str] = set()
            for key, value in dict.items(node):
                if not isinstance(key, str):
                    raise TypeError(
                        f"payload keys must be strings, got {type(key).__name__}"
                    )
                plain_key = _plain_str(key)
                if plain_key in plain_keys:
                    raise ValueError(f"payload has duplicate key {plain_key!r}")
                plain_keys.add(plain_key)
                if any(0xD800 <= ord(char) <= 0xDFFF for char in plain_key):
                    raise ValueError("payload key must not contain lone surrogates")
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(
                list.__getitem__(node, index) for index in range(list.__len__(node))
            )
        elif isinstance(node, bool) or node is None:
            pass
        elif isinstance(node, int):
            if int.__int__(node).bit_length() > 4096:
                raise ValueError("payload integer is too large to represent")
        elif isinstance(node, str):
            if any(0xD800 <= ord(char) <= 0xDFFF for char in _plain_str(node)):
                raise ValueError("payload string must not contain lone surrogates")
        elif isinstance(node, float):
            if not math.isfinite(float.__float__(node)):
                raise ValueError("payload numbers must be finite")
        else:
            raise TypeError(
                f"payload values must be JSON values, got {type(node).__name__}"
            )
    # Isolated copy built bottom-up, iteratively: a json round trip
    # recurses in C and deep payloads died with RecursionError.
    copies: dict[int, Any] = {}
    order: list[Any] = []
    stack = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list)):
            order.append(node)
            if isinstance(node, dict):
                stack.extend(value for _key, value in dict.items(node))
            else:
                stack.extend(
                    list.__getitem__(node, index) for index in range(list.__len__(node))
                )

    def plain(item: Any) -> Any:
        # Underlying values only: str()/int()/float() honor
        # subclass overrides, so a payload scalar could sign one
        # value and serialize another.
        if isinstance(item, bool) or item is None:
            return item
        if isinstance(item, str):
            return _plain_str(item)
        if isinstance(item, int):
            return int.__int__(item)
        if isinstance(item, float):
            return float.__float__(item)
        return copies[id(item)]

    for node in reversed(order):
        if isinstance(node, dict):
            copies[id(node)] = {
                _plain_str(key): plain(value) for key, value in dict.items(node)
            }
        else:
            copies[id(node)] = [
                plain(list.__getitem__(node, index))
                for index in range(list.__len__(node))
            ]
    return copies[id(payload)]


def _plain_container_copy(value: Any) -> Any:
    """Plain deep copy of a frozen container, for copy/pickle."""
    if isinstance(value, dict):
        return _validate_payload(value)
    return _validate_payload({"value": value})["value"]


class _FrozenDict(dict):
    """Dict that refuses mutation; equality and JSON behave as dict."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if getattr(self, "_sealed", False):
            raise TypeError("signed event payload is immutable")
        super().__init__(*args, **kwargs)
        object.__setattr__(self, "_sealed", True)

    def _refuse(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("signed event payload is immutable")

    __setitem__ = _refuse
    __ior__ = _refuse
    __delitem__ = _refuse
    clear = _refuse
    pop = _refuse
    popitem = _refuse
    setdefault = _refuse
    update = _refuse

    # Immutable, so hashable by canonical content; copy and
    # pickle rebuild through _freeze instead of mutating a
    # sealed container, which deepcopy/pickle otherwise try.
    def __eq__(self, other: object) -> bool:
        # Canonical-bytes equality, matching __hash__: dict.__eq__
        # conflated 1, True, and 1.0 while the hash distinguished
        # them, so equal payloads coexisted in a set.
        if not isinstance(other, dict):
            return NotImplemented
        try:
            return _json_bytes(self) == _json_bytes(other)
        except (TypeError, ValueError, RecursionError):
            return False

    def __ne__(self, other: object) -> bool:
        # dict/list __ne__ is a separate slot that would keep
        # using the conflating C comparison.
        eq = self.__eq__(other)
        return NotImplemented if eq is NotImplemented else not eq

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(_json_bytes(self))

    def __copy__(self) -> _FrozenDict:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> _FrozenDict:
        return _freeze(_plain_container_copy(self))

    def __reduce_ex__(  # type: ignore[override]
        self, protocol: int
    ) -> tuple[Any, tuple[Any]]:
        return (_freeze, (_plain_container_copy(self),))


class _FrozenList(list):
    """List that refuses mutation; equality and JSON behave as list."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if getattr(self, "_sealed", False):
            raise TypeError("signed event payload is immutable")
        super().__init__(*args, **kwargs)
        object.__setattr__(self, "_sealed", True)

    def _refuse(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("signed event payload is immutable")

    __setitem__ = _refuse
    __delitem__ = _refuse
    __iadd__ = _refuse
    __imul__ = _refuse
    append = _refuse
    clear = _refuse
    extend = _refuse
    insert = _refuse
    pop = _refuse
    remove = _refuse
    reverse = _refuse
    sort = _refuse

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, list):
            return NotImplemented
        try:
            return _json_bytes(self) == _json_bytes(other)
        except (TypeError, ValueError, RecursionError):
            return False

    def __ne__(self, other: object) -> bool:
        # dict/list __ne__ is a separate slot that would keep
        # using the conflating C comparison.
        eq = self.__eq__(other)
        return NotImplemented if eq is NotImplemented else not eq

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(_json_bytes(self))

    def __copy__(self) -> _FrozenList:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> _FrozenList:
        return _freeze(_plain_container_copy(self))

    def __reduce_ex__(  # type: ignore[override]
        self, protocol: int
    ) -> tuple[Any, tuple[Any]]:
        return (_freeze, (_plain_container_copy(self),))


def _freeze(value: Any) -> Any:
    """Deep-freeze iteratively so deep payloads do not recurse."""
    if not isinstance(value, (dict, list)):
        return value
    order: list[Any] = []
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list)):
            order.append(node)
            if isinstance(node, dict):
                stack.extend(value for _key, value in dict.items(node))
            else:
                stack.extend(
                    list.__getitem__(node, index) for index in range(list.__len__(node))
                )
    frozen: dict[int, Any] = {}
    for node in reversed(order):
        built: Any
        if isinstance(node, dict):
            built = _FrozenDict.__new__(_FrozenDict)
            dict.__init__(built)
            for key, item in dict.items(node):
                dict.__setitem__(built, _plain_str(key), frozen.get(id(item), item))
        else:
            built = _FrozenList.__new__(_FrozenList)
            list.__init__(built)
            for index in range(list.__len__(node)):
                item = list.__getitem__(node, index)
                list.append(built, frozen.get(id(item), item))
        object.__setattr__(built, "_sealed", True)
        frozen[id(node)] = built
    return frozen[id(value)]


def _json_bytes(value: Any) -> bytes:
    """Canonical JSON bytes, built iteratively.

    Byte-identical to ``json.dumps(value, sort_keys=True,
    separators=(",", ":"), ensure_ascii=False, allow_nan=False)``
    for strict-JSON values, without recursing on deep payloads.
    """
    parts: list[str] = []
    stack: list[tuple[str, Any]] = [("value", value)]
    while stack:
        kind, node = stack.pop()
        if kind == "text":
            parts.append(node)
        elif isinstance(node, dict):
            items = sorted((_plain_str(key), value) for key, value in dict.items(node))
            stack.append(("text", "}"))
            for index in range(len(items) - 1, -1, -1):
                key, item = items[index]
                if index < len(items) - 1:
                    stack.append(("text", ","))
                stack.append(("value", item))
                stack.append(("text", json.dumps(key, ensure_ascii=False) + ":"))
            stack.append(("text", "{"))
        elif isinstance(node, list):
            stack.append(("text", "]"))
            for index in range(list.__len__(node) - 1, -1, -1):
                if index < list.__len__(node) - 1:
                    stack.append(("text", ","))
                stack.append(("value", list.__getitem__(node, index)))
            stack.append(("text", "["))
        else:
            if isinstance(node, str):
                node = _plain_str(node)
            elif isinstance(node, bool) or node is None:
                pass
            elif isinstance(node, int):
                node = int.__int__(node)
            elif isinstance(node, float):
                node = float.__float__(node)
            parts.append(json.dumps(node, ensure_ascii=False, allow_nan=False))
    return "".join(parts).encode("utf-8")


def _canonical_bytes(
    actor_id: str,
    event_type: str,
    payload: dict[str, Any],
    prev_hash: str,
    timestamp: str,
    world_id: str | None = None,
) -> bytes:
    body: dict[str, Any] = {
        "domain": _DOMAIN if world_id is None else _DOMAIN_V2,
        "actor_id": actor_id,
        "event_type": event_type,
        "payload": payload,
        "prev_hash": prev_hash,
        "timestamp": timestamp,
    }
    if world_id is not None:
        body["world_id"] = world_id
    return _json_bytes(body)


@dataclass(frozen=True, eq=False)
class SignedEvent:
    actor_id: str
    event_type: str
    payload: dict[str, Any]
    prev_hash: str
    timestamp: str
    signature_hex: str
    # Identity of the world this event was signed for, covered by
    # the signature. None is a legacy unbound event: it verifies
    # as before, but fails any explicit expected_world_id pin and
    # must not be treated as belonging to a particular world.
    world_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor_id", _require_str("actor_id", self.actor_id))
        object.__setattr__(
            self, "event_type", _require_str("event_type", self.event_type)
        )
        object.__setattr__(self, "payload", _freeze(_validate_payload(self.payload)))
        object.__setattr__(
            self, "prev_hash", _require_hash("prev_hash", self.prev_hash)
        )
        object.__setattr__(self, "timestamp", _require_str("timestamp", self.timestamp))
        signature = self.signature_hex
        if not isinstance(signature, str):
            raise TypeError("signature_hex must be a string")
        # Signature shape is deliberately not rejected here: a
        # garbage signature is evidence that must verify False,
        # not a construction error (established contract). It is
        # stored exactly as given, never lowercased: canonical
        # lowercase hex is the only spelling that verifies, in
        # the constructor, from_dict, and rotation certificates
        # alike. Uppercase or spaced spellings verify False here
        # and raise in from_dict.
        object.__setattr__(self, "signature_hex", _plain_str(signature))
        if self.world_id is not None:
            object.__setattr__(
                self, "world_id", _require_str("world_id", self.world_id)
            )
        # Cache canonical identity once: __eq__/__hash__ rebuilt it
        # per call, O(payload) per set/dict operation. The
        # fingerprint (scalar fields + payload identity; payload
        # is deep-frozen) invalidates the cache if a field is
        # mutated after construction.
        object.__setattr__(
            self,
            "_identity_cache",
            (
                _canonical_bytes(
                    self.actor_id,
                    self.event_type,
                    self.payload,
                    self.prev_hash,
                    self.timestamp,
                    self.world_id,
                ),
                self.signature_hex,
            ),
        )
        object.__setattr__(self, "_identity_fingerprint", self._fingerprint())

    def _fingerprint(self) -> tuple:
        fields = vars(self)
        return (
            fields.get("actor_id"),
            fields.get("event_type"),
            id(fields.get("payload")),
            fields.get("prev_hash"),
            fields.get("timestamp"),
            fields.get("world_id"),
            fields.get("signature_hex"),
        )

    def _identity(self) -> tuple[bytes, str] | None:
        """Canonical signed bytes plus signature, or None if the
        stored fields no longer form a valid event."""
        cache = vars(self).get("_identity_cache")
        if cache is not None and vars(self).get(
            "_identity_fingerprint"
        ) == self._fingerprint():
            return cache
        return self._compute_identity()

    def _compute_identity(self) -> tuple[bytes, str] | None:
        plain = _plain_event(self)
        if plain is None:
            return None
        fields = vars(plain)
        return (
            _canonical_bytes(
                fields["actor_id"],
                fields["event_type"],
                fields["payload"],
                fields["prev_hash"],
                fields["timestamp"],
                fields["world_id"],
            ),
            fields["signature_hex"],
        )

    def __eq__(self, other: object) -> bool:
        # Canonical-bytes equality: dataclass field equality
        # conflated payload 1, True, and 1.0 (Python ==) while
        # the hash distinguished them, so equal events could
        # coexist in a set. The signed bytes keep them distinct.
        if not isinstance(other, SignedEvent):
            return NotImplemented
        mine = self._identity()
        return mine is not None and mine == other._identity()

    def __hash__(self) -> int:
        identity = self._identity()
        if identity is None:
            return object.__hash__(self)
        return hash(identity)

    @property
    def event_hash(self) -> str:
        # Stored fields, never subclass properties: a property
        # claiming another actor made to_dict and event_hash
        # disagree with what verify_event actually checked.
        plain = _plain_event(self)
        if plain is None:
            raise ValueError("signed event record is malformed")
        fields = vars(plain)
        digest = hashlib.sha256(
            _canonical_bytes(
                fields["actor_id"],
                fields["event_type"],
                fields["payload"],
                fields["prev_hash"],
                fields["timestamp"],
                fields["world_id"],
            )
        )
        return digest.hexdigest()

    def to_dict(self) -> dict[str, Any]:
        plain = _plain_event(self)
        if plain is None:
            raise ValueError("signed event record is malformed")
        fields = vars(plain)
        record: dict[str, Any] = {
            "actor_id": fields["actor_id"],
            "event_type": fields["event_type"],
            "payload": _validate_payload(fields["payload"]),
            "prev_hash": fields["prev_hash"],
            "timestamp": fields["timestamp"],
            "signature_hex": fields["signature_hex"],
            "event_hash": plain.event_hash,
        }
        if fields["world_id"] is not None:
            record["world_id"] = fields["world_id"]
        return record

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SignedEvent:
        if not isinstance(data, dict):
            raise TypeError("signed event record must be a dict")
        data = dict(dict.items(data))
        required = (
            "actor_id",
            "event_type",
            "payload",
            "prev_hash",
            "timestamp",
            "signature_hex",
        )
        missing = [key for key in required if key not in data]
        if missing:
            raise ValueError(f"signed event record missing {missing}")
        unknown = set(data) - set(required) - {"event_hash", "world_id"}
        if unknown:
            # Unknown fields are not covered by the signature or
            # the event hash; loading them silently lets a record
            # carry smuggled claims beside verified evidence.
            raise ValueError(
                f"signed event record has unknown keys {_unknown_keys_text(unknown)}"
            )
        signature = data["signature_hex"]
        if isinstance(signature, str) and (
            any(char.isspace() for char in _plain_str(signature))
            or _plain_str(signature) != _plain_str(signature).lower()
        ):
            raise ValueError("signed event signature_hex is not in canonical form")
        event = cls(
            actor_id=data["actor_id"],
            event_type=data["event_type"],
            payload=data["payload"],
            prev_hash=data["prev_hash"],
            timestamp=data["timestamp"],
            signature_hex=data["signature_hex"],
            world_id=data.get("world_id"),
        )
        claimed = data.get("event_hash")
        if claimed is not None:
            # prev_hash accepts uppercase and normalizes; the
            # claimed hash spelling gets the same treatment
            # instead of failing as a content mismatch.
            try:
                claimed = _require_hash("event_hash", claimed)
            except (TypeError, ValueError):
                raise ValueError(
                    "signed event hash does not match its contents"
                ) from None
            if claimed != event.event_hash:
                raise ValueError("signed event hash does not match its contents")
        return event


def sign_event(
    *,
    actor_id: str,
    secret_key: bytes,
    event_type: str,
    payload: dict[str, Any],
    prev_hash: str,
    timestamp: str,
    world_id: str | None = None,
) -> SignedEvent:
    raw_secret = _bytes32(secret_key)
    if raw_secret is None:
        raise ValueError("secret_key must be 32 bytes")
    secret_key = raw_secret
    # Normalize before signing: SignedEvent lowercases prev_hash,
    # so signing the raw uppercase form produced an event that
    # could never verify.
    actor_id = _require_str("actor_id", actor_id)
    event_type = _require_str("event_type", event_type)
    timestamp = _require_str("timestamp", timestamp)
    prev_hash = _require_hash("prev_hash", prev_hash)
    payload = _validate_payload(payload)
    if world_id is not None:
        world_id = _require_str("world_id", world_id)
    message = _canonical_bytes(
        actor_id, event_type, payload, prev_hash, timestamp, world_id
    )
    public_key = ed25519.publickey(secret_key)
    signature = ed25519.signature(message, secret_key, public_key)
    return SignedEvent(
        actor_id=actor_id,
        event_type=event_type,
        payload=payload,
        prev_hash=prev_hash,
        timestamp=timestamp,
        signature_hex=signature.hex(),
        world_id=world_id,
    )


def _plain_event(event: Any) -> SignedEvent | None:
    """Rebuild a plain SignedEvent from stored fields."""
    if not isinstance(event, SignedEvent):
        return None
    fields = vars(event)
    try:
        return SignedEvent(
            actor_id=cast(str, fields.get("actor_id")),
            event_type=cast(str, fields.get("event_type")),
            payload=cast(dict[str, Any], fields.get("payload")),
            prev_hash=cast(str, fields.get("prev_hash")),
            timestamp=cast(str, fields.get("timestamp")),
            signature_hex=cast(str, fields.get("signature_hex")),
            world_id=fields.get("world_id"),
        )
    except (TypeError, ValueError):
        return None


def verify_event(event: SignedEvent, public_key: bytes) -> bool:
    plain_event = _plain_event(event)
    if plain_event is None:
        return False
    event = plain_event
    raw_public = _bytes32(public_key)
    if raw_public is None:
        return False
    public_key = raw_public
    if not _is_canonical_signature(event.signature_hex):
        return False
    try:
        signature = bytes.fromhex(event.signature_hex)
        message = _canonical_bytes(
            event.actor_id,
            event.event_type,
            event.payload,
            event.prev_hash,
            event.timestamp,
            event.world_id,
        )
    except (TypeError, ValueError):
        return False
    return ed25519.checkvalid(signature, message, public_key)


class _FrozenFailures(list):
    """A list that refuses mutation, preserving list equality.

    ChainReport is frozen and requires ok == (not failures), but
    the stored list stayed mutable, so appending a failure to an
    ok report broke the invariant the constructor enforced.
    """

    def _blocked(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("chain report failures are immutable")

    append = extend = insert = remove = pop = clear = sort = reverse = _blocked
    __setitem__ = __delitem__ = __iadd__ = __imul__ = _blocked


@dataclass(frozen=True)
class ChainReport:
    ok: bool
    checked: int
    failures: list[str]

    def __post_init__(self) -> None:
        # A report claiming ok beside recorded failures, or one
        # aliasing a caller list that later grows, misstates the
        # verification verdict. Snapshot and require consistency.
        if not isinstance(self.ok, bool):
            raise TypeError("chain report ok must be a bool")
        if (
            isinstance(self.checked, bool)
            or not isinstance(self.checked, int)
            or int.__int__(self.checked) < 0
        ):
            raise ValueError("chain report checked must be a nonnegative integer")
        if isinstance(self.failures, list):
            failures = [
                list.__getitem__(self.failures, i)
                for i in range(list.__len__(self.failures))
            ]
        elif isinstance(self.failures, tuple):
            failures = [
                tuple.__getitem__(self.failures, i)
                for i in range(tuple.__len__(self.failures))
            ]
        else:
            raise TypeError("chain report failures must be a list of strings")
        if not all(isinstance(failure, str) for failure in failures):
            raise TypeError("chain report failures must be a list of strings")
        failures = [_plain_str(failure) for failure in failures]
        if self.ok != (not failures):
            raise ValueError("chain report ok must match its failures")
        object.__setattr__(self, "checked", int.__int__(self.checked))
        object.__setattr__(self, "failures", _FrozenFailures(failures))


def verify_chain(
    events: Iterable[SignedEvent],
    registry: ActorRegistry,
    *,
    expected_tip: str | None = None,
    expected_length: int | None = None,
    expected_world_id: str | None = None,
) -> ChainReport:
    """Verify linkage, attribution, and revocation for a full chain.

    Events signed with a retired (previous) key verify, so key
    rotation does not invalidate history; revoked actors still
    fail every event. A chain alone cannot prove it was not
    truncated: pass ``expected_tip`` (the last event hash, or the
    genesis hash for an empty chain) and/or ``expected_length``
    from a trusted record to detect a cut tail.

    Pass ``expected_world_id`` (the ``World.world_id`` the log is
    claimed to belong to) to reject cross-world replay: events
    bound to a different world, and legacy unbound events, fail.
    Without the pin, verification is signature-and-linkage only
    and a log from another world with the same registry verifies;
    that legacy behavior is explicit, not a world-membership proof.
    """
    if isinstance(events, (str, bytes, dict)) or events is None:
        return ChainReport(ok=False, checked=0, failures=["malformed events container"])
    try:
        # Stored contents for list/tuple: a list subclass whose
        # __iter__ yields events it does not hold verified a
        # chain that was never presented as stored.
        if isinstance(events, list):
            events = [list.__getitem__(events, i) for i in range(list.__len__(events))]
        elif isinstance(events, tuple):
            events = [
                tuple.__getitem__(events, i) for i in range(tuple.__len__(events))
            ]
        else:
            events = list(events)
    except Exception:  # noqa: BLE001 - a hostile iterable fails closed
        return ChainReport(ok=False, checked=0, failures=["malformed events container"])
    failures: list[str] = []
    if not isinstance(registry, ActorRegistry):
        failures.append("malformed registry: not an ActorRegistry")
    else:
        try:
            registry = _plain_registry(registry)
        except Exception:  # noqa: BLE001 - verifier fails closed
            failures.append("malformed registry: not an ActorRegistry")
            # Unbind the broken registry: leaving it in place
            # crashed on registry.get() per event below.
            registry = None  # type: ignore[assignment]
    # Pins come from a trusted record; a malformed pin must fail
    # closed as a verification failure, never crash the verifier
    # or pass through == coercion (True == 1, 1.0 == 1).
    if isinstance(expected_length, int) and not isinstance(expected_length, bool):
        expected_length = int.__int__(expected_length)
    if expected_length is not None and (
        isinstance(expected_length, bool)
        or not isinstance(expected_length, int)
        or expected_length < 0
    ):
        failures.append(
            f"expected_length pin is malformed: {_safe_repr(expected_length)}"
        )
        expected_length = None
    if expected_tip is not None:
        try:
            expected_tip = _require_hash("expected_tip", expected_tip)
        except (TypeError, ValueError):
            failures.append(
                f"expected_tip pin is malformed: {_safe_repr(expected_tip)}"
            )
            expected_tip = None
    if expected_world_id is not None:
        try:
            expected_world_id = _require_str("expected_world_id", expected_world_id)
        except (TypeError, ValueError):
            failures.append(
                f"expected_world_id pin is malformed: {_safe_repr(expected_world_id)}"
            )
            expected_world_id = None
    # Last key that verified per actor, tried first next time:
    # without it, every historical event pays a failed verification
    # against the current key before reaching its retired key.
    last_good_key: dict[str, str] = {}
    # Rotation point: once an event verifies under the actor's
    # current key, a later event under a retired key is a failure.
    # Retired-key events before any current-key event are history
    # and still verify.
    seen_current_key: set[str] = set()
    # Highest key epoch seen per actor. Epochs run oldest retired
    # key first to the current key last; any step backwards is a
    # retired key used after its successor.
    max_epoch: dict[str, int] = {}
    if expected_length is not None and len(events) != expected_length:
        failures.append(
            f"chain length {len(events)} does not match expected {expected_length}"
        )
    expected_prev: str | None = GENESIS_PREV_HASH
    for index, raw_event in enumerate(events):
        event = _plain_event(raw_event)
        if event is None:
            failures.append(f"event {index}: malformed event record")
            expected_prev = None
            continue
        label = f"event {index} ({event.actor_id}/{event.event_type})"
        if expected_prev is None:
            failures.append(
                f"{label}: prev_hash linkage cannot be verified after a malformed event"
            )
        elif event.prev_hash != expected_prev:
            failures.append(f"{label}: prev_hash does not link to previous event")
        if expected_world_id is not None and event.world_id != expected_world_id:
            if event.world_id is None:
                failures.append(
                    f"{label}: event is not bound to a world "
                    "(legacy unbound event fails the world pin)"
                )
            else:
                failures.append(
                    f"{label}: event is bound to a different world (cross-world replay)"
                )
        actor = (
            registry.get(event.actor_id)
            if isinstance(registry, ActorRegistry)
            else None
        )
        if actor is None:
            failures.append(f"{label}: actor is not registered")
        elif actor.revoked:
            failures.append(f"{label}: actor is revoked")
        elif actor.public_key_hex is None:
            # Previous-only records have no current key: append_event
            # refuses them, so their events must not verify forever
            # under a retired key with no rotation successor.
            failures.append(
                f"{label}: actor has no registered public key (no current key)"
            )
        else:
            keys = list(actor.all_public_key_hexes)
            cached = last_good_key.get(event.actor_id)
            if cached in keys:
                keys.remove(cached)
                keys.insert(0, cached)
            verified_with = next(
                (key for key in keys if verify_event(event, bytes.fromhex(key))),
                None,
            )
            if verified_with is None:
                failures.append(f"{label}: signature does not verify")
            else:
                last_good_key[event.actor_id] = verified_with
                chronological = list(actor.previous_public_key_hexes)
                if actor.public_key_hex is not None:
                    chronological.append(actor.public_key_hex)
                epoch = chronological.index(verified_with)
                if epoch < max_epoch.get(event.actor_id, -1):
                    failures.append(
                        f"{label}: retired key used after a newer key; "
                        "rotation point already passed"
                    )
                max_epoch[event.actor_id] = max(
                    epoch, max_epoch.get(event.actor_id, -1)
                )
                if verified_with == actor.public_key_hex:
                    seen_current_key.add(event.actor_id)
        expected_prev = event.event_hash
    if expected_tip is not None and expected_prev != expected_tip:
        failures.append("chain tip does not match the expected tip (truncated?)")
    return ChainReport(ok=not failures, checked=len(events), failures=failures)


_ROTATION_DOMAIN = "world.key_rotation.v1"


def _rotation_bytes(
    actor_id: str, old_public_key_hex: str, new_public_key_hex: str, timestamp: str
) -> bytes:
    body = {
        "domain": _ROTATION_DOMAIN,
        "actor_id": actor_id,
        "old_public_key_hex": old_public_key_hex,
        "new_public_key_hex": new_public_key_hex,
        "timestamp": timestamp,
    }
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def make_rotation_certificate(
    *,
    actor_id: str,
    old_secret_key: bytes,
    new_public_key_hex: str,
    timestamp: str,
) -> dict[str, Any]:
    """Certificate, signed by the old key, authorizing a key rotation.

    Proves the old key holder endorsed the new key. It does not
    prove the old key was not already stolen; that is exactly the
    case revocation exists for.
    """
    actor_id = _require_str("actor_id", actor_id)
    timestamp = _require_str("timestamp", timestamp)
    raw_old_secret = _bytes32(old_secret_key)
    if raw_old_secret is None:
        raise ValueError("old_secret_key must be 32 bytes")
    old_secret_key = raw_old_secret
    if not isinstance(new_public_key_hex, str):
        raise TypeError("new_public_key_hex must be a string")
    new_public_key_hex = _plain_str(new_public_key_hex)
    if any(c.isspace() for c in new_public_key_hex):
        raise ValueError("new_public_key_hex must not contain whitespace")
    if new_public_key_hex != new_public_key_hex.lower():
        # Canonical lowercase hex, matching the signature field:
        # one key must not have two spellings in a certificate.
        raise ValueError("new_public_key_hex is not in canonical form")
    new_key = bytes.fromhex(new_public_key_hex).hex()
    if len(bytes.fromhex(new_key)) != 32:
        raise ValueError("new_public_key_hex must encode 32 bytes")
    if not ed25519.is_valid_public_key(bytes.fromhex(new_key)):
        raise ValueError("new_public_key_hex is not a valid Ed25519 public key")
    old_public = ed25519.publickey(old_secret_key)
    if new_key == old_public.hex():
        raise ValueError("new key is the old key; that is not a rotation")
    message = _rotation_bytes(actor_id, old_public.hex(), new_key, timestamp)
    signature = ed25519.signature(message, old_secret_key, old_public)
    return {
        "actor_id": actor_id,
        "old_public_key_hex": old_public.hex(),
        "new_public_key_hex": new_key,
        "timestamp": timestamp,
        "signature_hex": signature.hex(),
    }


def verify_rotation_certificate(
    certificate: Any,
    expected_old_public_key_hex: str,
    *,
    expected_actor_id: str | None = None,
) -> bool:
    """Check a rotation certificate against the expected old key.

    Field shapes are validated before the signature is trusted: a
    correctly signed certificate naming actor 123 or a non-hex new
    key used to verify True and crash or misattribute downstream.
    Pass ``expected_actor_id`` to bind the certificate to the actor
    it is presented for. This does not check registry state: a
    certificate for a since-revoked actor still verifies as a
    signature, and callers must check revocation separately.
    """
    try:
        if not isinstance(certificate, dict):
            return False
        certificate = dict(dict.items(certificate))
        if set(certificate) != {
            "actor_id",
            "old_public_key_hex",
            "new_public_key_hex",
            "timestamp",
            "signature_hex",
        }:
            return False
        actor_id = _require_str("actor_id", certificate["actor_id"])
        timestamp = _require_str("timestamp", certificate["timestamp"])
        if expected_actor_id is not None and (
            not isinstance(expected_actor_id, str)
            or actor_id != _plain_str(expected_actor_id)
        ):
            return False
        if not isinstance(expected_old_public_key_hex, str):
            return False
        expected_old_public_key_hex = _plain_str(expected_old_public_key_hex)
        if any(char.isspace() for char in expected_old_public_key_hex) or (
            expected_old_public_key_hex != expected_old_public_key_hex.lower()
        ):
            # Canonical lowercase hex for the expected key too,
            # matching every certificate field.
            return False
        old_key = bytes.fromhex(expected_old_public_key_hex)
        if len(old_key) != 32:
            return False
        old_field = certificate["old_public_key_hex"]
        if not isinstance(old_field, str) or _plain_str(old_field) != old_key.hex():
            return False
        new_key_raw = certificate["new_public_key_hex"]
        if not isinstance(new_key_raw, str):
            return False
        new_key_raw = _plain_str(new_key_raw)
        if any(c.isspace() for c in new_key_raw):
            return False
        # Canonical lowercase hex for both key fields, matching
        # the signature field. The old field is already pinned by
        # comparison with old_key.hex() above; the new field was
        # silently normalized, so an uppercase spelling verified.
        if new_key_raw != new_key_raw.lower():
            return False
        new_key = bytes.fromhex(new_key_raw).hex()
        if len(bytes.fromhex(new_key)) != 32 or new_key == old_key.hex():
            return False
        if not ed25519.is_valid_public_key(bytes.fromhex(new_key)):
            return False
        signature_raw = certificate["signature_hex"]
        if not _is_canonical_signature(signature_raw):
            return False
        signature = bytes.fromhex(signature_raw)
        if len(signature) != 64:
            return False
        message = _rotation_bytes(actor_id, old_key.hex(), new_key, timestamp)
    except (KeyError, TypeError, ValueError):
        return False
    return ed25519.checkvalid(signature, message, old_key)


EVENTS_KEY = "signed_events"


def load_events(world: Any) -> list[SignedEvent]:
    """Load the persisted signed-event log from WORLD state."""
    raw = world.state().get(EVENTS_KEY, [])
    if not isinstance(raw, list):
        raise TypeError(f"document key {EVENTS_KEY!r} is not a list")
    entries = [list.__getitem__(raw, i) for i in range(list.__len__(raw))]
    return [SignedEvent.from_dict(entry) for entry in entries]


_VERIFIED_PREFIX_ATTR = "_signed_events_verified_prefix"
# Per-process key authenticating the verified-prefix cache. The
# fingerprint is computable from public records, so an unsigned
# cache planted on the world handle could claim a corrupt prefix
# was verified and append would extend it without checking a
# single signature. Only caches this process stored, MACed with
# a key nobody else holds, are trusted.
_CACHE_MAC_KEY = secrets.token_bytes(32)


def _cache_mac(
    length: int,
    fingerprint: str,
    tip_hash: str,
    epochs: tuple[tuple[str, int], ...],
) -> str:
    body = _json_bytes(
        {
            "length": length,
            "fingerprint": fingerprint,
            "tip_hash": tip_hash,
            "epochs": [list(pair) for pair in epochs],
        }
    )
    return hmac.new(_CACHE_MAC_KEY, body, hashlib.sha256).hexdigest()


def _prefix_fingerprint(
    raw_prefix: list[Any], raw_registry: Any, world_id: str | None
) -> str | None:
    """Hash binding the exact records, registry, and world id.

    World id is part of the fingerprint: a handle repointed at
    another world must not reuse a prefix verified under the old
    identity and skip the foreign-log check.

    The tip event hash alone cannot key a verification cache: it
    does not cover signature fields, so a tampered historical
    signature leaves tip and length unchanged. Hashing the exact
    stored records plus the registry they were verified against
    means any change to either invalidates the cache and forces
    full re-verification. Returns None for records that cannot be
    canonicalized, which also forces the full path (where the
    malformed record raises its clean error).
    """
    try:
        body = _json_bytes(
            {"events": raw_prefix, "registry": raw_registry, "world_id": world_id}
        )
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(body).hexdigest()


def _cached_prefix(
    world: Any,
) -> tuple[int, str, str, tuple[tuple[str, int], ...]] | None:
    """Cached prefix plus per-actor max key epoch in that prefix.

    The epoch state must ride along: suffix validation needs to
    know the prefix already reached a newer key, or a retired-key
    event planted past the cache would look like history.
    """
    cached = getattr(world, _VERIFIED_PREFIX_ATTR, None)
    if (
        isinstance(cached, tuple)
        and len(cached) == 5
        and isinstance(cached[0], int)
        and not isinstance(cached[0], bool)
        and cached[0] >= 0
        and isinstance(cached[1], str)
        and isinstance(cached[2], str)
        and isinstance(cached[3], tuple)
        and all(
            isinstance(pair, tuple)
            and len(pair) == 2
            and isinstance(pair[0], str)
            and isinstance(pair[1], int)
            and not isinstance(pair[1], bool)
            and pair[1] >= 0
            for pair in cached[3]
        )
        and isinstance(cached[4], str)
    ):
        length = int.__int__(cached[0])
        fingerprint = _plain_str(cached[1])
        tip_hash = _plain_str(cached[2])
        epochs = tuple(
            (_plain_str(actor), int.__int__(epoch)) for actor, epoch in cached[3]
        )
        if not hmac.compare_digest(
            _plain_str(cached[4]),
            _cache_mac(length, fingerprint, tip_hash, epochs),
        ):
            return None
        return (length, fingerprint, tip_hash, epochs)
    return None


def _store_cached_prefix(
    world: Any,
    length: int,
    fingerprint: str | None,
    tip_hash: str,
    epochs: dict[str, int],
) -> None:
    try:
        epoch_tuple = tuple(sorted(epochs.items()))
        setattr(
            world,
            _VERIFIED_PREFIX_ATTR,
            (
                length,
                fingerprint,
                tip_hash,
                epoch_tuple,
                _cache_mac(length, fingerprint, tip_hash, epoch_tuple),
            )
            if fingerprint is not None
            else None,
        )
    except (AttributeError, TypeError):
        # A world-like object that refuses attributes simply
        # re-verifies in full on every append, as before.
        return


def append_event(
    world: Any,
    *,
    actor_id: str,
    secret_key: bytes,
    event_type: str,
    payload: dict[str, Any],
    timestamp: str,
) -> SignedEvent:
    """Sign and append one event to the persisted log.

    The previous hash is read from the current log tip inside the
    same optimistic-concurrency write, so concurrent appends retry
    against the new tip instead of forking the chain silently.

    When a registry is persisted in the same document, the event
    is validated against it before anything is written: the actor
    must be registered, not revoked, and the secret key must match
    the actor's CURRENT public key. Appending an event that can
    never verify would permanently break the chain, so it is
    refused instead. With no persisted registry the legacy
    behavior is kept (append unchecked) because existing callers
    persist events before any registry exists; such events verify
    only once a registry naming the actor is saved.

    Existing-log validation uses a per-instance verified-prefix
    cache: the first append through a World instance verifies
    every existing signature, and later appends re-verify only
    records past the cached prefix. The cache is keyed by a hash
    of the exact stored records and registry, so tampering with
    any historical record (including a signature, which the tip
    hash does not cover) or changing the registry invalidates it
    and forces full re-verification before anything is appended.
    Hashing the prefix and rewriting the document snapshot stay
    linear in log size per append; signature verification no
    longer is. verify_chain always verifies in full.
    """
    from .core import ConflictError

    # Validate before the registry lookup: an unhashable actor
    # id leaked a raw TypeError from dict.get there.
    actor_id = _require_str("actor_id", actor_id)
    # Snapshot the secret once: validation checked one snapshot
    # and sign_event re-read the caller's object, so a mutable
    # bytearray overwritten mid-verification (or a bytes subclass
    # whose __bytes__ flips) signed with an unvalidated key and
    # permanently broke the log append claims to protect.
    raw_secret = ed25519._as_bytes(secret_key)
    if raw_secret is None or len(raw_secret) != 32:
        raise ValueError("secret_key must be 32 bytes")
    # Bind the new event to this world when the handle carries an
    # identity (World.world_id). Duck-typed handles without one
    # keep the legacy unbound behavior.
    raw_world_id = getattr(world, "world_id", None)
    world_id = (
        _require_str("world_id", raw_world_id) if raw_world_id is not None else None
    )
    last_error: ConflictError | None = None
    for _ in range(8):
        doc, version = world.read()
        raw = doc.get(EVENTS_KEY, [])
        if not isinstance(raw, list):
            raise TypeError(f"document key {EVENTS_KEY!r} is not a list")
        raw = [list.__getitem__(raw, i) for i in range(list.__len__(raw))]
        raw_registry = doc.get(REGISTRY_KEY)
        actor_record = None
        if raw_registry is not None:
            registry = ActorRegistry.from_dict(raw_registry)
            actor_record = registry.get(actor_id)
            if actor_record is None:
                raise PermissionDenied(
                    f"actor {actor_id!r} is not registered; event refused"
                )
            if actor_record.revoked:
                raise PermissionDenied(f"actor {actor_id!r} is revoked; event refused")
            # Appending is a write: a VIEWER (or zero-role) actor
            # must not mint signed events, however valid the key.
            registry.require(actor_id, Permission.PROPOSE)
            if actor_record.public_key_hex is None or (
                ed25519.publickey(raw_secret).hex() != actor_record.public_key_hex
            ):
                raise ValueError(
                    f"secret key does not match the current public key "
                    f"of actor {actor_id!r}; event refused"
                )
        # Validate the whole existing log, not just its tip:
        # appending onto a corrupt or unlinked log would extend a
        # chain that can never verify and bury the corruption.
        # Linkage alone is not enough: a tampered payload with a
        # recomputed hash links perfectly and only the signature
        # exposes it, so existing signatures are verified too
        # whenever a registry names the keys. Revocation is not
        # re-litigated here; a revoked actor's historical events
        # with valid signatures do not freeze the log for others.
        prev_hash = GENESIS_PREV_HASH
        start_index = 0
        max_epoch: dict[str, int] = {}
        cached = _cached_prefix(world)
        if cached is not None and len(raw) >= cached[0]:
            fingerprint = _prefix_fingerprint(raw[: cached[0]], raw_registry, world_id)
            if fingerprint is not None and fingerprint == cached[1]:
                start_index = cached[0]
                prev_hash = cached[2]
                max_epoch = dict(cached[3])
        for index in range(start_index, len(raw)):
            entry = raw[index]
            try:
                existing = SignedEvent.from_dict(entry)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"signed event log is corrupt at index {index}: {exc}"
                ) from exc
            if existing.prev_hash != prev_hash:
                raise ValueError(
                    f"signed event log is corrupt at index {index}: "
                    "prev_hash does not link to the previous event"
                )
            if (
                existing.world_id is not None
                and world_id is not None
                and existing.world_id != world_id
            ):
                # A bound log from another world planted here:
                # extending it would launder foreign evidence into
                # this world's chain. Legacy unbound events are
                # allowed (pre-binding history); the new event is
                # bound, and a world pin still flags the prefix.
                raise ValueError(
                    f"signed event log is foreign at index {index}: "
                    "event is bound to a different world; refusing "
                    "to extend a cross-world replay"
                )
            if not _is_canonical_signature(existing.signature_hex):
                raise ValueError(
                    f"signed event log is corrupt at index {index}: "
                    "signature is not in canonical form"
                )
            if raw_registry is not None:
                existing_actor = registry.get(existing.actor_id)
                if existing_actor is None:
                    raise ValueError(
                        f"signed event log is corrupt at index {index}: "
                        "signature does not verify for its actor"
                    )
                if existing_actor.public_key_hex is None:
                    # Previous-only signer: verify_chain rejects
                    # its events, so append must not extend them.
                    raise ValueError(
                        f"signed event log is corrupt at index {index}: "
                        "actor has no current key"
                    )
                chronological = list(existing_actor.previous_public_key_hexes)
                chronological.append(existing_actor.public_key_hex)
                verified_with = next(
                    (
                        key
                        for key in chronological
                        if verify_event(existing, bytes.fromhex(key))
                    ),
                    None,
                )
                if verified_with is None:
                    raise ValueError(
                        f"signed event log is corrupt at index {index}: "
                        "signature does not verify for its actor"
                    )
                epoch = chronological.index(verified_with)
                if epoch < max_epoch.get(existing.actor_id, -1):
                    raise ValueError(
                        f"signed event log is corrupt at index {index}: "
                        "retired key used after a newer key "
                        "(key epoch regression)"
                    )
                max_epoch[existing.actor_id] = max(
                    epoch, max_epoch.get(existing.actor_id, -1)
                )
            prev_hash = existing.event_hash
        event = sign_event(
            actor_id=actor_id,
            secret_key=raw_secret,
            event_type=event_type,
            payload=payload,
            prev_hash=prev_hash,
            timestamp=timestamp,
            world_id=world_id,
        )
        new_doc = dict(doc)
        new_doc[EVENTS_KEY] = [*raw, event.to_dict()]
        try:
            world.update(
                new_doc,
                actor=actor_id,
                note=f"signed event {event_type}",
                expected_version=version,
                _allow_reserved={EVENTS_KEY},
            )
        except ConflictError as exc:
            last_error = exc
            continue
        # The full log just validated (cached prefix by exact
        # fingerprint, suffix by direct verification) plus the
        # new event, whose secret key was matched to the current
        # registered key above when a registry exists.
        if raw_registry is not None and actor_record is not None:
            max_epoch[actor_id] = max(
                len(actor_record.previous_public_key_hexes),
                max_epoch.get(actor_id, -1),
            )
        _store_cached_prefix(
            world,
            len(raw) + 1,
            _prefix_fingerprint(new_doc[EVENTS_KEY], raw_registry, world_id),
            event.event_hash,
            max_epoch,
        )
        return event
    raise ConflictError("signed event log stayed contended") from last_error
