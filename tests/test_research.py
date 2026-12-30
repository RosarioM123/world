"""Prompt 6 investment research pilot: workflow helpers over handoff state.

Acceptance tests for the research workflow the prompt names: start a
research project, collect evidence, evaluate assumptions, challenge
the thesis, approve decisions as a human, resume in a fresh process,
and flag everything new evidence affects. The pilot company is
fictional and every figure in the demo scenario is illustrative;
these tests pin the workflow mechanics, not investment conclusions.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from world import AgentState, Decision, Evidence, Task, load_state, save_state
from world.handoff import Assumption, validate_state
from world.research import (
    affected_by_evidence,
    approve_decision,
    new_research_project,
    thesis_challenge_report,
)


def _world_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))


def _project_state() -> AgentState:
    return new_research_project(
        company="Harborline Renewables (fictional)",
        objective="Decide whether to initiate coverage with a buy-equivalent stance",
        research_questions=[
            "Is the order backlog real or concentrated in one customer?",
            "Can the battery line scale without new capital?",
        ],
        thesis="Initiate coverage with a buy-equivalent stance",
        thesis_rationale="Illustrative backlog growth plus a funded scale-up plan.",
        bull_case="Backlog converts at the illustrative rate and margins expand.",
        bear_case="The largest customer delays and the line needs new capital.",
        valuation=(
            "Illustrative DCF value of $18 per share against a $14 price.",
            "valuation/dcf-v1.xlsx (local file, reference only)",
        ),
        tasks=[
            Task(
                title="Verify the backlog customer by customer",
                id="t-backlog",
                status="in_progress",
                owner="agent-collector",
                serves=["bull-case", "bear-case"],
            ),
            Task(
                title="Check the scale-up funding plan",
                id="t-funding",
                status="proposed",
                owner="agent-collector",
                serves=["thesis"],
            ),
            Task(
                title="Write the initiation note",
                id="t-note",
                status="proposed",
                owner="agent-evaluator",
                depends_on=["t-backlog", "t-funding"],
                serves=["thesis"],
            ),
        ],
    )


def test_new_research_project_builds_valid_state():
    state = _project_state()
    validate_state(state)
    assert state.objective.startswith("Research Harborline Renewables")
    thesis = [d for d in state.decisions if d.id == "thesis"]
    assert len(thesis) == 1
    assert thesis[0].status == "proposed"
    assert thesis[0].text.startswith("Initiate coverage")
    kinds = {a.id: a.text for a in state.assumptions}
    assert kinds["bull-case"].startswith("Bull case:")
    assert kinds["bear-case"].startswith("Bear case:")
    valuation = [e for e in state.evidence if e.id == "valuation-1"]
    assert len(valuation) == 1
    assert valuation[0].kind == "valuation"
    assert valuation[0].source.endswith("(local file, reference only)")
    assert state.open_questions[0].startswith("Is the order backlog")
    assert {t.id for t in state.tasks} == {"t-backlog", "t-funding", "t-note"}


def test_task_serves_must_resolve(tmp_path, monkeypatch):
    _world_dir(tmp_path, monkeypatch)
    bad = _project_state()
    bad.tasks.append(
        Task(title="Orphaned check", id="t-orphan", serves=["no-such-decision"])
    )
    with pytest.raises(ValueError, match="unknown decision or assumption"):
        save_state("research-serves-bad", bad, actor="agent-collector")


def test_task_serves_roundtrip_and_old_state_loads(tmp_path, monkeypatch):
    _world_dir(tmp_path, monkeypatch)
    saved = _project_state()
    save_state("research-serves", saved, actor="agent-collector")
    loaded = load_state("research-serves")
    assert loaded == saved
    assert loaded.tasks[0].serves == ["bull-case", "bear-case"]

    old = AgentState.from_dict(
        {
            "objective": "Old state",
            "tasks": [{"title": "Pre-serves task", "id": "t-old", "status": "done"}],
        }
    )
    assert old.tasks[0].serves == []
    validate_state(old)


def test_approve_decision_proposed_to_accepted_and_pure():
    state = _project_state()
    approved = approve_decision(state, "thesis")
    assert approved.decisions[0].status == "accepted"
    assert state.decisions[0].status == "proposed"
    assert approved is not state
    assert approved.decisions[0].text == state.decisions[0].text


def test_approve_decision_rejects_unknown_and_non_proposed():
    state = _project_state()
    with pytest.raises(KeyError, match="no-such"):
        approve_decision(state, "no-such")
    accepted = approve_decision(state, "thesis")
    with pytest.raises(ValueError, match="not proposed"):
        approve_decision(accepted, "thesis")


def _impact_state() -> AgentState:
    state = _project_state()
    state.evidence.append(
        Evidence(
            claim="Illustrative filing shows the largest customer delayed.",
            source="filing/10q-illustrative.txt (reference only)",
            id="ev-delay",
            kind="document",
        )
    )
    state.assumptions.append(
        Assumption(
            text="The largest customer pays on schedule.",
            id="a-schedule",
            confidence="high",
            status="active",
            validated_by="ev-delay",
        )
    )
    state.decisions.append(
        Decision(
            text="Treat the backlog as firm.",
            rationale="Customer confirmed schedule in the illustrative filing.",
            id="d-backlog-firm",
            status="accepted",
            evidence_ids=["ev-delay"],
        )
    )
    state.decisions.append(
        Decision(
            text="Treat the backlog as firm, revised down.",
            rationale="Delay changes the read.",
            id="d-backlog-revised",
            status="proposed",
            supersedes="d-backlog-firm",
            evidence_ids=["ev-delay"],
        )
    )
    state.tasks.append(
        Task(
            title="Re-run the backlog model",
            id="t-remodel",
            status="proposed",
            owner="agent-evaluator",
            serves=["d-backlog-firm", "a-schedule"],
        )
    )
    state.tasks.append(
        Task(
            title="Draft the revised note section",
            id="t-redraft",
            status="proposed",
            owner="agent-evaluator",
            depends_on=["t-remodel"],
        )
    )
    state.tasks.append(
        Task(
            title="Check the remodel inputs",
            id="t-inputs",
            status="proposed",
            owner="agent-evaluator",
            parent_id="t-remodel",
        )
    )
    return state


def test_affected_by_evidence_direct_and_transitive():
    state = _impact_state()
    impact = affected_by_evidence(state, "ev-delay")
    assert {d.id for d in impact["decisions"]} == {
        "d-backlog-firm",
        "d-backlog-revised",
    }
    assert {a.id for a in impact["assumptions"]} == {"a-schedule"}
    assert {t.id for t in impact["tasks"]} == {
        "t-remodel",
        "t-redraft",
        "t-inputs",
    }


def test_affected_by_evidence_valuation_reaches_thesis():
    # Pin updated Day 31 10am: the old pin asserted the valuation
    # evidence was unreferenced, which was the bug; the builder now
    # links it to the thesis, so impact reaches the thesis and the
    # tasks serving it.
    state = _impact_state()
    impact = affected_by_evidence(state, "valuation-1")
    assert [d.id for d in impact["decisions"]] == ["thesis"]
    assert impact["assumptions"] == []
    assert {t.id for t in impact["tasks"]} == {"t-funding", "t-note"}


def test_affected_by_evidence_unknown_id_raises():
    with pytest.raises(KeyError, match="ev-nope"):
        affected_by_evidence(_impact_state(), "ev-nope")


def test_thesis_challenge_report_flags_weak_spots():
    state = _project_state()
    state.assumptions.append(
        Assumption(
            text="Nobody checked the funding plan.",
            id="a-unchecked",
            confidence="low",
            status="active",
        )
    )
    state.tasks.append(Task(title="Blocked check", id="t-blocked", status="blocked"))
    report = thesis_challenge_report(state)
    # Pin updated Day 31 10am: the thesis used to read no_evidence
    # because the builder left its valuation evidence unlinked.
    assert report["unsupported_decisions"] == []
    assert report["proposed_decisions"] == ["thesis"]
    assert report["low_confidence_assumptions"] == ["a-unchecked"]
    assert report["invalidated_assumptions"] == []
    assert report["open_questions"] == list(state.open_questions)
    assert report["blocked_tasks"] == ["t-blocked"]


def test_thesis_challenge_report_clean_state_is_quiet():
    state = AgentState(
        objective="Clean research",
        decisions=[
            Decision(
                text="Hold.",
                id="d-hold",
                status="accepted",
                evidence_ids=["ev-1"],
            )
        ],
        evidence=[Evidence(claim="Cited.", id="ev-1", kind="document")],
        assumptions=[
            Assumption(
                text="Checked.",
                id="a-1",
                confidence="high",
                status="validated",
                validated_by="ev-1",
            )
        ],
    )
    report = thesis_challenge_report(state)
    assert report["unsupported_decisions"] == []
    assert report["proposed_decisions"] == []
    assert report["low_confidence_assumptions"] == []
    assert report["invalidated_assumptions"] == []
    assert report["open_questions"] == []
    assert report["blocked_tasks"] == []


def test_research_workflow_roundtrip_through_world(tmp_path, monkeypatch):
    _world_dir(tmp_path, monkeypatch)
    save_state("research-pilot", _project_state(), actor="agent-collector")

    evaluator = load_state("research-pilot")
    evaluator.evidence.append(
        Evidence(
            claim="Illustrative filing shows the largest customer delayed.",
            source="filing/10q-illustrative.txt (reference only)",
            id="ev-delay",
            kind="document",
        )
    )
    evaluator.assumptions.append(
        Assumption(
            text="The largest customer pays on schedule.",
            id="a-schedule",
            confidence="high",
            status="active",
            validated_by="ev-delay",
        )
    )
    evaluator.tasks[0].status = "done"
    save_state("research-pilot", evaluator, actor="agent-evaluator")

    challenger = load_state("research-pilot")
    report = thesis_challenge_report(challenger)
    assert report["proposed_decisions"] == ["thesis"]
    impact = affected_by_evidence(challenger, "ev-delay")
    assert {a.id for a in impact["assumptions"]} == {"a-schedule"}
    assert impact["decisions"] == []

    approved = approve_decision(challenger, "thesis")
    save_state(
        "research-pilot", approved, actor="human-reviewer", note="human approved thesis"
    )
    final = load_state("research-pilot")
    assert final.decisions[0].status == "accepted"
    assert final.tasks[0].status == "done"


ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "demo"


def test_pilot_demo_end_to_end_and_fresh_process_resume(tmp_path, monkeypatch):
    """The scripted pilot runs end to end and a fresh process resumes it.

    Runs demo/research_pilot.py and demo/research_pilot_resume.py as
    subprocesses with an isolated demo dir and results path, so the
    recorded run in experiments/research-pilot/results/ is untouched.
    Asserts the protocol's measurements: seqs 1 to 5, the ev-delay
    and ev-confirm impact sets, the weakened thesis, and the resume
    answers, all read from the world file at runtime.
    """
    demo_dir = tmp_path / "demo-data"
    results = tmp_path / "run.json"
    env = dict(os.environ)
    env["WORLD_DEMO_DIR"] = str(demo_dir)
    env["WORLD_PILOT_RESULTS"] = str(results)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    pilot = subprocess.run(
        [sys.executable, str(DEMO / "research_pilot.py")],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert pilot.returncode == 0, pilot.stdout + pilot.stderr
    assert "committed seq 5: new evidence ev-delay recorded" in pilot.stdout
    assert "verify() inside the pilot: True" in pilot.stdout
    run = json.loads(results.read_text(encoding="utf-8"))
    assert run["seqs"] == {
        "start": 1,
        "evaluate": 2,
        "challenge": 3,
        "approve": 4,
        "new_evidence": 5,
    }
    assert run["ev_delay_impact"] == {
        "decisions": ["d-delay"],
        "assumptions": [],
        "tasks": ["t-remodel", "t-redraft"],
    }
    assert run["ev_confirm_impact"] == {
        "decisions": ["d-thesis-v2"],
        "assumptions": ["a-schedule"],
        "tasks": [],
    }
    assert run["final_challenge_report"]["unsupported_decisions"] == [
        {
            "decision_id": "d-thesis-v2",
            "kind": "weakened_by_invalidated_assumption",
        }
    ]
    assert run["verify"] is True

    resume = subprocess.run(
        [sys.executable, str(DEMO / "research_pilot_resume.py")],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert resume.returncode == 0, resume.stdout + resume.stderr
    assert "d-thesis-v2 [accepted]" in resume.stdout
    assert "weakened_by_invalidated_assumption" in resume.stdout
    assert "tasks: ['t-remodel', 't-redraft']" in resume.stdout
    assert "Price the initiation note against the revised thesis" in resume.stdout
    assert "Packet state version: 5" in resume.stdout


def test_active_assumption_with_dangling_validator_is_flagged():
    # Naming a validator is a claim of support. When that evidence
    # is missing or non-supporting, an active assumption appeared
    # nowhere in the report even though freshness triggers on it.
    for evidence, validated_by in [
        ([], "gone"),
        ([Evidence(claim="no", id="e1", stance="contradicts")], "e1"),
        ([Evidence(claim="ctx", id="e1", stance="context")], "e1"),
    ]:
        state = AgentState(
            objective="o",
            evidence=evidence,
            assumptions=[
                Assumption(
                    text="a", id="a1", status="active", validated_by=validated_by
                )
            ],
        )
        assert thesis_challenge_report(state)["unsupported_assumptions"] == ["a1"]
    # Active with no validator named is ordinary undefended work,
    # and active with a supporting validator is fine: neither flags.
    for evidence, validated_by in [
        ([], None),
        ([Evidence(claim="yes", id="e1", stance="supports")], "e1"),
    ]:
        state = AgentState(
            objective="o",
            evidence=evidence,
            assumptions=[
                Assumption(
                    text="a", id="a1", status="active", validated_by=validated_by
                )
            ],
        )
        assert thesis_challenge_report(state)["unsupported_assumptions"] == []


def test_thesis_challenge_report_rejects_duplicate_ids():
    # Duplicate ids repeated the same id as separate report rows.
    states = [
        AgentState(
            objective="o",
            decisions=[
                Decision(text="a", id="d1", status="proposed"),
                Decision(text="b", id="d1", status="proposed"),
            ],
        ),
        AgentState(
            objective="o",
            assumptions=[
                Assumption(text="a", id="a1", confidence="low"),
                Assumption(text="b", id="a1", confidence="low"),
            ],
        ),
        AgentState(
            objective="o",
            tasks=[
                Task(title="a", id="t1", status="blocked"),
                Task(title="b", id="t1", status="blocked"),
            ],
        ),
    ]
    for state in states:
        with pytest.raises(ValueError, match="duplicate .* id"):
            thesis_challenge_report(state)


def test_new_research_project_rejects_invisible_only_fields():
    # Zero-width/BOM/control-only values are empty to a reader;
    # str.strip alone let them through the must-not-be-empty guard.
    base = {
        "company": "Acme",
        "objective": "o",
        "thesis": "t",
        "bull_case": "b",
        "bear_case": "r",
    }
    for invisible in ("\u200b", "\ufeff", "\x00\x01", " \u200b "):
        with pytest.raises(ValueError, match="must not be empty"):
            new_research_project(**{**base, "company": invisible})
    with pytest.raises(ValueError, match="must not be empty"):
        new_research_project(**base, research_questions=["\u200b"])
    with pytest.raises(ValueError, match="must not be empty"):
        new_research_project(**base, valuation=("\u200b", "model.xlsx"))
    # Visible text carrying a zero-width joiner still builds.
    state = new_research_project(**{**base, "company": "Ac\u200bme"})
    assert "Ac" in state.objective
