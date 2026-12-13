"""Structured fuzz targets for WORLD parser and verifier boundaries.

Each target pairs a valid seed artifact (also committed under
``fuzz/corpus/``) with a check function. The check receives one
mutated artifact and must either reject it with a documented
exception (ValueError, TypeError, KeyError) or accept it while
preserving the target invariant:

- parsers (``from_dict``): accepted input round-trips stably, so
  ``from_dict(x).to_dict()`` re-parses to the identical dict;
- verifiers (signed events, rotation certificates, inclusion
  proofs, field envelopes): a mutated artifact never verifies.
  The one documented exception is the legacy leaf-only inclusion
  proof, which claims no seq and is produced by deleting both the
  ``seq`` and ``hash`` fields and changing nothing else.

Any other exception type, a round-trip drift, or a verifier false
accept is a fuzz crash. Seeds are built from fixed key material so
runs are reproducible from the recorded seed alone.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Callable

from world.actors import Actor, ActorRegistry, Role
from world.core import World
from world.ed25519 import create_keypair
from world.fieldcrypto import decode_value, decrypt, encode_value
from world.handoff import AgentState, Decision, Evidence
from world.receipts import _parse_receipt_json
from world.signed_events import (
    SignedEvent,
    make_rotation_certificate,
    sign_event,
    verify_event,
    verify_rotation_certificate,
)

ALLOWED_EXCEPTIONS = (ValueError, TypeError, KeyError)

_SECRET, _PUBLIC = create_keypair(bytes(range(32)))
_NEW_SECRET, _NEW_PUBLIC = create_keypair(bytes(range(32, 64)))
_MASTER_KEY = bytes(range(64, 96))
_AAD = b"fuzz-world:field"
_TIMESTAMP = "2026-01-01T00:00:00Z"


@dataclass(frozen=True)
class Target:
    name: str
    boundary: str
    seed: Any
    check: Callable[[Any], None]


def _roundtrip_check(parse: Callable[[Any], Any]) -> Callable[[Any], None]:
    def check(mutated: Any) -> None:
        parsed = parse(copy.deepcopy(mutated))
        first = parsed.to_dict()
        second = parse(copy.deepcopy(first)).to_dict()
        if first != second:
            raise AssertionError(
                f"round-trip drift: {first!r} re-parses to {second!r}"
            )

    return check


def _agent_state_seed() -> dict[str, Any]:
    return AgentState(
        objective="Draft the Q3 memo",
        decisions=[Decision(text="Use SEC filings", rationale="Primary source")],
        evidence=[Evidence(claim="Margin improved", source="10-Q Q2 2026")],
        open_questions=["What is the breakeven date?"],
    ).to_dict()


def _actor_seed() -> dict[str, Any]:
    return Actor(
        actor_id="alice",
        roles=frozenset({Role.CONTRIBUTOR}),
        public_key_hex=_PUBLIC.hex(),
    ).to_dict()


def _registry_seed() -> dict[str, Any]:
    registry = ActorRegistry()
    registry.register(
        Actor(
            actor_id="alice",
            roles=frozenset({Role.ADMIN}),
            public_key_hex=_PUBLIC.hex(),
        )
    )
    registry.register(Actor(actor_id="bob", roles=frozenset({Role.VIEWER})))
    return registry.to_dict()


def _signed_event_seed() -> dict[str, Any]:
    return sign_event(
        actor_id="alice",
        secret_key=_SECRET,
        event_type="note",
        payload={"k": 1, "s": "v", "nested": {"a": [1, 2]}},
        prev_hash="0" * 64,
        timestamp=_TIMESTAMP,
        world_id="fuzz-world",
    ).to_dict()


def _signed_event_check(seed: dict[str, Any]) -> Callable[[Any], None]:
    def check(mutated: Any) -> None:
        event = SignedEvent.from_dict(copy.deepcopy(mutated))
        if event.to_dict() == seed:
            return
        if verify_event(event, _PUBLIC):
            raise AssertionError(f"mutated signed event verified: {mutated!r}")

    return check


def _rotation_seed() -> dict[str, Any]:
    return make_rotation_certificate(
        actor_id="alice",
        old_secret_key=_SECRET,
        new_public_key_hex=_NEW_PUBLIC.hex(),
        timestamp=_TIMESTAMP,
    )


def _rotation_check(seed: dict[str, Any]) -> Callable[[Any], None]:
    def check(mutated: Any) -> None:
        if mutated == seed:
            return
        if verify_rotation_certificate(
            copy.deepcopy(mutated), _PUBLIC.hex(), expected_actor_id="alice"
        ):
            raise AssertionError(f"mutated rotation certificate verified: {mutated!r}")
        raise ValueError("rejected")

    return check


def _inclusion_seed() -> dict[str, Any]:
    # Fixed proof from a five-row world (seq 3). Row hashes embed
    # timestamps, so a freshly built world would give a different
    # proof each run; verify_inclusion is standalone, so the
    # literal artifact is the reproducible seed.
    return {
        "seq": 3,
        "hash": "d5613a599a01a447b2da2e93a825c1034ceb07c9e466c60f0c92968f7a198c82",
        "leaf": "d12ddf8dde3da94676e2845890c1f7e3a99b7a549897dbab7156f82caa043edd",
        "siblings": [
            {
                "hash": "82d09895c65b61cfb60f3c2315e28bf0f8df6e477c256877b3a6a77264c919c8",
                "left": False,
            },
            {
                "hash": "8f7796e479812572e7b604c949111bd96502fe0344269ad561a0f98d4cb51e02",
                "left": True,
            },
            {
                "hash": "a3b068f9b2af8cae4a6aef39c0f1a3416a9948cace489f5b54efc5fcae2106e8",
                "left": False,
            },
        ],
        "root": "9b0b45927fc1ebf31212b415d8e82b2cdf7cc4dfb4df9c3207ae88744018ebe5",
    }


def _inclusion_check(seed: dict[str, Any]) -> Callable[[Any], None]:
    legacy = {key: value for key, value in seed.items() if key not in ("seq", "hash")}

    def check(mutated: Any) -> None:
        if mutated == seed or mutated == legacy:
            return
        if World.verify_inclusion(copy.deepcopy(mutated)):
            raise AssertionError(f"mutated inclusion proof verified: {mutated!r}")
        raise ValueError("rejected")

    return check


def _envelope_seed() -> dict[str, Any]:
    # encrypt() draws a random nonce, so the seed is a fixed
    # envelope produced once with the fuzz master key and AAD;
    # it decrypts to b"launch codes are not real".
    return {
        "__enc": "world-enc-v2",
        "nonce": "51s0Puk7LEDBgoSJWxXyJw==",
        "ct": "91XHFCyrULqtknBqkjS7gnS/Q/Udq7Sraw==",
        "tag": "JFoAXgluG/+mC/0RoYKYDc1b3fdteqvVibRiOy0TgGs=",
    }


def _envelope_check(seed: dict[str, Any]) -> Callable[[Any], None]:
    def check(mutated: Any) -> None:
        plaintext = decrypt(_MASTER_KEY, copy.deepcopy(mutated), _AAD)
        # key_id and key_fp are documented unauthenticated
        # annotations: the caller uses them to select the escrowed
        # key, and decrypt() itself ignores them. Any other change
        # must fail authentication.
        stripped = (
            {k: v for k, v in mutated.items() if k not in ("key_id", "key_fp")}
            if isinstance(mutated, dict)
            else mutated
        )
        if stripped != seed:
            raise AssertionError(
                f"mutated envelope decrypted to {plaintext!r}: {mutated!r}"
            )

    return check


def _decode_check(mutated: Any) -> None:
    if not isinstance(mutated, str):
        raise TypeError("mutated seed is not text")
    value = decode_value(mutated.encode("utf-8"))
    if decode_value(encode_value(value)) != value:
        raise AssertionError(f"decode/encode drift for {value!r}")


def _receipt_check(mutated: Any) -> None:
    if not isinstance(mutated, str):
        raise TypeError("mutated seed is not text")
    _parse_receipt_json(mutated)


def all_targets() -> list[Target]:
    """Build every target with its seed. Order is stable."""
    signed = _signed_event_seed()
    rotation = _rotation_seed()
    inclusion = _inclusion_seed()
    envelope = _envelope_seed()
    return [
        Target(
            "agent_state",
            "world.handoff.AgentState.from_dict",
            _agent_state_seed(),
            _roundtrip_check(AgentState.from_dict),
        ),
        Target(
            "actor",
            "world.actors.Actor.from_dict",
            _actor_seed(),
            _roundtrip_check(Actor.from_dict),
        ),
        Target(
            "actor_registry",
            "world.actors.ActorRegistry.from_dict",
            _registry_seed(),
            _roundtrip_check(ActorRegistry.from_dict),
        ),
        Target(
            "signed_event",
            "world.signed_events.SignedEvent.from_dict + verify_event",
            signed,
            _signed_event_check(signed),
        ),
        Target(
            "rotation_certificate",
            "world.signed_events.verify_rotation_certificate",
            rotation,
            _rotation_check(rotation),
        ),
        Target(
            "inclusion_proof",
            "world.core.World.verify_inclusion",
            inclusion,
            _inclusion_check(inclusion),
        ),
        Target(
            "field_envelope",
            "world.fieldcrypto.decrypt",
            envelope,
            _envelope_check(envelope),
        ),
        Target(
            "field_decode",
            "world.fieldcrypto.decode_value",
            '{"a": [1, 2, {"b": "c"}], "n": 3}',
            _decode_check,
        ),
        Target(
            "receipt_json",
            "world.receipts stored-receipt JSON parser",
            '{"idempotency_key": "k-1", "status": "recorded", "amount": 42}',
            _receipt_check,
        ),
    ]
