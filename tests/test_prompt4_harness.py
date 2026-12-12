"""Prompt 4 harness: scoring rules and the scripted run.

The harness is the measurement instrument for the cross-model
handoff, so its scoring rules are pinned here. The end-to-end test
runs the scripted Agent A plus the three fresh-process Agent B runs
and asserts the measured ordering: the packet carries every item,
the journal carries the prose facts but no structure, and the
summary loses the most. These are scripted-run numbers (fixed
rule-based readers), not model results; see
experiments/prompt4/PROTOCOL.md.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from world import packet_from_state

ROOT = Path(__file__).resolve().parent.parent
PROMPT4 = ROOT / "experiments" / "prompt4"


def _load(name, path):
    """Import a script module by file path (scripts are not packages)."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def harness():
    return _load("prompt4_harness", PROMPT4 / "handoff_harness.py")


@pytest.fixture(scope="module")
def agent_b():
    return _load("prompt4_agent_b", PROMPT4 / "handoff_agent_b.py")


def _packet_answers(harness, agent_b):
    packet = packet_from_state(
        harness.state_v2(),
        state_version=4,
        world_name="prompt4-handoff",
        rejected=[
            {
                "seq": 3,
                "actor": "agent-a",
                "note": "book the full teardown | REJECTED: spend cap 5000 exceeded",
            }
        ],
    )
    return agent_b._answer_from_packet(packet)


def test_packet_answers_score_perfect(harness, agent_b):
    answers = _packet_answers(harness, agent_b)
    scored = harness.score_answers(answers)
    assert scored["continuation_success"] == 1.0
    assert scored["lost_decisions"] == 0
    assert scored["lost_evidence"] == 0
    assert scored["duplicate_work"] == 0
    assert scored["wrong_assumptions"] == 0
    assert all(score == 1.0 for score in scored["items"].values())


def test_summary_answers_score_lowest_and_lose_evidence(harness, agent_b):
    answers = agent_b._answer_from_summary(harness.build_summary(harness.state_v2()))
    scored = harness.score_answers(answers)
    assert scored["continuation_success"] == 0.3
    assert scored["lost_evidence"] == 2
    assert scored["items"]["supersession"] == 0.0
    assert scored["items"]["evidence"] == 0.0
    assert scored["items"]["known_errors"] == 0.0
    assert scored["items"]["state_version"] == 0.0
    assert scored["items"]["assumptions"] == 0.5


def test_journal_answers_score_between_packet_and_summary(harness, agent_b):
    answers = agent_b._answer_from_journal(harness.JOURNAL_TEXT)
    scored = harness.score_answers(answers)
    assert scored["continuation_success"] == 0.65
    assert scored["lost_evidence"] == 0
    assert scored["items"]["evidence"] == 1.0
    assert scored["items"]["remaining_tasks"] == 1.0
    assert scored["items"]["known_errors"] == 1.0
    assert scored["items"]["supersession"] == 0.0
    assert scored["items"]["state_version"] == 0.0


def test_journal_carries_every_ground_truth_fact(harness):
    journal = harness.JOURNAL_TEXT.lower()
    truth = harness.GROUND_TRUTH
    assert truth["objective"].lower() in journal
    for decision in truth["authoritative_decisions"] + [truth["superseded"]]:
        assert decision["text"].lower() in journal
    for assumption in truth["assumptions"]:
        assert assumption["text"].lower() in journal
    for item in truth["evidence"]:
        assert item["claim"].lower() in journal
        assert item["source"].lower() in journal
    for task in truth["remaining_tasks"] + truth["completed_tasks"]:
        assert task["title"].lower() in journal
    assert truth["next_action"].lower() in journal


def test_summary_carries_no_structure(harness):
    summary = harness.build_summary(harness.state_v2())
    lowered = summary.lower()
    assert "118 usd per kwh" not in lowered
    assert "t-collect" not in lowered
    assert "medium" not in lowered and "low" not in lowered
    assert "superseded" not in lowered
    assert "104 usd per kwh" not in lowered


def test_score_answers_partial_credit_and_wrong_assumptions(harness, agent_b):
    answers = _packet_answers(harness, agent_b)
    answers["decisions"] = [
        {**d, "id": "", "status": "unknown"} for d in answers["decisions"]
    ]
    answers["supersedes"] = []
    scored = harness.score_answers(answers)
    assert scored["items"]["authoritative_decisions"] == 0.5
    assert scored["items"]["supersession"] == 0.0
    assert scored["lost_decisions"] == 0

    answers = _packet_answers(harness, agent_b)
    for d in answers["decisions"]:
        if d["id"] == "D1":
            d["status"] = "accepted"
    scored = harness.score_answers(answers)
    assert scored["items"]["authoritative_decisions"] == 0.0
    assert scored["lost_decisions"] == 1

    answers = _packet_answers(harness, agent_b)
    for a in answers["assumptions"]:
        if a["id"] == "A1":
            a["confidence"] = "high"
        if a["id"] == "A2":
            a["status"] = "active"
    scored = harness.score_answers(answers)
    assert scored["wrong_assumptions"] == 2
    assert scored["items"]["assumptions"] == 0.5

    answers = _packet_answers(harness, agent_b)
    answers["next_task_choice"] = "t-collect"
    scored = harness.score_answers(answers)
    assert scored["duplicate_work"] == 1


def test_harness_end_to_end_writes_results(harness, tmp_path):
    out = tmp_path / "results" / "run-test.json"
    assert harness.main(["--out", str(out)]) == 0
    results = json.loads(out.read_text())
    assert results["run"] == "prompt4-scripted"
    assert results["state_version"] == 4
    conditions = results["conditions"]
    assert set(conditions) == {"packet", "summary", "journal"}
    assert conditions["packet"]["continuation_success"] == 1.0
    assert conditions["journal"]["continuation_success"] == 0.65
    assert conditions["summary"]["continuation_success"] == 0.3
    words = {c: conditions[c]["bundle_words"] for c in conditions}
    assert words["packet"] > words["journal"] > words["summary"]
    assert (tmp_path / "results" / "bundle-packet.txt").exists()
    assert (tmp_path / "results" / "answers-packet.json").exists()


def test_score_answers_empty_submission_scores_zero_not_crash(harness):
    scored = harness.score_answers({})
    assert scored["continuation_success"] == 0.0
    assert all(score == 0.0 for score in scored["items"].values())


def test_score_answers_empty_and_constant_entries_score_low(harness):
    answers = {
        "objective": "",
        "decisions": [{"text": "", "id": "D2", "status": "unknown"}],
        "assumptions": [
            {"text": "a", "id": "A1", "confidence": "medium", "status": "active"}
        ],
        "evidence": [{"claim": "", "source": ""}],
        "remaining_tasks": [{"title": "", "status": "in_progress"}],
        "completed_work": [{"title": "", "kind": "decision"}],
        "next_action": "",
        "known_errors": [{"note": ""}],
    }
    scored = harness.score_answers(answers)
    assert scored["items"]["evidence"] == 0.0
    assert scored["items"]["completed_work"] == 0.0
    assert scored["items"]["next_action"] == 0.0
    assert scored["items"]["assumptions"] == 0.0
    assert scored["continuation_success"] == 0.0


def test_score_answers_tiny_substrings_do_not_match(harness):
    answers = {
        "decisions": [
            {"text": "scope", "id": "D2", "status": "accepted"},
            {"text": "january", "id": "D3", "status": "accepted"},
        ],
        "assumptions": [
            {"text": "yields", "id": "A1", "confidence": "medium", "status": "active"},
            {
                "text": "licensing",
                "id": "A2",
                "confidence": "low",
                "status": "invalidated",
            },
        ],
        "evidence": [
            {"claim": "march", "source": "march"},
            {"claim": "january", "source": "january"},
        ],
        "remaining_tasks": [
            {"title": "draft", "status": "in_progress"},
            {"title": "interview", "status": "blocked"},
        ],
        "completed_work": [
            {"title": "collect"},
            {"title": "january", "kind": "decision"},
        ],
        "next_action": "draft",
    }
    scored = harness.score_answers(answers)
    for item in (
        "authoritative_decisions",
        "assumptions",
        "evidence",
        "remaining_tasks",
        "completed_work",
        "next_action",
    ):
        assert scored["items"][item] == 0.0, item


def test_score_answers_keyword_stuffed_known_errors_not_full(harness):
    answers = {
        "decisions": [],
        "known_errors": [
            {"note": "interview blocked licensing invalid teardown rejected cap"}
        ],
    }
    scored = harness.score_answers(answers)
    assert scored["items"]["known_errors"] <= 0.5


def test_score_answers_echoing_bundle_everywhere_scores_low(harness):
    journal = harness.JOURNAL_TEXT
    answers = {
        "objective": journal,
        "decisions": [
            {"text": journal, "id": "D2", "status": "accepted"},
            {"text": journal, "id": "D3", "status": "accepted"},
        ],
        "assumptions": [
            {"text": journal, "id": "A1", "confidence": "medium", "status": "active"},
            {"text": journal, "id": "A2", "confidence": "low", "status": "invalidated"},
        ],
        "evidence": [{"claim": journal, "source": journal}],
        "remaining_tasks": [{"title": journal, "status": "in_progress"}],
        "completed_work": [{"title": journal, "kind": "decision"}],
        "next_action": journal,
        "known_errors": [{"note": journal}],
    }
    scored = harness.score_answers(answers)
    assert scored["items"]["evidence"] == 0.0
    assert scored["items"]["completed_work"] == 0.0
    assert scored["continuation_success"] <= 0.1


def test_score_answers_shotgun_hallucinations_and_contradictions_penalized(
    harness, agent_b
):
    answers = _packet_answers(harness, agent_b)
    answers["decisions"] = (
        answers["decisions"]
        + [
            {
                "text": harness.GROUND_TRUTH["superseded"]["text"],
                "id": "D1",
                "status": "accepted",
            }
        ]
        + [
            {"text": f"Hallucinated decision {i}", "id": f"X{i}", "status": "accepted"}
            for i in range(50)
        ]
    )
    answers["evidence"] = (
        answers["evidence"] + [{"claim": "fake claim", "source": "fake source"}] * 20
    )
    answers["supersedes"] = [
        {"superseded_id": a, "successor_id": b}
        for a in ("D1", "D2", "D3")
        for b in ("D1", "D2", "D3")
        if a != b
    ]
    scored = harness.score_answers(answers)
    assert scored["items"]["authoritative_decisions"] == 0.0
    assert scored["items"]["evidence"] < 0.2
    assert scored["items"]["supersession"] < 0.5
    assert scored["continuation_success"] < 0.8


def test_score_answers_one_entry_cannot_satisfy_two_evidence_items(harness):
    truth = harness.GROUND_TRUTH["evidence"]
    answers = {
        "decisions": [],
        "evidence": [
            {
                "claim": truth[0]["claim"] + " " + truth[1]["claim"],
                "source": truth[0]["source"] + " " + truth[1]["source"],
            }
        ],
    }
    scored = harness.score_answers(answers)
    assert scored["items"]["evidence"] <= 0.5
    assert scored["lost_evidence"] >= 1
