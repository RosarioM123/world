"""Adversarial signed-event tests (Day 30 16:00 ramp).

Failure modes probed live before the fix: the caller's payload dict
is aliased, so mutating it after signing silently changes the
event; an int key 1 and a string key "1" canonicalize to identical
signed bytes, so one signature covers two different payloads; NaN
and Infinity payloads sign even though they are not JSON.
"""

import pytest

from world import ed25519
from world.signed_events import SignedEvent, sign_event, verify_event

SK = b"\x01" * 32
PK = ed25519.publickey(SK)
GENESIS = "0" * 64


def _sign(payload):
    return sign_event(
        actor_id="alice",
        secret_key=SK,
        event_type="note",
        payload=payload,
        prev_hash=GENESIS,
        timestamp="2026-12-11T16:00:00Z",
    )


def test_caller_payload_mutation_does_not_change_event():
    payload = {"x": 1, "nested": {"y": 2}}
    event = _sign(payload)
    payload["x"] = 999
    payload["nested"]["y"] = 999
    assert event.payload == {"x": 1, "nested": {"y": 2}}
    assert verify_event(event, PK)


def test_event_payload_mutation_via_to_dict_does_not_alias():
    event = _sign({"x": 1})
    exported = event.to_dict()
    exported["payload"]["x"] = 999
    assert event.payload == {"x": 1}
    assert verify_event(event, PK)


def test_from_dict_does_not_alias_source_payload():
    event = _sign({"x": 1})
    raw = event.to_dict()
    loaded = SignedEvent.from_dict(raw)
    raw["payload"]["x"] = 999
    assert loaded.payload == {"x": 1}
    assert verify_event(loaded, PK)


@pytest.mark.parametrize("payload", [{1: "a"}, {True: "a"}, {None: "a"}, {(1, 2): "a"}])
def test_non_string_payload_keys_rejected(payload):
    with pytest.raises((TypeError, ValueError)):
        _sign(payload)


def test_nested_non_string_payload_keys_rejected():
    with pytest.raises((TypeError, ValueError)):
        _sign({"outer": {1: "a"}})
    with pytest.raises((TypeError, ValueError)):
        _sign({"outer": [{1: "a"}]})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_payload_values_rejected(value):
    with pytest.raises((TypeError, ValueError)):
        _sign({"x": value})
    with pytest.raises((TypeError, ValueError)):
        _sign({"x": [value]})


@pytest.mark.parametrize("value", [b"bytes", {1, 2}, object()])
def test_non_json_payload_values_rejected(value):
    with pytest.raises((TypeError, ValueError)):
        _sign({"x": value})


def test_tuple_payload_value_rejected_not_coerced_to_list():
    with pytest.raises((TypeError, ValueError)):
        _sign({"x": (1, 2)})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"actor_id": ""},
        {"actor_id": "   "},
        {"actor_id": 7},
        {"event_type": ""},
        {"event_type": None},
        {"timestamp": ""},
        {"timestamp": 123},
        {"prev_hash": "xyz"},
        {"prev_hash": "0" * 63},
        {"prev_hash": "g" * 64},
        {"prev_hash": None},
    ],
)
def test_sign_event_field_validation(kwargs):
    base = {
        "actor_id": "alice",
        "secret_key": SK,
        "event_type": "note",
        "payload": {},
        "prev_hash": GENESIS,
        "timestamp": "2026-12-11T16:00:00Z",
    }
    base.update(kwargs)
    with pytest.raises((TypeError, ValueError)):
        sign_event(**base)


def test_direct_construction_validates_fields():
    with pytest.raises((TypeError, ValueError)):
        SignedEvent("", "note", {}, GENESIS, "t", "ab" * 64)
    with pytest.raises((TypeError, ValueError)):
        SignedEvent("alice", "note", {1: "a"}, GENESIS, "t", "ab" * 64)
    with pytest.raises((TypeError, ValueError)):
        SignedEvent("alice", "note", {}, "short", "t", "ab" * 64)
    with pytest.raises((TypeError, ValueError)):
        SignedEvent("alice", "note", {}, GENESIS, "t", 123)
    # Garbage signature hex constructs but verifies False.
    garbage = SignedEvent("alice", "note", {}, GENESIS, "t", "not-hex")
    assert verify_event(garbage, PK) is False


def test_verify_event_rejects_wrong_length_public_key_cleanly():
    event = _sign({"x": 1})
    assert verify_event(event, b"\x00" * 10) is False
    assert verify_event(event, b"") is False


def test_chain_report_failures_are_immutable():
    from world.signed_events import ChainReport

    report = ChainReport(ok=True, checked=0, failures=[])
    assert report.failures == []
    with pytest.raises(TypeError, match="immutable"):
        report.failures.append("x")
    with pytest.raises(TypeError, match="immutable"):
        report.failures += ["x"]
    assert report.ok is True
    assert report.failures == []
