"""Day 32 16:00 probe C regressions: prune orphans, dangling
source, projected manifest, Letta put_block, benchmark stats."""

import math

import pytest

from world.adapters import LangGraphCheckpointer, LettaMemoryAdapter
from world.benchmarks import (
    bootstrap_mean_ci,
    compare_arms,
    minimum_detectable_effect,
    paired_bootstrap_diff,
    sign_flip_permutation_p,
)
from world.core import World
from world.handoff import AgentState, Decision, Evidence, packet_from_state
from world.provenance import unsupported_conclusions


def _cfg(thread, cp=None):
    configurable = {"thread_id": thread, "checkpoint_ns": ""}
    if cp:
        configurable["checkpoint_id"] = cp
    return {"configurable": configurable}


def _cp(cp_id):
    return {
        "v": 4,
        "id": cp_id,
        "ts": "2026-12-13T00:00:00+00:00",
        "channel_values": {},
        "channel_versions": {},
        "versions_seen": {},
    }


def test_prune_delete_removes_orphan_pending_writes(tmp_path):
    s = LangGraphCheckpointer(World("w", dir=str(tmp_path)))
    s.put_writes(_cfg("t1", "cp-ghost"), [("n", 99)], "task1")
    s.prune(["t1"], strategy="delete")
    s.put(_cfg("t1"), _cp("cp-ghost"), {"source": "loop"}, {})
    assert s.get_tuple(_cfg("t1"))["pending_writes"] == []


def test_prune_keep_latest_single_record_filters_orphan_writes(tmp_path):
    s = LangGraphCheckpointer(World("w", dir=str(tmp_path)))
    s.put(_cfg("t1"), _cp("cp1"), {"source": "loop"}, {})
    s.put_writes(_cfg("t1", "cp-ghost"), [("n", 77)], "task1")
    s.prune(["t1"], strategy="keep_latest")
    s.put(_cfg("t1"), _cp("cp-ghost"), {"source": "loop"}, {})
    assert s.get_tuple(_cfg("t1"))["pending_writes"] == []


def test_dangling_source_flagged(tmp_path):
    state = AgentState(
        objective="o",
        decisions=[
            Decision(text="ship", id="d1", status="accepted", evidence_ids=["e1"])
        ],
        evidence=[
            Evidence(
                claim="x",
                id="e1",
                source_id="ghost-source",
                observed_at="2026-12-12T00:00:00+00:00",
            )
        ],
        sources=[],
    )
    packet = packet_from_state(state, state_version=1)
    kinds = [e["kind"] for e in packet["known_errors"]]
    assert "dangling_source" in kinds
    w = World("w", dir=str(tmp_path))
    # Raw commit: save_state validation refuses dangling sources,
    # but a raw handoff document can still carry one.
    w.update({"handoff": state.to_dict()}, actor="raw")
    rows = unsupported_conclusions(w)
    assert rows and rows[0]["kind"] == "source_missing"


def test_projected_packet_without_manifest_refused():
    state = AgentState(objective="o")
    with pytest.raises(ValueError):
        packet_from_state(state, state_version=1, projected=True)


def test_put_block_preserves_limit_and_identity(tmp_path):
    m = LettaMemoryAdapter(World("w", dir=str(tmp_path)))
    m.import_blocks(
        [
            {
                "label": "human",
                "value": "Name: R.",
                "limit": 2000,
                "id": "block-123",
                "tags": ["core"],
            }
        ]
    )
    m.put_block("human", "Name: Rosario.")
    block = m.get_block("human")
    assert block["value"] == "Name: Rosario."
    assert block["limit"] == 2000
    assert block["id"] == "block-123"
    assert block["tags"] == ["core"]


def test_sign_flip_tiny_consistent_diff():
    assert sign_flip_permutation_p([1e-13] * 3, [0.0] * 3) == 0.25


def test_mde_domain_and_overflow():
    with pytest.raises(ValueError):
        minimum_detectable_effect(48, 0.25, power=0.01)
    with pytest.raises(ValueError):
        minimum_detectable_effect(48, 1e308)
    with pytest.raises((TypeError, ValueError)):
        minimum_detectable_effect(10**400, 0.25)
    with pytest.raises(ValueError):
        minimum_detectable_effect(48, 0.25, alpha=5e-324)
    assert math.isfinite(minimum_detectable_effect(48, 0.25))


def test_bootstrap_cis_order_insensitive():
    values = [0.0, 0.1, 0.4, 0.9, 1.0, 0.25, 0.75]
    assert bootstrap_mean_ci(values, seed=0) == bootstrap_mean_ci(
        list(reversed(values)), seed=0
    )
    a = [1.0, 0.0, 0.75, 0.5, 0.25]
    b = [0.5, 0.5, 0.25, 0.5, 0.0]
    assert paired_bootstrap_diff(a, b, seed=0) == paired_bootstrap_diff(
        list(reversed(a)), list(reversed(b)), seed=0
    )


def test_compare_arms_label_and_arm_type():
    report = {
        "arms": {
            "world": {"per_task": {"t1": 1.0, "t2": 0.5}},
            "summary": {"per_task": {"t1": 0.5, "t2": 0.5}},
        }
    }
    # Missing simulated label must not read as a live result.
    assert compare_arms(report, "world", "summary")["simulated"] is True
    with pytest.raises((TypeError, ValueError)):
        compare_arms(report, ["world"], "summary")


def test_serde_envelope_shaped_plain_dict_round_trips():
    from world.adapters import decode_channel_value, encode_channel_value

    class FakeSerde:
        def dumps_typed(self, value):
            return ("bytes", value)

        def loads_typed(self, pair):
            return pair[1]

    plain = {"__world_serde__": "bytes", "data": "cmF3LWJ5dGVz"}
    encoded = encode_channel_value(plain, FakeSerde())
    assert decode_channel_value(encoded, FakeSerde()) == plain
    # Non-JSON values still go through serde.
    encoded_bytes = encode_channel_value(b"raw", FakeSerde())
    assert decode_channel_value(encoded_bytes, FakeSerde()) == b"raw"
