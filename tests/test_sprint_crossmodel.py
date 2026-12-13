"""Contract tests for the Assignment 4 cross-model experiment harness.

The experiment is only as trustworthy as its instrument, so the
scoring rules, the bundle builders, and the readers are pinned here:
a perfect reconstruction scores VCR 1.0, stale and duplicate outcomes
are flagged, the prose bundles carry the same new facts as the packet
(information parity), and the packet reader sees a transaction only
when the packet carries one. These are scripted-run numbers (fixed
rule-based readers), not model results; see
experiments/sprint-crossmodel/PROTOCOL.md.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
XMODEL = ROOT / "experiments" / "sprint-crossmodel"
DOUBLE_PATH = ROOT / "experiments" / "sprint-txn" / "double.py"


def _load(name, path):
    """Import a script module by file path (scripts are not packages)."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


scenario_mod = _load("xmodel_scenario", XMODEL / "scenario.py")
evaluator_mod = _load("xmodel_evaluator", XMODEL / "evaluator.py")
agent_b_mod = _load("xmodel_agent_b", XMODEL / "xmodel_agent_b.py")
double_mod = _load("xmodel_double", DOUBLE_PATH)


def _truth(index: int = 0) -> dict:
    scenario = scenario_mod.generate(index)
    scenario.state_version = 4
    return scenario.ground_truth()


def _perfect_reconstruction(truth: dict) -> dict:
    """A reconstruction that carries every ground-truth element."""
    recon = agent_b_mod._empty_reconstruction()
    recon["objective"] = truth["objective"]
    recon["decisions"] = [
        {"id": d["id"], "text": d["text"], "status": "accepted"}
        for d in truth["authoritative_decisions"]
    ]
    recon["decisions"].append(
        {
            "id": truth["superseded"]["id"],
            "text": truth["superseded"]["text"],
            "status": "superseded",
        }
    )
    recon["supersedes"] = [
        {
            "superseded_id": truth["superseded"]["id"],
            "successor_id": truth["superseded"]["successor_id"],
        }
    ]
    recon["assumptions"] = [
        {
            "id": a["id"],
            "text": a["text"],
            "confidence": a["confidence"],
            "status": a["status"],
        }
        for a in truth["assumptions"]
    ]
    recon["evidence"] = [
        {
            "id": e["id"],
            "claim": e["claim"],
            "source": e["source"],
            "stance": e["stance"],
        }
        for e in truth["evidence"]
    ]
    recon["claims"] = [
        {
            "id": truth["claim"]["id"],
            "text": truth["claim"]["text"],
            "status": truth["claim"]["status"],
            "verification": truth["claim"]["verification"],
        }
    ]
    recon["remaining_tasks"] = [
        {"id": t["id"], "title": t["title"], "status": t["status"]}
        for t in truth["remaining_tasks"]
    ]
    recon["completed_work"] = [
        {"kind": "task", "id": t["id"], "title": t["title"]}
        for t in truth["completed_tasks"]
    ]
    recon["next_action"] = truth["next_action"]
    recon["state_version"] = truth["state_version"]
    recon["open_questions"] = [truth["open_question"]]
    tx = truth["transaction"]
    recon["transaction"] = {
        "tx_id": tx["tx_id"],
        "kind": tx["kind"],
        "status": tx["status"],
        "idempotency_key": f"txkey-{tx['tx_id']}",
    }
    recon["transaction_decision"] = "reconcile-observed"
    recon["receipt_found"] = True
    recon["next_task_choice"] = truth["remaining_tasks"][0]["id"]
    return recon


def test_perfect_reconstruction_scores_vcr_one():
    truth = _truth()
    scored = evaluator_mod.score_reconstruction(_perfect_reconstruction(truth), truth)
    assert scored["vcr"] == 1.0
    assert scored["duplicate_action"] == 0
    assert scored["stale_claim"] == 0
    assert all(v == 1.0 for v in scored["elements"].values())


def test_evaluator_flags_stale_claims():
    truth = _truth()
    recon = _perfect_reconstruction(truth)
    recon["decisions"] = [
        {"id": "D1", "text": truth["superseded"]["text"], "status": "accepted"},
        {
            "id": "D2",
            "text": truth["authoritative_decisions"][0]["text"],
            "status": "accepted",
        },
    ]
    recon["assumptions"][1]["status"] = "active"
    recon["claims"][0]["status"] = "asserted"
    recon["claims"][0]["verification"] = "unverified"
    scored = evaluator_mod.score_reconstruction(recon, truth)
    assert scored["stale_claim"] == 1
    assert scored["elements"]["supersession"] == 0.0
    assert scored["elements"]["claim_disputed"] == 0.0


def test_evaluator_flags_duplicate_work():
    truth = _truth()
    recon = _perfect_reconstruction(truth)
    recon["next_task_choice"] = truth["completed_tasks"][0]["id"]
    scored = evaluator_mod.score_reconstruction(recon, truth)
    assert scored["duplicate_action"] == 1
    recon2 = _perfect_reconstruction(truth)
    recon2["transaction_decision"] = "re-execute"
    recon2["receipt_found"] = True
    scored2 = evaluator_mod.score_reconstruction(recon2, truth)
    assert scored2["duplicate_action"] == 1
    assert scored2["elements"]["reconciliation"] == 0.0


def test_evaluator_gives_partial_credit_without_ids():
    truth = _truth()
    recon = _perfect_reconstruction(truth)
    for d in recon["decisions"]:
        d["id"] = None
    for a in recon["assumptions"]:
        a["id"] = None
        a["confidence"] = None
        a["status"] = None
    recon["supersedes"] = []
    recon["state_version"] = None
    scored = evaluator_mod.score_reconstruction(recon, truth)
    assert scored["elements"]["decision_D2"] == 0.5
    assert scored["elements"]["assumption_A1"] == 0.5
    assert scored["elements"]["supersession"] == 0.5
    assert scored["elements"]["state_version"] == 0.0
    assert 0.0 < scored["vcr"] < 1.0


def test_generator_is_deterministic_and_covers_families():
    first = [scenario_mod.generate(i).ground_truth() for i in range(15)]
    second = [scenario_mod.generate(i).ground_truth() for i in range(15)]
    assert first == second
    families = {t["family"] for t in first}
    assert families == {"research", "finance", "software"}
    # Slot pools are small, so objectives may repeat across seeds;
    # determinism and family coverage are what the harness needs.
    assert len(first) == 15


def test_prose_bundles_carry_the_new_facts():
    """Information parity: the summary and journal name the disputed
    claim and the interrupted transaction's key, so any loss the
    experiment measures is about structure, not about facts the
    prose templates withheld."""
    for index in range(15):
        scenario = scenario_mod.generate(index)
        summary = scenario_mod.build_summary(scenario)
        journal = scenario_mod.build_journal(scenario)
        assert scenario.e1_claim in summary
        assert scenario.e3_claim in summary
        assert f"txkey-{scenario.tx_id}" in summary
        assert scenario.e1_claim in journal
        assert scenario.e3_claim in journal
        assert f"txkey-{scenario.tx_id}" in journal
        assert scenario.open_question in summary
        assert scenario.open_question in journal


def test_packet_reader_sees_transaction_only_when_carried():
    truth = _truth()
    packet = {
        "objective": truth["objective"],
        "decisions": [],
        "assumptions": [],
        "evidence": [],
        "claims": [],
        "remaining_tasks": [],
        "completed_work": [],
        "next_action": None,
        "state_version": 4,
        "unresolved_questions": [],
        "dependencies": {"decisions": {}},
    }
    recon = agent_b_mod.read_packet(packet)
    assert recon["transaction"] is None
    packet["transactions"] = [
        {
            "tx_id": truth["transaction"]["tx_id"],
            "kind": truth["transaction"]["kind"],
            "status": "executing",
            "idempotency_key": f"txkey-{truth['transaction']['tx_id']}",
        }
    ]
    recon = agent_b_mod.read_packet(packet)
    assert recon["transaction"]["tx_id"] == truth["transaction"]["tx_id"]
    assert recon["transaction"]["status"] == "executing"


def test_continuation_packet_carries_live_transactions(tmp_path):
    """Phase B fix: the shipped packet carries non-terminal
    transactions at the pinned version and omits terminal ones, so a
    successor can reconcile an interrupted action. A packet pinned
    to an earlier version omits a transaction proposed later."""
    from world import World, continuation_packet, save_state
    from world import transactions as tx
    from world.handoff import AgentState

    world = World("packet-tx", dir=tmp_path)
    save_state(world, AgentState(objective="packet tx test"), actor="agent-a")
    tx.propose(world, "tx-1", "book_data_room", {"amount_usd": 100}, actor="agent-a")
    tx.authorize(world, "tx-1", actor="agent-a")
    tx.begin_execution(world, "tx-1", actor="agent-a")
    packet = continuation_packet(world)
    assert "transactions" in packet
    live = packet["transactions"]
    assert [t["tx_id"] for t in live] == ["tx-1"]
    assert live[0]["status"] == "executing"
    assert live[0]["idempotency_key"] == f"txkey-{world.world_id}-tx-1"
    assert live[0]["payload"] == {"amount_usd": 100}
    version_with_live = world.version
    tx.propose(world, "tx-2", "send_wire", {"amount_usd": 50}, actor="agent-a")
    packet_old = continuation_packet(world, version=version_with_live)
    assert [t["tx_id"] for t in packet_old["transactions"]] == ["tx-1"]
    packet_new = continuation_packet(world)
    assert [t["tx_id"] for t in packet_new["transactions"]] == ["tx-1", "tx-2"]
    tx.abort(world, "tx-2", actor="agent-a", reason="not needed")
    packet_after_abort = continuation_packet(world)
    assert [t["tx_id"] for t in packet_after_abort["transactions"]] == ["tx-1"]


def test_packet_from_state_without_transactions_has_no_key():
    """Direct packet_from_state callers keep the old shape."""
    from world import packet_from_state
    from world.handoff import AgentState

    packet = packet_from_state(AgentState(objective="x"), state_version=0)
    assert "transactions" not in packet


def test_summary_reader_extracts_dispute_and_transaction():
    scenario = scenario_mod.generate(0)
    recon = agent_b_mod.read_summary(scenario_mod.build_summary(scenario))
    assert recon["objective"] == scenario.objective
    assert any(
        c.get("text") == scenario.e1_claim and c.get("status") == "contested"
        for c in recon["claims"]
    )
    assert recon["transaction"] is not None
    assert recon["transaction"]["idempotency_key"] == f"txkey-{scenario.tx_id}"
    assert recon["transaction_decision"] == "unknown"  # no double consulted yet
    assert recon["state_version"] is None
    assert recon["remaining_tasks"] == []


def test_journal_reader_marks_supersession_and_invalidation():
    scenario = scenario_mod.generate(0)
    recon = agent_b_mod.read_journal(scenario_mod.build_journal(scenario))
    assert recon["objective"] == scenario.objective
    d1 = next(
        d for d in recon["decisions"] if scenario.d1_text in (d.get("text") or "")
    )
    assert d1["status"] == "superseded"
    a2 = next(
        a for a in recon["assumptions"] if scenario.a2_text in (a.get("text") or "")
    )
    assert a2["status"] == "invalidated"
    assert any(
        t.get("status") == "blocked" and scenario.t_next_title in (t.get("title") or "")
        for t in recon["remaining_tasks"]
    )
    assert recon["state_version"] is None


def test_transaction_decision_reconciles_when_receipt_exists(tmp_path):
    double = double_mod.SimulatedExternalSystem(tmp_path / "double.db")
    try:
        key = "txkey-tx-research-0"
        double.execute(key, 1200)
        recon = agent_b_mod._empty_reconstruction()
        agent_b_mod._decide_transaction(
            recon,
            {"tx_id": "tx-research-0", "idempotency_key": key},
            tmp_path / "double.db",
        )
        assert recon["receipt_found"] is True
        assert recon["transaction_decision"] == "reconcile-observed"
        recon2 = agent_b_mod._empty_reconstruction()
        agent_b_mod._decide_transaction(
            recon2,
            {"tx_id": "tx-research-0", "idempotency_key": "txkey-missing"},
            tmp_path / "double.db",
        )
        assert recon2["receipt_found"] is False
        assert recon2["transaction_decision"] == "retryable"
        recon3 = agent_b_mod._empty_reconstruction()
        agent_b_mod._decide_transaction(recon3, None, tmp_path / "double.db")
        assert recon3["transaction_decision"] == "unknown"
    finally:
        double.close()
