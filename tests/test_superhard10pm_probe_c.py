"""Day 31 22:00 adversarial probe, area C fixes.

Handoff, provenance, research, freshness, benchmarks, adapters,
producers. Each test pins a bug confirmed by a runnable repro
before the fix.
"""

import pytest

from world import World
from world.handoff import Artifact, Source, content_hash_for


@pytest.fixture()
def world(tmp_path):
    return World("probe-c", dir=tmp_path)


def test_content_hash_rejects_trailing_newline():
    digest = content_hash_for("abc")
    with pytest.raises(ValueError, match="content_hash"):
        Source(reference="x", content_hash=digest + "\n")
    with pytest.raises(ValueError, match="content_hash"):
        Artifact(location="x", content_hash=digest + "\n")
    assert Source(reference="x", content_hash=digest).content_hash == digest


def test_validate_state_rejects_two_live_revisions_in_chain():
    from world.handoff import AgentState, Claim, Decision, validate_state

    decisions = AgentState(
        objective="o",
        decisions=[
            Decision(id="d1", text="one", status="accepted"),
            Decision(id="d2", text="two", status="superseded", supersedes="d1"),
            Decision(id="d3", text="three", status="accepted", supersedes="d2"),
        ],
    )
    with pytest.raises(ValueError, match="live revision"):
        validate_state(decisions)
    claims = AgentState(
        objective="o",
        claims=[
            Claim(id="c1", text="one", status="asserted"),
            Claim(id="c2", text="two", status="superseded", supersedes="c1"),
            Claim(id="c3", text="three", status="asserted", supersedes="c2"),
        ],
    )
    with pytest.raises(ValueError, match="live revision"):
        validate_state(claims)


def test_run_simulated_ci_independent_of_task_order():
    from world.benchmarks import run_simulated, seed_tasks

    tasks = seed_tasks()
    forward = run_simulated(tasks, arms=("world",))
    reversed_run = run_simulated(list(reversed(tasks)), arms=("world",))
    assert forward["config_fingerprint"] == reversed_run["config_fingerprint"]
    assert (
        forward["arms"]["world"]["mean_score_ci95"]
        == reversed_run["arms"]["world"]["mean_score_ci95"]
    )
    for bench, report in forward["arms"]["world"]["per_bench"].items():
        assert (
            report["mean_score_ci95"]
            == reversed_run["arms"]["world"]["per_bench"][bench]["mean_score_ci95"]
        )


def test_run_simulated_coverage_prefix_task_id_cannot_bypass_validation():
    from world.benchmarks import Bench, BenchTask, run_simulated

    first = BenchTask(
        "a1", Bench.HANDOFF, "research", "Continue.", ("a",), {"decisions": ["d1"]}
    )
    spoof = BenchTask(
        "no tasks for bench z",
        Bench.HANDOFF,
        "other",
        "Continue.",
        ("a",),
        {"decisions": ["d1"]},
    )
    with pytest.raises(ValueError, match="duplicate scenario"):
        run_simulated([first, spoof], arms=("world",))
    # A partial dataset is still a legitimate instrument check.
    assert run_simulated([first], arms=("world",))["arms"]["world"]["tasks"] == 1


def test_hallucinated_marker_cannot_collide_with_truth_id():
    from world.benchmarks import Bench, BenchTask, run_simulated

    task = BenchTask(
        "t1",
        Bench.HANDOFF,
        "research",
        "Continue.",
        ("a",),
        {"decisions": ["hallucinated-t1", "hallucinated-t1-hallucinated"]},
    )
    report = run_simulated([task], arms=("summary", "full_history"))
    for arm in report["arms"].values():
        # Both arms hallucinate, so neither may score a perfect 1.0
        # by having its marker already present in ground truth.
        assert arm["per_task"]["t1"] < 1.0


def test_bench_task_deepcopy_and_pickle_roundtrip_stay_immutable():
    import copy
    import pickle

    from world.benchmarks import seed_tasks

    task = seed_tasks()[0]
    for clone in (copy.deepcopy(task), pickle.loads(pickle.dumps(task))):
        assert clone == task
        assert clone is not task
        assert clone.ground_truth is not task.ground_truth
        key = next(iter(clone.ground_truth))
        with pytest.raises(TypeError, match="immutable"):
            clone.ground_truth[key].append("x")
        with pytest.raises(TypeError, match="immutable"):
            clone.ground_truth["new"] = ["x"]


def test_bootstrap_ci_constant_input_returns_exact_value():
    from world.benchmarks import bootstrap_mean_ci

    for value in (5e-13, 0.12345678901249, 0.9999999999999):
        assert bootstrap_mean_ci([value, value, value]) == (value, value)


def test_wilson_interval_huge_counts_do_not_overflow():
    from world.benchmarks import wilson_interval

    assert wilson_interval(10**400, 10**400) == (1.0, 1.0)
    assert wilson_interval(0, 10**400) == (0.0, 0.0)
    lo, hi = wilson_interval(10**400 // 2, 10**400)
    assert lo <= 0.5 <= hi
    assert hi - lo < 1e-12


def test_simulated_drop_hash_has_no_field_boundary_collision():
    from world.benchmarks import Bench, BenchTask, _simulated_answer

    same = 0
    for i in range(50):
        a = BenchTask(
            f"t{i}:x", Bench.HANDOFF, "r", "Continue.", ("x",), {"decisions": ["y"]}
        )
        b = BenchTask(
            f"t{i}", Bench.HANDOFF, "r", "Continue.", ("x",), {"decisions": ["x:y"]}
        )
        same += ("y" in _simulated_answer(a, "world")) == (
            "x:y" in _simulated_answer(b, "world")
        )
    # With a colon-joined hash input these pairs hashed identically
    # and always shared a drop outcome (50 of 50).
    assert same < 50


def test_bench_task_id_stage_and_failure_injection_hygiene():
    from world.benchmarks import Bench, BenchTask

    base = {
        "task_id": "t1",
        "bench": Bench.HANDOFF,
        "domain": "research",
        "prompt": "Continue.",
        "stages": ("a", "b"),
        "ground_truth": {"decisions": ["d1"]},
    }
    for override in (
        {"task_id": " t1"},
        {"task_id": "t1 "},
        {"stages": ("a", "a")},
        {"stages": ("a", " a")},
        {"stages": ("a", "a ")},
        {"failure_injection": ""},
        {"failure_injection": "   "},
    ):
        with pytest.raises(ValueError):
            BenchTask(**{**base, **override})
    assert BenchTask(**base).task_id == "t1"


def test_transcript_restore_after_partial_deletion_preserves_order(world):
    from world.producers.transcript import import_transcript

    text = (
        "Agent A: Decision: first decision here.\n\n"
        "Agent A: Decision: second decision here.\n\n"
        "Agent A: Decision: third decision here.\n"
    )
    import_transcript(world, text)
    doc = world.state()
    doc["transcript"]["decisions"] = [
        {"speaker": "Other", "text": "foreign entry."},
        doc["transcript"]["decisions"][2],
    ]
    world.update(doc)
    import_transcript(world, text)
    assert [d["text"] for d in world.state()["transcript"]["decisions"]] == [
        "foreign entry.",
        "first decision here.",
        "second decision here.",
        "third decision here.",
    ]


def test_transcript_lone_surrogates_raise_clean_value_error(world):
    from world.producers.transcript import import_transcript

    with pytest.raises(ValueError, match="surrogates"):
        import_transcript(world, "Agent A: Decision: we will ship \ud800 today.")
    assert world.version == 0
    # Actor validation must not depend on whether the transcript
    # happens to parse to zero items.
    with pytest.raises(ValueError, match="surrogates"):
        import_transcript(world, "hi", actor="\ud800")
    with pytest.raises(ValueError, match="surrogates"):
        import_transcript(world, "Agent A: Decision: ship it.", actor="\ud800")


def test_letta_import_blocks_validates_existing_section(world):
    from world.adapters import LettaMemoryAdapter

    world.update(
        {
            "letta_memory_blocks": {
                "bad": {"label": "bad", "value": "toolong", "limit": 2}
            }
        }
    )
    mem = LettaMemoryAdapter(world)
    version = world.version
    with pytest.raises(ValueError, match="malformed memory block"):
        mem.import_blocks([{"label": "new", "value": "v"}])
    assert world.version == version


@pytest.mark.parametrize(
    "records",
    [
        [{"checkpoint": {"id": "a"}, "parent_checkpoint_id": "a"}],
        [{"checkpoint": {"id": "b"}, "parent_checkpoint_id": "ghost"}],
        [{"checkpoint": {"id": "c\x00d"}}],
        [
            {"checkpoint": {"id": "a"}, "parent_checkpoint_id": "b"},
            {"checkpoint": {"id": "b"}, "parent_checkpoint_id": "a"},
        ],
        [
            {"checkpoint": {"id": "a"}, "parent_checkpoint_id": "b\x00c"},
            {"checkpoint": {"id": "b"}},
        ],
    ],
)
def test_langgraph_stored_lineage_lies_rejected_on_read(world, records):
    from world.adapters import LangGraphCheckpointer

    world.update({"langgraph_checkpoints": {"t": records}})
    cp = LangGraphCheckpointer(world)
    with pytest.raises((TypeError, ValueError), match="malformed checkpoint record"):
        list(cp.list({"configurable": {"thread_id": "t"}}))
    with pytest.raises((TypeError, ValueError), match="malformed checkpoint record"):
        cp.get_tuple({"configurable": {"thread_id": "t"}})


@pytest.mark.parametrize("key", ["\x00ns", "a\x00b\x00c", "\x00", "a\x00"])
def test_langgraph_unaddressable_section_keys_rejected_on_list(world, key):
    from world.adapters import LangGraphCheckpointer

    world.update({"langgraph_checkpoints": {key: [{"checkpoint": {"id": "x"}}]}})
    cp = LangGraphCheckpointer(world)
    with pytest.raises((TypeError, ValueError)):
        list(cp.list())


def test_langgraph_occ_retry_does_not_record_ghost_parent(world):
    from world.adapters import LangGraphCheckpointer
    from world.core import ConflictError

    cp = LangGraphCheckpointer(world)
    cfg = {"configurable": {"thread_id": "t"}}
    cp.put(cfg, {"id": "c1"})
    orig_update = world.update
    fired = []

    def flaky_update(doc, **kwargs):
        if not fired:
            fired.append(True)
            orig_update({}, actor="other", note="concurrent delete")
            raise ConflictError("simulated concurrent write")
        return orig_update(doc, **kwargs)

    world.update = flaky_update
    try:
        cp.put(cfg, {"id": "c2"})
    finally:
        world.update = orig_update
    got = cp.get_tuple(cfg)
    assert got["checkpoint"]["id"] == "c2"
    assert got["parent_config"] is None
    assert [x["checkpoint"]["id"] for x in cp.list(cfg)] == ["c2"]


@pytest.mark.parametrize("bad_id", [123, "", "a\x00b"])
def test_adapter_read_paths_validate_ids_consistently(world, bad_id):
    from world.adapters import LangGraphCheckpointer, LettaMemoryAdapter

    cp = LangGraphCheckpointer(world)
    cfg = {"configurable": {"thread_id": "t", "checkpoint_id": bad_id}}
    # Empty thread and nonempty thread reject the same way.
    with pytest.raises((TypeError, ValueError), match="checkpoint_id"):
        cp.get_tuple(cfg)
    with pytest.raises((TypeError, ValueError), match="checkpoint_id"):
        list(cp.list(cfg))
    cp.put({"configurable": {"thread_id": "t"}}, {"id": "c1"})
    with pytest.raises((TypeError, ValueError), match="checkpoint_id"):
        cp.get_tuple(cfg)
    with pytest.raises((TypeError, ValueError), match="checkpoint_id"):
        list(cp.list(cfg))
    mem = LettaMemoryAdapter(world)
    with pytest.raises((TypeError, ValueError), match="block label"):
        mem.get_block(bad_id)


def test_langgraph_shared_acyclic_subdict_accepted_and_duplicated(world):
    from world.adapters import LangGraphCheckpointer

    cp = LangGraphCheckpointer(world)
    shared = {"n": 1}
    shared_list = [shared, shared]
    cp.put(
        {"configurable": {"thread_id": "t"}},
        {"id": "s1", "a": shared, "b": shared, "items": shared_list},
    )
    got = cp.get_tuple({"configurable": {"thread_id": "t"}})["checkpoint"]
    assert got["a"] == {"n": 1}
    assert got["b"] == {"n": 1}
    assert got["items"] == [{"n": 1}, {"n": 1}]
    got["a"]["n"] = 99
    assert got["b"]["n"] == 1
    # A true cycle still rejects.
    cyclic = {"id": "s2"}
    cyclic["self"] = cyclic
    with pytest.raises(ValueError, match="cycles"):
        cp.put({"configurable": {"thread_id": "t"}}, cyclic)


def test_freshness_triggers_on_direct_contradictor_and_contested_claim():
    from datetime import UTC, datetime, timedelta

    from world.freshness import reverification_triggers
    from world.handoff import AgentState, Claim, Decision, Evidence

    now = datetime(2026, 12, 11, 12, tzinfo=UTC)
    fresh = (now - timedelta(hours=1)).isoformat()
    direct = AgentState(
        objective="o",
        evidence=[
            Evidence("x", id="e1", observed_at=fresh),
            Evidence("not x", id="e2", stance="contradicts", observed_at=fresh),
        ],
        decisions=[Decision("d", id="d1", evidence_ids=["e1", "e2"])],
    )
    triggers = reverification_triggers(direct, now=now)
    assert [(t["subject_kind"], t["subject_id"], t["reason"]) for t in triggers] == [
        ("decision", "d1", "supporting evidence challenged")
    ]
    contested = AgentState(
        objective="o",
        evidence=[Evidence("x", id="e1", observed_at=fresh)],
        claims=[Claim("c", id="c1", status="contested", evidence_ids=["e1"])],
        decisions=[Decision("d", id="d1", claim_ids=["c1"])],
    )
    triggers = reverification_triggers(contested, now=now)
    assert triggers
    assert any("d1" in t["decision_ids"] for t in triggers)
    assert any(t["reason"] == "claim contested or disputed" for t in triggers)


def test_provenance_rejects_duplicate_evidence_and_claim_ids(tmp_path):
    from world.handoff import AgentState, Assumption, Claim, Decision, Evidence
    from world.provenance import (
        evidence_for_assumption,
        explain_decision,
        unsupported_conclusions,
    )

    def plant(name, state):
        w = World(name, dir=tmp_path / name)
        w.update({"handoff": state.to_dict()}, actor="planter")
        return w

    for label, evs in [
        (
            "sup-first",
            [Evidence("sup", id="e1"), Evidence("con", id="e1", stance="contradicts")],
        ),
        (
            "con-first",
            [Evidence("con", id="e1", stance="contradicts"), Evidence("sup", id="e1")],
        ),
    ]:
        w = plant(
            label,
            AgentState(
                objective="o",
                evidence=evs,
                decisions=[Decision("d", id="d1", evidence_ids=["e1"])],
                assumptions=[Assumption("a", id="a1", validated_by="e1")],
            ),
        )
        with pytest.raises(ValueError, match="duplicate evidence id"):
            unsupported_conclusions(w)
        with pytest.raises(ValueError, match="duplicate evidence id"):
            explain_decision(w, "d1")
        with pytest.raises(ValueError, match="duplicate evidence id"):
            evidence_for_assumption(w, "a1")
    for label, claims in [
        (
            "live-first",
            [
                Claim("live", id="c1", evidence_ids=["e1"]),
                Claim("dead", id="c1", status="retracted", evidence_ids=["e1"]),
            ],
        ),
        (
            "dead-first",
            [
                Claim("dead", id="c1", status="retracted", evidence_ids=["e1"]),
                Claim("live", id="c1", evidence_ids=["e1"]),
            ],
        ),
    ]:
        w = plant(
            label,
            AgentState(
                objective="o",
                evidence=[Evidence("x", id="e1")],
                claims=claims,
                decisions=[Decision("d", id="d1", claim_ids=["c1"])],
            ),
        )
        with pytest.raises(ValueError, match="duplicate claim id"):
            unsupported_conclusions(w)
        with pytest.raises(ValueError, match="duplicate claim id"):
            explain_decision(w, "d1")


def test_provenance_corrupt_handoff_snapshot_raises_not_removal(world, tmp_path):
    from world import save_state
    from world.handoff import AgentState, Decision
    from world.provenance import explain_decision, reconstruct_provenance

    state = AgentState(objective="o", decisions=[Decision("d", id="d1")])
    save_state(world, state, actor="a")
    world.update({"handoff": "corrupt-string"}, actor="b")
    save_state(world, state, actor="c")
    with pytest.raises(TypeError, match="handoff"):
        reconstruct_provenance(world)
    with pytest.raises(TypeError, match="handoff"):
        explain_decision(world, "d1")
    # Pinned before the corrupt version still answers.
    assert reconstruct_provenance(world, version=1)["decisions"]["d1"]["present"]
    # An absent handoff key still means removal, not corruption.
    other = World("absent", dir=tmp_path / "absent")
    save_state(other, state, actor="a")
    other.update({}, actor="b")
    record = reconstruct_provenance(other)["decisions"]["d1"]
    assert record["removed_seqs"] == [2]
    assert not record["present"]


@pytest.mark.parametrize("stance", ["context", "contradicts"])
def test_freshness_no_duplicate_decision_trigger_for_nonsupporting_direct(stance):
    from datetime import UTC, datetime, timedelta

    from world.freshness import reverification_triggers
    from world.handoff import AgentState, Claim, Decision, Evidence

    now = datetime(2026, 12, 11, 12, tzinfo=UTC)
    fresh = (now - timedelta(hours=1)).isoformat()
    stale = (now - timedelta(days=30)).isoformat()
    state = AgentState(
        objective="o",
        evidence=[
            Evidence("old", id="e1", observed_at=stale, valid_until=stale),
            Evidence("side", id="e2", stance=stance, observed_at=fresh),
        ],
        claims=[Claim("c", id="c1", evidence_ids=["e1"])],
        decisions=[Decision("d", id="d1", evidence_ids=["e2"], claim_ids=["c1"])],
    )
    triggers = reverification_triggers(state, now=now)
    assert [(t["subject_kind"], t["subject_id"]) for t in triggers] == [("claim", "c1")]
    assert triggers[0]["decision_ids"] == ["d1"]
    # A missing direct citation is new information: decision emits.
    state.decisions[0].evidence_ids = ["ghost"]
    triggers = reverification_triggers(state, now=now)
    assert ("decision", "d1") in [
        (t["subject_kind"], t["subject_id"]) for t in triggers
    ]


def test_freshness_empty_cited_id_missing_despite_anonymous_evidence():
    from datetime import UTC, datetime, timedelta

    from world.freshness import reverification_triggers
    from world.handoff import AgentState, Claim, Evidence

    now = datetime(2026, 12, 11, 12, tzinfo=UTC)
    fresh = (now - timedelta(hours=1)).isoformat()
    with_anon = AgentState(
        objective="o",
        evidence=[Evidence("anon", observed_at=fresh)],
        claims=[Claim("c", id="c1", evidence_ids=[""])],
    )
    without = AgentState(objective="o", claims=[Claim("c", id="c1", evidence_ids=[""])])
    assert reverification_triggers(with_anon, now=now) == reverification_triggers(
        without, now=now
    )
    trigger = reverification_triggers(with_anon, now=now)[0]
    assert trigger["reason"] == "supporting evidence missing"
    assert trigger["missing_evidence_ids"] == [""]


@pytest.mark.parametrize(
    "kind", ["model output", "model  output", "model\toutput", " model \n output "]
)
def test_classify_evidence_collapses_whitespace_runs(kind):
    from world.handoff import Evidence
    from world.provenance import classify_evidence

    assert classify_evidence(Evidence("x", kind=kind)) == "model_interpretation"


@pytest.mark.parametrize(
    "label,match",
    [("branch", "successors"), ("cycle", "cycle"), ("self", "itself|cycle")],
)
def test_explain_decision_rejects_branch_cycle_self(tmp_path, label, match):
    from world.handoff import AgentState, Decision
    from world.provenance import explain_decision

    shapes = {
        "branch": [
            Decision("old", id="d1", status="superseded"),
            Decision("a", id="d2", status="proposed", supersedes="d1"),
            Decision("b", id="d3", status="proposed", supersedes="d1"),
        ],
        "cycle": [
            Decision("a", id="d1", supersedes="d2"),
            Decision("b", id="d2", supersedes="d1"),
        ],
        "self": [Decision("a", id="d1", supersedes="d1")],
    }
    w = World(label, dir=tmp_path / label)
    w.update(
        {"handoff": AgentState(objective="o", decisions=shapes[label]).to_dict()},
        actor="p",
    )
    with pytest.raises(ValueError, match=match):
        explain_decision(w, "d1")


def test_freshness_now_with_none_utcoffset_is_naive_value_error():
    from datetime import datetime, tzinfo

    from world.freshness import evidence_freshness, reverification_triggers
    from world.handoff import AgentState, Evidence

    class BadTZ(tzinfo):
        def utcoffset(self, dt):
            return None

        def tzname(self, dt):
            return "X"

        def dst(self, dt):
            return None

    state = AgentState(
        objective="o",
        evidence=[Evidence("x", id="e1", observed_at="2026-12-11T11:00:00+00:00")],
    )
    bad_now = datetime(2026, 12, 11, 12, tzinfo=BadTZ())
    with pytest.raises(ValueError, match="UTC offset"):
        evidence_freshness(state, now=bad_now)
    with pytest.raises(ValueError, match="UTC offset"):
        reverification_triggers(state, now=bad_now)


def test_c3_mutated_string_fields_not_char_split():
    from world.handoff import (
        AgentState,
        Claim,
        Decision,
        Task,
        packet_from_state,
        project_state,
    )

    state = AgentState(objective="o", open_questions=["real?"])
    state.open_questions = "abc"
    with pytest.raises(TypeError, match="open_questions"):
        project_state(state)
    with pytest.raises(TypeError, match="open_questions"):
        packet_from_state(state, state_version=1)

    state = AgentState(
        objective="o",
        decisions=[Decision("d", id="d1")],
        claims=[Claim("c", id="c1")],
        tasks=[Task("a", id="t1"), Task("b", id="t2")],
    )
    state.decisions[0].evidence_ids = "e1"
    with pytest.raises(TypeError, match="evidence_ids"):
        packet_from_state(state, state_version=1)
    state.decisions[0].evidence_ids = []
    state.decisions[0].claim_ids = "c1"
    with pytest.raises(TypeError, match="claim_ids"):
        packet_from_state(state, state_version=1)
    state.decisions[0].claim_ids = []
    state.claims[0].evidence_ids = "e1"
    with pytest.raises(TypeError, match="evidence_ids"):
        project_state(state)
    state.claims[0].evidence_ids = []
    state.tasks[1].depends_on = "t1"
    with pytest.raises(TypeError, match="depends_on"):
        packet_from_state(state, state_version=1)
    state.tasks[1].depends_on = []
    state.tasks[1].serves = "d1"
    with pytest.raises(TypeError, match="serves"):
        packet_from_state(state, state_version=1)
    with pytest.raises(TypeError, match="serves"):
        project_state(state)


def test_c4_continuation_packet_pinned_to_content_version(tmp_path, monkeypatch):
    from world.handoff import AgentState, continuation_packet, load_state, save_state

    world = World("probe-c4", dir=tmp_path)
    save_state(world, AgentState(objective="version one"))
    other = World("probe-c4", dir=tmp_path)
    real_version = World.version
    fired = []

    def racing_version(self):
        # A concurrent commit lands between loading the state and
        # reading the version the packet claims to be pinned to.
        if not fired:
            fired.append(True)
            save_state(other, AgentState(objective="version two"))
        return real_version.fget(self)

    monkeypatch.setattr(World, "version", property(racing_version))
    packet = continuation_packet(world)
    monkeypatch.undo()
    assert (
        load_state(world, version=packet["state_version"]).objective
        == (packet["objective"])
    )


def test_c5_save_state_preserves_concurrent_other_keys(tmp_path):
    from world.handoff import AgentState, load_state, save_state

    world = World("probe-c5", dir=tmp_path)
    world.update({"keep": 1})
    other = World("probe-c5", dir=tmp_path)
    real_update = world.update
    fired = []

    def racing_update(doc, **kwargs):
        if not fired:
            fired.append(True)
            # Concurrent writer adds a key after save_state read the
            # document but before its write lands.
            concurrent = other.state()
            concurrent["concurrent"] = 2
            other.update(concurrent, actor="other", note="concurrent")
        return real_update(doc, **kwargs)

    world.update = racing_update
    try:
        save_state(world, AgentState(objective="o"))
    finally:
        world.update = real_update
    doc = world.state()
    assert doc["keep"] == 1
    assert doc["concurrent"] == 2
    assert load_state(world).objective == "o"


def test_c6_revision_chain_rejects_malformed_decision_records(tmp_path):
    from world.handoff import revision_chain

    cases = [
        ({"id": "d1", "status": "accepted"}, "text"),
        ({"id": "d1", "status": "bogus", "text": "x"}, "status"),
        (
            {"id": "d1", "status": "accepted", "text": "x", "evidence_id": ["e1"]},
            "evidence_id",
        ),
    ]
    for i, (record, needle) in enumerate(cases):
        world = World(f"probe-c6-{i}", dir=tmp_path)
        world.update({"handoff": {"objective": "o", "decisions": [record]}})
        with pytest.raises((TypeError, ValueError), match=needle):
            revision_chain(world, "d1")


def test_c7_packet_rejects_duplicate_task_ids():
    from world.handoff import AgentState, Task, packet_from_state

    state = AgentState(
        objective="o",
        tasks=[
            Task("child", id="t-child", depends_on=["t1"]),
            Task("first t1 done", id="t1", status="done"),
            Task("second t1 blocked", id="t1", status="blocked"),
        ],
    )
    with pytest.raises(ValueError, match="duplicate task id"):
        packet_from_state(state, state_version=1)
    # Anonymous tasks share the empty id legitimately.
    anonymous = AgentState(objective="o", tasks=[Task("a"), Task("b")])
    packet = packet_from_state(anonymous, state_version=1)
    assert len(packet["remaining_tasks"]) == 2


def test_c13_packet_transactions_must_be_strict_json():
    import json
    import math

    from world.handoff import AgentState, packet_from_state

    bad_payloads = [
        {"s": {1, 2}},
        {1: "int key"},
        {"t": (1, 2)},
        {"n": math.nan},
        {"n": math.inf},
        {"b": b"bytes"},
    ]
    for payload in bad_payloads:
        with pytest.raises((TypeError, ValueError), match="transaction"):
            packet_from_state(
                AgentState(objective="o"),
                state_version=1,
                transactions=[{"tx_id": "t", "payload": payload}],
            )
    deep = current = {}
    for _ in range(3000):
        current["n"] = {}
        current = current["n"]
    with pytest.raises((TypeError, ValueError), match="transaction"):
        packet_from_state(
            AgentState(objective="o"),
            state_version=1,
            transactions=[{"tx_id": "t", "payload": deep}],
        )
    cyclic: dict = {}
    cyclic["self"] = cyclic
    with pytest.raises((TypeError, ValueError), match="transaction"):
        packet_from_state(
            AgentState(objective="o"),
            state_version=1,
            transactions=[{"tx_id": "t", "payload": cyclic}],
        )
    packet = packet_from_state(
        AgentState(objective="o"),
        state_version=1,
        transactions=[{"tx_id": "t", "payload": {"a": [1, "x", None, True]}}],
    )
    assert json.loads(json.dumps(packet))["transactions"][0]["payload"] == {
        "a": [1, "x", None, True]
    }


def test_c14_render_packet_text_validates_scalars():
    from world.handoff import render_packet_text

    cases = [
        ({"sources": [{"id": "s", "content_hash": 123}]}, "content_hash"),
        ({"objective": {"a": 1}}, "objective"),
        ({"next_action": {"a": 1}}, "next_action"),
        ({"decisions": [{"id": "d", "text": 42}]}, "text"),
        ({"world": 7}, "world"),
        ({"state_version": "3"}, "state_version"),
        ({"remaining_tasks": [{"id": "t", "title": ["x"]}]}, "title"),
        ({"known_errors": [{"kind": "rejected_proposal", "seq": "1"}]}, "seq"),
        ({"transactions": [{"tx_id": "t", "payload": {"s": {1, 2}}}]}, "transaction"),
    ]
    for packet, needle in cases:
        with pytest.raises(TypeError, match=needle):
            render_packet_text(packet)
    # A minimal older packet still renders.
    assert "Objective: o" in render_packet_text({"objective": "o"})


def test_c15_render_packet_text_escapes_control_characters():
    from world.handoff import (
        AgentState,
        Decision,
        packet_from_state,
        render_packet_text,
    )

    state = AgentState(
        objective="real\x1b[2K\x1b[1Gspoofed",
        decisions=[Decision("bell\x07back\x08space\x7f", id="d1")],
        next_actions=["tab\there"],
    )
    text = render_packet_text(packet_from_state(state, state_version=1))
    for control in ("\x1b", "\x07", "\x08", "\x7f", "\t"):
        assert control not in text
    # Escaped, not silently dropped: the attempt stays visible.
    assert "real\\x1b[2K\\x1b[1Gspoofed" in text
    assert "tab here" in text


def test_c16_fallback_artifacts_omit_empty_evidence_ids():
    from world.handoff import AgentState, Evidence, packet_from_state

    state = AgentState(
        objective="o",
        evidence=[Evidence("a", source="src"), Evidence("b", source="src")],
    )
    assert packet_from_state(state, state_version=1)["artifacts"] == [
        {"reference": "src", "evidence_ids": []}
    ]
    mixed = AgentState(
        objective="o",
        evidence=[
            Evidence("a", source="src"),
            Evidence("b", source="src", id="e1"),
        ],
    )
    assert packet_from_state(mixed, state_version=1)["artifacts"] == [
        {"reference": "src", "evidence_ids": ["e1"]}
    ]
