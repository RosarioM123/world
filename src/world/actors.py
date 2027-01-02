"""Per-actor role-based access control.

Prompt 9 Priority 4 (policy enforcement) and Priority 3
(authenticated actors): before this module, every WORLD API that
took an ``actor`` string trusted it. Any caller could pass
``actor="admin"`` and authorize or execute a transaction. This
module gives actors an identity record (id, roles, optional
Ed25519 public key, revocation flag) and a registry that answers
permission questions deterministically.

Scope and limits, stated plainly:

- This is an authorization model, not authentication. Holding an
  actor id proves nothing; pair it with signed events
  (``world.signed_events``) so an actor's actions are bound to a
  key only that actor holds.
- The registry is in-memory and serializable to a plain dict so
  it can live inside WORLD state. Persisting it there means the
  hash chain covers registry changes like any other state.
- Revocation is one-way in this API. Reinstating an actor is a
  deliberate new registration under a new id, so audit history
  never has to reinterpret a revoked period.
"""

from __future__ import annotations

import threading
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, cast

from . import ed25519

__all__ = [
    "REGISTRY_KEY",
    "ROLE_PERMISSIONS",
    "Actor",
    "ActorRegistry",
    "Permission",
    "PermissionDenied",
    "Role",
    "load_registry",
    "save_registry",
]


class Permission(Enum):
    READ = "read"
    PROPOSE = "propose"
    APPROVE = "approve"
    EXECUTE = "execute"
    VERIFY = "verify"
    ADMIN = "admin"


class Role(Enum):
    VIEWER = "viewer"
    CONTRIBUTOR = "contributor"
    APPROVER = "approver"
    EXECUTOR = "executor"
    VERIFIER = "verifier"
    ADMIN = "admin"


# MappingProxyType: an exported mutable dict let any import
# grant every viewer full permissions process-wide.
ROLE_PERMISSIONS = MappingProxyType({
    Role.VIEWER: frozenset({Permission.READ}),
    Role.CONTRIBUTOR: frozenset({Permission.READ, Permission.PROPOSE}),
    Role.APPROVER: frozenset({Permission.READ, Permission.APPROVE}),
    Role.EXECUTOR: frozenset({Permission.READ, Permission.EXECUTE}),
    Role.VERIFIER: frozenset({Permission.READ, Permission.VERIFY}),
    Role.ADMIN: frozenset(Permission),
})


class PermissionDenied(Exception):
    """Raised when an actor lacks a required permission."""


def _plain_str(value: Any) -> str:
    """Underlying text of a str, bypassing subclass overrides."""
    return str.__str__(value)


def _snapshot_list(value: list[Any]) -> list[Any]:
    """Elements of a list, read once through unbound list slots.

    A list subclass can change its story between iterations, so
    validation saw ["viewer"] while construction read ["admin"].
    Unbound __len__/__getitem__ read the stored elements and the
    subclass __iter__ never runs.
    """
    return [list.__getitem__(value, i) for i in range(list.__len__(value))]


def _snapshot_iterable(value: Any) -> list[Any]:
    """Elements of a container, read once through unbound slots.

    A list subclass whose __iter__ yields ADMIN while storing
    VIEWER constructed an admin actor from a viewer record.
    Known containers are read from their stored elements; any
    other iterable is consumed exactly once into a list.
    """
    if isinstance(value, list):
        return _snapshot_list(value)
    if isinstance(value, tuple):
        return [tuple.__getitem__(value, i) for i in range(tuple.__len__(value))]
    if isinstance(value, (set, frozenset)):
        return (
            list(set.__iter__(value))
            if isinstance(value, set)
            else list(frozenset.__iter__(value))
        )
    if isinstance(value, dict):
        return list(dict.keys(value))
    return list(value)


def _safe_repr(value: Any) -> str:
    try:
        return repr(value)
    except Exception:  # noqa: BLE001 - hostile repr must not mask errors
        return f"<{type(value).__name__}>"


def _validate_actor_id(value: Any) -> str:
    """Plain, unambiguous actor id or raise.

    Subclass identity is stripped so equality and hash are the
    plain text ones. Control and format characters (zero-width,
    bidi controls, BOM) are rejected: "alice" plus a zero-width
    space must not be a second identity that displays as alice.
    """
    if not isinstance(value, str):
        raise TypeError("actor_id must be a string")
    plain = _plain_str(value)
    if not plain.strip():
        raise ValueError("actor_id must be nonempty")
    if plain != plain.strip():
        raise ValueError("actor_id must not have surrounding whitespace")
    if len(plain) > 200:
        # Core caps actor strings at 200 on every write; a longer
        # registered identity could never act.
        raise ValueError("actor_id is too long (max 200)")
    for char in plain:
        if 0xD800 <= ord(char) <= 0xDFFF:
            raise ValueError("actor_id must not contain lone surrogates")
        if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") or char in "\u2800\u3164\uffa0\u115f\u1160":
            raise ValueError("actor_id must not contain control or format characters")
    if plain != unicodedata.normalize("NFC", plain):
        # Canonically equivalent spellings display identically
        # but compare unequal, so a decomposed id would be a
        # second identity beside the composed one.
        raise ValueError("actor_id must be in NFC normalized form")
    return plain


def _actor_keys(actor: Actor) -> tuple[str, ...]:
    """Keys from the stored fields, never a subclass property."""
    fields = vars(actor)
    current = fields.get("public_key_hex")
    previous = fields.get("previous_public_key_hexes") or ()
    keys = (current,) if current else ()
    return keys + tuple(previous)


def _plain_actor(actor: Actor) -> Actor:
    """Rebuild a plain Actor from stored fields, revalidating."""
    fields = vars(actor)
    return Actor(
        actor_id=cast(str, fields.get("actor_id")),
        roles=fields.get("roles") or frozenset(),
        public_key_hex=fields.get("public_key_hex"),
        revoked=fields.get("revoked", False),
        previous_public_key_hexes=tuple(fields.get("previous_public_key_hexes") or ()),
    )


def _plain_registry(registry: ActorRegistry) -> ActorRegistry:
    """Snapshot a registry as plain Actors, ignoring subclass lies."""
    actors = vars(registry).get("_actors")
    if not isinstance(actors, dict):
        raise TypeError("registry must be an ActorRegistry")
    plain = ActorRegistry()
    # Snapshot under the registry lock: concurrent registration
    # crashed verify_chain/save_registry with a raw RuntimeError
    # (dictionary changed size during iteration).
    lock = vars(registry).get("_lock")
    if lock is None:
        snapshot = list(dict.values(actors))
    else:
        with lock:
            snapshot = list(dict.values(actors))
    for actor in snapshot:
        if not isinstance(actor, Actor):
            raise TypeError("registry must contain only Actor records")
        plain.register(_plain_actor(actor))
    return plain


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


def _normalize_key(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("public key hex must be a string")
    value = _plain_str(value)
    if any(char.isspace() for char in value):
        # bytes.fromhex silently ignores whitespace, so a spaced
        # key and the canonical key were two spellings of one
        # identity. Only the canonical spelling is accepted.
        raise ValueError("public key hex must not contain whitespace")
    try:
        raw = bytes.fromhex(value)
    except ValueError as exc:
        raise ValueError("public key hex must be hex") from exc
    if len(raw) != 32:
        raise ValueError("public key hex must encode 32 bytes")
    if not ed25519.is_valid_public_key(raw):
        # Small-order, non-canonical, and off-curve keys were never
        # legitimately signable; the identity key forges any message.
        raise ValueError("public key is not a valid Ed25519 public key")
    return raw.hex()


@dataclass(frozen=True)
class Actor:
    """One authenticated-actor identity record.

    ``public_key_hex`` is the actor's Ed25519 public key (64 hex
    chars) when the actor signs events; ``None`` for actors that
    only appear in policy checks.
    """

    actor_id: str
    roles: frozenset[Role] = frozenset()
    public_key_hex: str | None = None
    revoked: bool = False
    previous_public_key_hexes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor_id", _validate_actor_id(self.actor_id))
        if isinstance(self.roles, (str, bytes)) or self.roles is None:
            raise TypeError("roles must be an iterable of Role values")
        try:
            roles = frozenset(_snapshot_iterable(self.roles))
        except TypeError:
            raise TypeError("roles must be an iterable of Role values") from None
        for role in roles:
            if not isinstance(role, Role):
                raise TypeError(f"roles must be Role values, got {_safe_repr(role)}")
        object.__setattr__(self, "roles", roles)
        if not isinstance(self.revoked, bool):
            raise TypeError("revoked must be a bool")
        if self.public_key_hex is not None:
            object.__setattr__(
                self, "public_key_hex", _normalize_key(self.public_key_hex)
            )
        if isinstance(self.previous_public_key_hexes, (str, bytes)) or (
            self.previous_public_key_hexes is None
        ):
            raise TypeError("previous_public_key_hexes must be an iterable of keys")
        try:
            previous = tuple(_snapshot_iterable(self.previous_public_key_hexes))
        except TypeError:
            raise TypeError(
                "previous_public_key_hexes must be an iterable of keys"
            ) from None
        normalized = tuple(_normalize_key(key) for key in previous)
        if len(set(normalized)) != len(normalized):
            raise ValueError("previous_public_key_hexes must not repeat a key")
        if self.public_key_hex in normalized:
            raise ValueError("current key must not also be a previous key")
        object.__setattr__(self, "previous_public_key_hexes", normalized)

    def __setstate__(self, state: dict[str, Any]) -> None:
        # Pickle/deepcopy restore bypasses __post_init__, so a
        # tampered state could plant an admin actor with an
        # invalid key. Rebuild through the validating
        # constructor and copy only its plain fields.
        if not isinstance(state, dict):
            raise TypeError("actor state must be a dict")
        state = dict(dict.items(state))
        expected = {
            "actor_id",
            "roles",
            "public_key_hex",
            "revoked",
            "previous_public_key_hexes",
        }
        if set(state) != expected:
            raise ValueError("actor state has missing or unknown fields")
        plain = Actor(
            actor_id=state["actor_id"],
            roles=state["roles"],
            public_key_hex=state["public_key_hex"],
            revoked=state["revoked"],
            previous_public_key_hexes=state["previous_public_key_hexes"],
        )
        for name in expected:
            object.__setattr__(self, name, vars(plain)[name])

    @property
    def all_public_key_hexes(self) -> tuple[str, ...]:
        """Current key first, then retired keys in rotation order."""
        current = (self.public_key_hex,) if self.public_key_hex else ()
        return current + self.previous_public_key_hexes

    @property
    def permissions(self) -> frozenset[Permission]:
        if self.revoked:
            return frozenset()
        granted: set[Permission] = set()
        for role in self.roles:
            granted |= ROLE_PERMISSIONS[role]
        return frozenset(granted)

    def to_dict(self) -> dict[str, Any]:
        return {
            "actor_id": self.actor_id,
            "roles": sorted(role.value for role in self.roles),
            "public_key_hex": self.public_key_hex,
            "revoked": self.revoked,
            "previous_public_key_hexes": list(self.previous_public_key_hexes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Actor:
        if not isinstance(data, dict):
            raise TypeError("actor record must be a dict")
        data = dict(dict.items(data))
        unknown = set(data) - {
            "actor_id",
            "roles",
            "public_key_hex",
            "revoked",
            "previous_public_key_hexes",
        }
        if unknown:
            raise ValueError(
                f"actor record has unknown keys {_unknown_keys_text(unknown)}"
            )
        roles_raw = data.get("roles", [])
        if isinstance(roles_raw, list):
            roles_raw = [
                _plain_str(value) if isinstance(value, str) else value
                for value in _snapshot_list(roles_raw)
            ]
        if not isinstance(roles_raw, list) or not all(
            isinstance(value, str) for value in roles_raw
        ):
            raise TypeError("actor roles must be a list of role names")
        if len(set(roles_raw)) != len(roles_raw):
            raise ValueError("actor roles must not contain duplicates")
        previous_raw = data.get("previous_public_key_hexes", [])
        if not isinstance(previous_raw, list):
            raise TypeError("previous_public_key_hexes must be a list")
        previous_raw = _snapshot_list(previous_raw)
        # Every field to_dict writes is required: defaulting a
        # missing "revoked" to False resurrected a revoked actor
        # whose record lost the field, roles intact. Checked
        # after present-field validation so unknown keys and bad
        # roles still name themselves first.
        missing = {
            "actor_id", "roles", "public_key_hex", "revoked",
            "previous_public_key_hexes",
        } - set(data)
        if missing:
            raise ValueError(
                f"actor record is missing {sorted(missing)}"
            )
        # No coercion: revoked "false" used to become True, and a
        # truthy string from a hand-edited record must fail loudly
        # instead of silently changing who is trusted.
        return cls(
            actor_id=data["actor_id"],
            roles=frozenset(Role(_plain_str(value)) for value in roles_raw),
            public_key_hex=data.get("public_key_hex"),
            revoked=data.get("revoked", False),
            previous_public_key_hexes=tuple(previous_raw),
        )


@dataclass
class ActorRegistry:
    """Deterministic permission oracle over registered actors."""

    _actors: dict[str, Actor] = field(default_factory=dict)
    # Serializes every mutation (and read snapshot): without it a
    # revoke landing while rotate_key validated the new key was
    # overwritten by the rotated live record, resurrecting the
    # revoked actor. RLock because require() calls get().
    _lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        # Direct construction must not bypass register(): a
        # mismatched mapping key granted one actor's roles to
        # another name, and a shared key bound two identities.
        if not isinstance(self._actors, dict):
            raise TypeError("registry _actors must be a dict of Actor records")
        if not isinstance(self._lock, type(threading.RLock())):
            raise TypeError("registry _lock must be a threading.RLock")
        validated: dict[str, Actor] = {}
        key_owners: dict[str, str] = {}
        for raw_id, raw_actor in dict.items(self._actors):
            if not isinstance(raw_actor, Actor):
                raise TypeError("registry must contain only Actor records")
            actor = _plain_actor(raw_actor)
            if not isinstance(raw_id, str):
                raise TypeError(
                    f"registry key {_safe_repr(raw_id)} does not match "
                    f"actor_id {actor.actor_id!r}"
                )
            actor_id = _plain_str(raw_id)
            if actor_id in validated:
                raise ValueError(f"registry has duplicate actor {actor_id!r}")
            if actor_id != actor.actor_id:
                raise ValueError(
                    f"registry key {actor_id!r} does not match "
                    f"actor_id {actor.actor_id!r}"
                )
            for key in _actor_keys(actor):
                owner = key_owners.get(key)
                if owner is not None:
                    raise ValueError(
                        f"public key already bound to actor {owner!r}; "
                        "a key cannot identify two actors"
                    )
                key_owners[key] = actor_id
            validated[actor_id] = actor
        self._actors = validated

    def _key_owner(self, key: str, *, excluding: str | None = None) -> str | None:
        for other in self._actors.values():
            if other.actor_id == excluding:
                continue
            if key in _actor_keys(other):
                return vars(other).get("actor_id")
        return None

    def register(self, actor: Actor) -> Actor:
        with self._lock:
            if not isinstance(actor, Actor):
                raise TypeError("register expects an Actor")
            # Store a plain copy: a subclass overriding properties
            # such as all_public_key_hexes must not bypass checks or
            # change identity after registration.
            actor = _plain_actor(actor)
            if actor.actor_id in self._actors:
                raise ValueError(f"actor {actor.actor_id!r} already registered")
            # One key, one actor: a key bound to two identities makes
            # attribution ambiguous and revocation meaningless, since
            # the same key stays valid under the other name.
            for key in _actor_keys(actor):
                owner = self._key_owner(key)
                if owner is not None:
                    raise ValueError(
                        f"public key already bound to actor {owner!r}; "
                        "a key cannot identify two actors"
                    )
            self._actors[actor.actor_id] = actor
            # Copy out: the stored record must not alias a
            # reference the caller can mutate past the frozen
            # dataclass guard with object.__setattr__.
            return _plain_actor(actor)

    def get(self, actor_id: str) -> Actor | None:
        with self._lock:
            # A non-string id is simply not registered; dict lookup
            # on an unhashable id leaked a raw TypeError instead.
            if not isinstance(actor_id, str):
                return None
            stored = self._actors.get(_plain_str(actor_id))
            return _plain_actor(stored) if stored is not None else None

    def revoke(self, actor_id: str) -> Actor:
        with self._lock:
            actor = self.get(actor_id)
            if actor is None:
                raise ValueError(f"unknown actor {_safe_repr(actor_id)}")
            actor_id = actor.actor_id
            revoked = Actor(
                actor_id=actor.actor_id,
                roles=actor.roles,
                public_key_hex=actor.public_key_hex,
                revoked=True,
                previous_public_key_hexes=actor.previous_public_key_hexes,
            )
            self._actors[actor_id] = revoked
            return _plain_actor(revoked)

    def rotate_key(self, actor_id: str, new_public_key_hex: str) -> Actor:
        with self._lock:
            """Rotate an actor's signing key, keeping the old key on record.

            Historical events signed with the old key stay verifiable
            through ``previous_public_key_hexes``; new events must use
            the new key. Rotation of a revoked actor is refused:
            revocation is terminal, re-registration uses a new id.
            Pair with a rotation certificate signed by the old key
            (``world.signed_events.make_rotation_certificate``) when a
            third party must check the rotation was authorized by the
            old key holder rather than merely asserted by the registry.
            """
            actor = self.get(actor_id)
            if actor is None:
                raise ValueError(f"unknown actor {_safe_repr(actor_id)}")
            actor_id = actor.actor_id
            if actor.revoked:
                raise ValueError(f"actor {actor_id!r} is revoked; cannot rotate")
            new_key = _normalize_key(new_public_key_hex)
            if new_key == actor.public_key_hex:
                raise ValueError("new key is already the current key")
            if new_key in actor.previous_public_key_hexes:
                raise ValueError("new key was already used and retired")
            owner = self._key_owner(new_key, excluding=actor_id)
            if owner is not None:
                raise ValueError(
                    f"new key is already bound to actor {owner!r}; "
                    "a key cannot identify two actors"
                )
            previous = actor.previous_public_key_hexes
            if actor.public_key_hex is not None:
                previous = (*previous, actor.public_key_hex)
            rotated = Actor(
                actor_id=actor.actor_id,
                roles=actor.roles,
                public_key_hex=new_key,
                revoked=False,
                previous_public_key_hexes=previous,
            )
            self._actors[actor_id] = rotated
            return _plain_actor(rotated)

    def can(self, actor_id: str, permission: Permission) -> bool:
        with self._lock:
            if not isinstance(permission, Permission):
                raise TypeError("permission must be a Permission")
            actor = self.get(actor_id)
            if actor is None:
                return False
            return permission in actor.permissions

    def require(self, actor_id: str, permission: Permission) -> Actor:
        with self._lock:
            if not isinstance(permission, Permission):
                raise TypeError("permission must be a Permission")
            actor = self.get(actor_id)
            if actor is None:
                raise PermissionDenied(
                    f"actor {_safe_repr(actor_id)} is not registered; "
                    f"permission {permission.value!r} denied"
                )
            if actor.revoked:
                raise PermissionDenied(
                    f"actor {actor_id!r} is revoked; permission {permission.value!r} denied"
                )
            if permission not in actor.permissions:
                raise PermissionDenied(
                    f"actor {actor_id!r} lacks permission {permission.value!r}"
                )
            return actor

    def actor_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._actors)

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "actors": [
                    self._actors[actor_id].to_dict() for actor_id in self.actor_ids()
                ]
            }

    def __getstate__(self) -> dict[str, Any]:
        # The lock is not picklable; it is recreated on restore
        # so deepcopy and pickle of a registry keep working.
        state = dict(vars(self))
        state.pop("_lock", None)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        # Restore bypasses __post_init__: a planted mapping key
        # granted one actor's roles to another name. Validate
        # through a candidate registry first, so a bad state
        # leaves this registry untouched.
        if not isinstance(state, dict):
            raise TypeError("registry state must be a dict")
        state = dict(dict.items(state))
        if set(state) - {"_actors"}:
            raise ValueError("registry state has unknown fields")
        candidate = ActorRegistry(_actors=state.get("_actors", {}))
        self._actors = candidate._actors
        self._lock = threading.RLock()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActorRegistry:
        if not isinstance(data, dict):
            raise TypeError("registry record must be {'actors': [...]}")
        data = dict(dict.items(data))
        if not isinstance(data.get("actors"), list):
            raise TypeError("registry record must be {'actors': [...]}")
        unknown = set(data) - {"actors"}
        if unknown:
            raise ValueError(
                f"registry record has unknown keys {_unknown_keys_text(unknown)}"
            )
        registry = cls()
        for entry in _snapshot_list(data["actors"]):
            registry.register(Actor.from_dict(entry))
        return registry


REGISTRY_KEY = "actors"


def save_registry(world: Any, registry: ActorRegistry, *, actor: str) -> int:
    """Persist the registry under the reserved ``actors`` document key.

    Returns the new WORLD version. The write is judged and
    hash-chained like any other, so registry history is auditable.

    Replacement is gated: the first save into an absent or empty
    registry is bootstrap and any actor may perform it. Once a
    non-empty registry exists, only an actor holding ADMIN in the
    EXISTING registry may replace it, and the replacement must
    preserve every revoked actor id as revoked, so revocation
    cannot be erased by overwriting the registry. A stored
    registry with no admin is therefore frozen until repaired
    out of band; that fail-closed state is deliberate.

    Signed-event attribution is preserved on every save,
    bootstrap included: an actor named in the signed-event log
    must stay registered under keys that verify its events, so
    a first registry save beside a legacy unchecked log cannot
    drop or rebind the signer and freeze the log. The bootstrap
    admin gate is unchanged: any actor may perform that save.
    """
    if not isinstance(registry, ActorRegistry):
        raise TypeError("registry must be an ActorRegistry")
    registry = _plain_registry(registry)
    try:
        actor = _validate_actor_id(actor)
    except (TypeError, ValueError) as exc:
        raise TypeError(
            "actor must be a nonempty string without surrounding "
            "whitespace or control/format characters"
        ) from exc
    doc, version = world.read()
    raw_existing = doc.get(REGISTRY_KEY)
    existing = (
        ActorRegistry.from_dict(raw_existing) if raw_existing is not None else None
    )
    if existing is not None and existing.actor_ids():
        existing.require(actor, Permission.ADMIN)
        for existing_id in existing.actor_ids():
            existing_actor = existing.get(existing_id)
            if existing_actor is not None and existing_actor.revoked:
                replacement = registry.get(existing_id)
                if replacement is None or not replacement.revoked:
                    raise PermissionDenied(
                        f"replacement registry would erase revocation "
                        f"of actor {existing_id!r}; revocation is terminal"
                    )
                if (
                    replacement.public_key_hex != existing_actor.public_key_hex
                    or replacement.previous_public_key_hexes
                    != existing_actor.previous_public_key_hexes
                    or replacement.roles != existing_actor.roles
                ):
                    # Keeping the id revoked while moving its key
                    # to a fresh actor erases revocation of the
                    # key itself, which is the compromised thing.
                    raise PermissionDenied(
                        f"replacement registry would rebind the keys "
                        f"of revoked actor {existing_id!r}; "
                        "revocation is terminal"
                    )
    # Actors named in the signed-event log: dropping one or
    # rebinding its keys makes its historical events unverifiable
    # and freezes append_event for everyone, because the log no
    # longer verifies. Rotation is fine (old keys stay in
    # previous_public_key_hexes); erasure is not. This applies on
    # bootstrap and empty-registry saves too: a legacy unchecked
    # log beside no registry is exactly where a first save could
    # silently orphan the signer. The events key is read by name
    # to avoid a circular import with signed_events.
    #
    # A malformed log fails closed: a non-list log, a non-dict
    # entry, or a non-string actor_id cannot establish who
    # signed what, so no replacement is saved beside it. Every
    # event must verify under a key the replacement keeps, in
    # nondecreasing key-epoch order (oldest retired key first,
    # current key last), and a signer must keep a current key:
    # demoting the signing key to previous-only, or claiming a
    # reversed epoch order on bootstrap, would resurrect a
    # retired key as the live one.
    raw_events = doc.get("signed_events")
    if raw_events is not None:
        if not isinstance(raw_events, list):
            raise PermissionDenied(
                "signed event log is malformed (not a list); "
                "refusing to save a registry beside it"
            )
        entries = [
            list.__getitem__(raw_events, index)
            for index in range(list.__len__(raw_events))
        ]
        for entry in entries:
            if not isinstance(entry, dict):
                raise PermissionDenied(
                    "signed event log is malformed (entry is not a "
                    "record); refusing to save a registry beside it"
                )
            entry_actor = dict.get(entry, "actor_id")
            if not isinstance(entry_actor, str):
                raise PermissionDenied(
                    "signed event log is malformed (actor_id is not "
                    "a string); refusing to save a registry beside it"
                )
        if entries:
            from .signed_events import (
                GENESIS_PREV_HASH,
                SignedEvent,
                verify_event,
            )

            max_epoch: dict[str, int] = {}
            expected_prev = GENESIS_PREV_HASH
            last_good_key: dict[str, str] = {}
            for entry in entries:
                signed_id = _plain_str(dict.get(entry, "actor_id"))
                replacement = registry.get(signed_id)
                if (
                    replacement is None
                    or replacement.public_key_hex is None
                    or not _actor_keys(replacement)
                ):
                    raise PermissionDenied(
                        f"replacement registry would erase signed "
                        f"event attribution for actor {signed_id!r}; "
                        "its keys, including a current key, must "
                        "stay on record"
                    )
                existing_actor = (
                    existing.get(signed_id) if existing is not None else None
                )
                if existing_actor is not None and not set(
                    _actor_keys(existing_actor)
                ) <= set(_actor_keys(replacement)):
                    raise PermissionDenied(
                        f"replacement registry would erase signed "
                        f"event attribution for actor {signed_id!r}; "
                        "its keys must stay on record"
                    )
                try:
                    event = SignedEvent.from_dict(entry)
                except (TypeError, ValueError) as exc:
                    raise PermissionDenied(
                        f"signed event attribution for actor "
                        f"{signed_id!r} cannot be established: {exc}"
                    ) from exc
                if event.prev_hash != expected_prev:
                    # Signatures alone froze a broken log beside
                    # the registry; append_event could never
                    # extend it again.
                    raise PermissionDenied(
                        "signed event log prev_hash linkage is "
                        "broken; refusing to save a registry beside it"
                    )
                expected_prev = event.event_hash
                if (
                    event.world_id is not None
                    and event.world_id != getattr(world, "world_id", None)
                ):
                    raise PermissionDenied(
                        "signed event log is bound to a different "
                        "world; refusing to save a registry beside it"
                    )
                chronological = list(replacement.previous_public_key_hexes)
                chronological.append(replacement.public_key_hex)
                # Try the last key that verified for this actor
                # first: oldest-first made every save quadratic
                # in retired keys x events (pure-Python Ed25519).
                try_order = list(chronological)
                cached = last_good_key.get(signed_id)
                if cached in try_order:
                    try_order.remove(cached)
                    try_order.insert(0, cached)
                verified_with = next(
                    (
                        key
                        for key in try_order
                        if verify_event(event, bytes.fromhex(key))
                    ),
                    None,
                )
                if verified_with is not None:
                    last_good_key[signed_id] = verified_with
                if verified_with is None:
                    raise PermissionDenied(
                        f"replacement registry would erase signed "
                        f"event attribution for actor {signed_id!r}; "
                        "its keys must stay on record"
                    )
                epoch = chronological.index(verified_with)
                if epoch < max_epoch.get(signed_id, -1):
                    raise PermissionDenied(
                        f"replacement registry reverses the key "
                        f"epochs of signed actor {signed_id!r}; a "
                        "retired key cannot become current again"
                    )
                max_epoch[signed_id] = max(epoch, max_epoch.get(signed_id, -1))
    # Key-epoch monotonicity for every existing actor, signed or
    # not: the replacement key sequence (previous keys in order,
    # then the current key) must extend the existing sequence as
    # a prefix. Rollback, reordering, dropping a keyed actor, and
    # previous-only demotion of an actor who had a current key
    # all resurrect retired keys or erase their history.
    if existing is not None:
        for existing_id in existing.actor_ids():
            existing_actor = existing.get(existing_id)
            if existing_actor is None:
                continue
            existing_seq = list(existing_actor.previous_public_key_hexes)
            if existing_actor.public_key_hex is not None:
                existing_seq.append(existing_actor.public_key_hex)
            if not existing_seq:
                continue
            replacement = registry.get(existing_id)
            if replacement is None:
                raise PermissionDenied(
                    f"replacement registry would drop keyed actor "
                    f"{existing_id!r} and erase its key history; "
                    "revoke the actor instead"
                )
            replacement_seq = list(replacement.previous_public_key_hexes)
            if replacement.public_key_hex is not None:
                replacement_seq.append(replacement.public_key_hex)
            if replacement_seq[: len(existing_seq)] != existing_seq:
                raise PermissionDenied(
                    f"replacement registry would roll back the key "
                    f"epochs of actor {existing_id!r}; the key "
                    "sequence must extend the existing sequence"
                )
            if (
                existing_actor.public_key_hex is not None
                and replacement.public_key_hex is None
            ):
                raise PermissionDenied(
                    f"replacement registry would demote actor "
                    f"{existing_id!r} to previous-only with no "
                    "current key"
                )
    new_doc = dict(doc)
    new_doc[REGISTRY_KEY] = registry.to_dict()
    return world.update(
        new_doc,
        actor=actor,
        note="save actor registry",
        expected_version=version,
        _allow_reserved={REGISTRY_KEY},
    )


def load_registry(world: Any) -> ActorRegistry | None:
    """Load the persisted registry, or None if none was saved."""
    raw = world.state().get(REGISTRY_KEY)
    if raw is None:
        return None
    return ActorRegistry.from_dict(raw)
