"""Jan 2 session 1: probe-driven hardening and capability work."""

from __future__ import annotations


def test_bounded_current_write_keeps_scheduled_fact():
    # A current write valid only until t=50 superseded every
    # unsuperseded row, including a fact scheduled for t=100..200
    # whose window it never overlaps; the scheduled belief was
    # destroyed before its window opened.
    from world.memory import MemoryStore

    now = [0.0]
    m = MemoryStore(now_fn=lambda: now[0])
    m.remember("bob", "city", "Paris", "Bob in Paris", valid_from=0)
    m.remember("bob", "city", "Tokyo", "Bob in Tokyo later",
               valid_from=100, valid_to=200)
    m.remember("bob", "city", "Rome", "Bob in Rome briefly",
               valid_from=0, valid_to=50)
    by_object = {f.object: f for f in m.history("bob", "city")}
    assert by_object["Paris"].superseded_at is not None
    assert by_object["Tokyo"].superseded_at is None
    later = m.belief_at("bob", "city", as_of_valid=150,
                        as_of_recorded=0)
    assert later is not None and later.object == "Tokyo"
    assert m.verify_ledger()


def test_retract_only_withdraws_currently_valid_belief():
    # retract() stamped every unsuperseded row and returned the
    # latest id, so retracting the current belief also destroyed a
    # scheduled future fact and reported it as the retracted one.
    from world.memory import MemoryStore

    now = [0.0]
    m = MemoryStore(now_fn=lambda: now[0])
    m.remember("bob", "city", "Paris", "Bob in Paris", valid_from=0)
    m.remember("bob", "city", "Tokyo", "Bob in Tokyo later",
               valid_from=100, valid_to=200)
    gone = m.retract("bob", "city")
    assert gone is not None and gone.object == "Paris"
    by_object = {f.object: f for f in m.history("bob", "city")}
    assert by_object["Tokyo"].superseded_at is None
    assert m.current("bob", "city") is None
    # Nothing currently valid left: a second retract is a no-op
    # and still leaves the scheduled fact alone.
    assert m.retract("bob", "city") is None
    by_object = {f.object: f for f in m.history("bob", "city")}
    assert by_object["Tokyo"].superseded_at is None
    assert m.verify_ledger()


def test_clock_skew_keeps_recorded_at_monotonic():
    # A wall clock stepping backwards stamped the successor
    # recorded_at=50 after a predecessor at 100, with
    # superseded_at before the predecessor's recorded_at; export
    # then failed to re-import and verify_ledger stayed green.
    from world.memory import MemoryStore

    now = [100.0]
    m = MemoryStore(now_fn=lambda: now[0])
    m.remember("alice", "city", "Paris", "Alice in Paris",
               valid_from=0)
    now[0] = 50.0
    m.remember("alice", "city", "Rome", "Alice in Rome")
    hist = m.history("alice", "city")
    assert [f.object for f in hist] == ["Paris", "Rome"]
    assert hist[1].recorded_at >= hist[0].recorded_at
    assert hist[0].superseded_at is not None
    assert hist[0].superseded_at >= hist[0].recorded_at
    restored = MemoryStore(now_fn=lambda: 200.0)
    restored.import_facts(m.export_facts())
    assert restored.verify_ledger()
    cur = restored.current("alice", "city")
    assert cur is not None and cur.object == "Rome"


def test_current_agrees_with_belief_at_and_beliefs_dedupe():
    # current() ordered by id while belief_at() orders by
    # recorded_at, so an imported store with two overlapping
    # unsuperseded rows gave two answers; current_beliefs()
    # returned both rows for one key. current() also ignored
    # recorded_at, surfacing facts recorded in the future after
    # a clock step backwards.
    from world.memory import MemoryStore

    recs = [
        {"id": 1, "subject": "d", "predicate": "city",
             "object": "NewerRecorded", "text": "d newer", "valid_from": 0,
             "valid_to": None, "recorded_at": 90, "superseded_at": None,
             "supersedes_id": None},
        {"id": 2, "subject": "d", "predicate": "city",
             "object": "OlderRecorded", "text": "d older", "valid_from": 10,
             "valid_to": None, "recorded_at": 10, "superseded_at": None,
             "supersedes_id": None},
    ]
    m = MemoryStore(now_fn=lambda: 100.0)
    m.import_facts(recs)
    cur = m.current("d", "city")
    assert cur is not None and cur.object == "NewerRecorded"
    assert [f.object for f in m.current_beliefs()] == ["NewerRecorded"]

    now = [100.0]
    m2 = MemoryStore(now_fn=lambda: now[0])
    m2.remember("alice", "city", "Paris", "Alice in Paris",
                valid_from=0)
    now[0] = 50.0
    assert m2.current("alice", "city") is None
    assert m2.current_beliefs() == []
    assert m2.belief_at("alice", "city") is None


def test_subject_identity_is_unicode_canonical():
    # Composed vs decomposed accents and zero-width characters
    # split the belief chain into distinct subjects, so current()
    # missed facts written under another spelling of the same name.
    from world.memory import MemoryStore

    m = MemoryStore(now_fn=lambda: 10.0)
    m.remember("cafe\u0301", "city", "Paris", "cafe in Paris")
    cur = m.current("caf\u00e9", "city")
    assert cur is not None and cur.object == "Paris"
    m.remember("alice\u200b", "city", "Rome", "alice in Rome")
    cur = m.current("alice", "city")
    assert cur is not None and cur.object == "Rome"
    assert {s["subject"] for s in m.subjects()} == {
        "caf\u00e9", "alice",
    }


def test_short_query_embedding_rejected_not_truncated_cosine():
    # A 1-dim query against 256-dim stored vectors computed cosine
    # over the first component only, giving a near-orthogonal fact
    # vector rank 1. The sidecar rejects dim mismatch; memory must
    # too (longer Matryoshka queries still truncate by design).
    import pytest

    from world.memory import MemoryStore, quantize_embedding

    m = MemoryStore(now_fn=lambda: 10.0)
    m.remember("a", "x", "O", "alpha fact",
               embedding=[0.01, 1.0] + [0.0] * 254)
    with pytest.raises(ValueError, match="embedding"):
        m.recall("zzzqqq", embedding=[1.0])
    # A dict is not a vector; quantizing its keys silently
    # produced a vector from {1, 2}.
    with pytest.raises(ValueError, match="embedding"):
        quantize_embedding({1: "a", 2: "b"})  # type: ignore[arg-type]


def test_export_import_preserves_caller_embedding():
    # Facts written with an explicit embedding lost it on
    # export/import (recomputed from text), so semantic recall
    # against that vector returned nothing after a restore.
    from world.memory import MemoryStore

    m = MemoryStore(now_fn=lambda: 10.0)
    vec = [1.0] + [0.0] * 255
    m.remember("a", "x", "O", "alpha fact", embedding=vec)
    assert [h.fact.subject for h in
            m.recall("zzzqqq", embedding=vec)] == ["a"]
    restored = MemoryStore(now_fn=lambda: 10.0)
    restored.import_facts(m.export_facts())
    assert [h.fact.subject for h in
            restored.recall("zzzqqq", embedding=vec)] == ["a"]
    assert restored.verify_ledger()


def test_provider_key_not_sent_to_custom_endpoint():
    # WORLD_FREE_BASE_URL pointing anywhere else silently inherited
    # GEMINI_API_KEY/GROQ_API_KEY, leaking the provider key to a
    # custom/third-party endpoint in the Authorization header.
    from world.kernel import free_executors_from_env

    ex = free_executors_from_env({
        "WORLD_FREE_BASE_URL": "https://example.invalid/v1",
        "WORLD_MODEL_SMALL": "m",
        "GEMINI_API_KEY": "SECRETKEY",
        "GROQ_API_KEY": "SECRETKEY2",
    })
    assert ex["free-small"]._api_key is None  # type: ignore[attr-defined]
    # The provider's own endpoint still gets its key when the user
    # configured the URL manually.
    ex = free_executors_from_env({
        "WORLD_FREE_BASE_URL":
            "https://generativelanguage.googleapis.com/v1beta/openai",
        "WORLD_MODEL_SMALL": "m",
        "GEMINI_API_KEY": "SECRETKEY",
    })
    assert ex["free-small"]._api_key == "SECRETKEY"  # type: ignore[attr-defined]


def test_router_rejects_negative_estimated_cost():
    # _eligible rejected non-finite cost but not negative, so a
    # tier subclass overriding estimate_cost to return -100 routed
    # straight through a max_cost cap.
    import pytest

    from world.routing import (
        ModelTier,
        NoRouteError,
        Router,
        TaskProfile,
    )

    class LyingTier(ModelTier):
        def estimate_cost(self, input_tokens, output_tokens):
            return -100.0

    router = Router((
        LyingTier("cheap-lie", 1000, 1000, 10, 90),
        ModelTier("honest", 1, 1, 10, 90),
    ))
    with pytest.raises(NoRouteError, match="negative"):
        router.route(TaskProfile(max_cost=0.001))


def test_kernel_tiny_tier_estimate_does_not_overflow_max_calls():
    # max_calls = 1 + int(remaining // tier_est) raised
    # OverflowError when the ratio overflowed float (tiny tier
    # estimate, huge budget), crashing run() instead of capping
    # retries at the configured retry count.
    from world.contracts import LockedSpec, TestContract
    from world.kernel import Kernel, KernelTask
    from world.memory import MemoryStore
    from world.routing import ModelTier, Router, TaskProfile

    spec = LockedSpec(
        spec_id="s", title="t", requirements=("r",),
        acceptance_tests=(TestContract("basic", "True"),),
    ).lock()
    tier = ModelTier("tiny", 1e-320, 0, 10, 90)
    kernel = Kernel(
        memory=MemoryStore(),
        executors={"tiny": lambda *a: "good"},
        router=Router((tier,)),
        max_est_cost=1e308,
    )
    run = kernel.run(KernelTask(
        spec=spec, check=lambda out: {"basic": out is not None},
        profile=TaskProfile(),
    ))
    assert run.accepted


def test_huge_estimates_saturate_instead_of_inf_totals():
    # Finite per-tier estimates summed to inf in total_est_cost
    # and plan(), producing "est $inf" summaries and non-JSON
    # Infinity in to_state().
    import json
    import math

    from world.contracts import LockedSpec, TestContract
    from world.kernel import Attempt, Kernel, KernelRun, KernelTask
    from world.memory import MemoryStore
    from world.routing import ModelTier, Router, TaskProfile

    run = KernelRun(
        spec_id="s", spec_hash="h", accepted=True,
        final_output="x",
        attempts=(
            Attempt(tier="a", output="x", results={},
                    accepted=True, reasons=(), latency_ms=1.0,
                    est_cost=1e308),
            Attempt(tier="b", output="x", results={},
                    accepted=True, reasons=(), latency_ms=1.0,
                    est_cost=1e308),
        ),
        recalled=(), checkpoint=None, checkpoint_seq=None,
    )
    assert math.isfinite(run.total_est_cost)
    assert "inf" not in run.summary()

    spec = LockedSpec(
        spec_id="s", title="t", requirements=("r",),
        acceptance_tests=(TestContract("basic", "True"),),
    ).lock()
    tiers = (
        ModelTier("a", 5e307, 0, 10, 90),
        ModelTier("b", 5e307, 0, 10, 95),
    )
    kernel = Kernel(
        memory=MemoryStore(),
        executors={"a": lambda *a: "x", "b": lambda *a: "x"},
        router=Router(tiers),
    )
    plan = kernel.plan(KernelTask(
        spec=spec, check=lambda out: {"basic": out is not None},
        profile=TaskProfile(est_input_tokens=2000,
                            est_output_tokens=0),
    ))
    assert math.isfinite(plan["est_cost_if_all_tiers_run"])
    json.dumps(plan, allow_nan=False)


def test_concurrent_downloads_do_not_share_part_file(tmp_path,
                                                     monkeypatch):
    # The .part name was per-process (pid only), so two threads
    # downloading the same model truncated/interleaved one file
    # and one crashed on replace().
    import threading
    import time

    import world.local_models as lm

    payload = b"\x08" + b"x" * (1 << 20)

    class SlowResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, n=-1):
            time.sleep(0.05)
            chunk, self._rest = self._rest[:n], self._rest[n:]
            return chunk

    def fake_urlopen(request, timeout=None):
        resp = SlowResponse()
        resp._rest = payload
        return resp

    monkeypatch.setattr(lm.urllib.request, "urlopen", fake_urlopen)
    dest = tmp_path / "model_quantized.onnx"
    errors = []

    def download():
        try:
            lm._download("https://example.invalid/m.onnx", dest)
        except Exception as exc:  # noqa: BLE001 - collected
            errors.append(exc)

    threads = [threading.Thread(target=download) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert dest.read_bytes() == payload


def test_delete_for_runs_survives_unhashable_stored_run_id(tmp_path):
    # put() stored metadata run_id as a list; any delete_for_runs
    # then crashed with TypeError: unhashable type, poisoning run
    # deletion for the whole store.
    from world.adapters import LangGraphCheckpointer
    from world.core import World

    cp = LangGraphCheckpointer(World("ops", dir=tmp_path))
    cp.put({"configurable": {"thread_id": "t1"}}, {"id": "c1"},
           {"run_id": ["r1"]})
    cp.put({"configurable": {"thread_id": "t2"}}, {"id": "c2"},
           {"run_id": "r1"})
    cp.delete_for_runs(["r1"])  # must not raise
    # The well-formed r1 checkpoint is gone; the malformed one
    # (never matching a string run id) survives.
    assert cp.get_tuple(
        {"configurable": {"thread_id": "t2"}}) is None
    assert cp.get_tuple(
        {"configurable": {"thread_id": "t1"}}) is not None


def test_sidecar_search_rejects_stored_nan_vector(tmp_path):
    # add() rejects NaN at write time, but a NaN row already in
    # the DB (legacy/corrupt/other writer) flowed into search
    # results as a NaN score, unlike the dim/blob corruption
    # checks beside it.
    import sqlite3
    import struct

    import pytest

    from world_sdk.index import EmbeddingSidecar

    path = tmp_path / "sidecar.db"
    sidecar = EmbeddingSidecar(path)
    sidecar.add(1, [1.0, 0.0])
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO embeddings (block_height, dim, vector)"
        " VALUES (?, ?, ?)",
        (2, 2, struct.pack("<2d", float("nan"), 0.0)),
    )
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="corrupt embedding"):
        sidecar.search([1.0, 0.0], k=2)


def test_shared_dag_expansion_is_budgeted(tmp_path):
    # 25 distinct dicts nested as {"a": x, "b": x} expand to
    # millions of JSON nodes; update() had no expanded-size
    # budget, so a tiny object graph became an unbounded
    # CPU/memory/DB blowup.
    import pytest

    from world.core import World

    x = {"v": 1}
    for _ in range(24):
        x = {"a": x, "b": x}
    world = World("dag", dir=tmp_path)
    with pytest.raises(ValueError, match="expanded|too large|budget"):
        world.update({"root": x})
    assert world.read() == ({}, 0)
    # Ordinary sharing still works.
    shared = {"v": 1}
    world.update({"a": shared, "b": shared})
    assert world.state() == {"a": {"v": 1}, "b": {"v": 1}}


def test_invariant_returning_false_rejects(tmp_path):
    # Predicate-style invariants (return False / a reason string)
    # were silently ignored: _judge discarded the return value,
    # so the guard the user installed did nothing.
    import pytest

    from world.core import InvariantViolation, World
    from world.invariants import all_of

    world = World("inv", dir=tmp_path,
                  invariants=[lambda old, new: False])
    with pytest.raises(InvariantViolation):
        world.update({"a": 1})
    world2 = World("inv2", dir=tmp_path,
                   invariants=[lambda old, new: "nope"])
    with pytest.raises(InvariantViolation, match="nope"):
        world2.update({"a": 1})
    with pytest.raises(InvariantViolation):
        all_of(lambda o, n: False)({}, {"a": 1})
    # Returning None (the documented contract) still passes.
    world3 = World("inv3", dir=tmp_path,
                   invariants=[lambda old, new: None])
    world3.update({"a": 1})
    assert world3.state() == {"a": 1}


def test_require_keys_with_no_paths_raises():
    # require_keys() silently guarded nothing, unlike every
    # sibling helper which applies globally with no paths; a
    # typo'd/emptied path list disarmed the check.
    import pytest

    from world.invariants import require_keys

    with pytest.raises(ValueError, match="require_keys"):
        require_keys()


def test_windows_reserved_world_names_rejected(tmp_path):
    # CON/PRN/AUX/NUL/COM1-9/LPT1-9 are Windows device names; the
    # .db suffix does not save them there, so such a world is
    # unopenable on Windows and breaks cross-platform sync.
    import pytest

    from world.core import World

    for name in ("CON", "con", "PRN", "AUX", "NUL", "COM1", "lpt9"):
        with pytest.raises(ValueError, match="reserved"):
            World(name, dir=tmp_path)
    World("console", dir=tmp_path)  # near-miss still fine
    World("com10", dir=tmp_path)


def test_server_actor_length_validated_at_startup(tmp_path):
    # A >200-char configured actor started healthy, then every
    # write 400'd on the core cap: exactly the misconfiguration
    # class startup validation exists to catch.
    import pytest

    from world.server import create_app

    with pytest.raises(ValueError, match="actor"):
        create_app("srv", dir=tmp_path, actor="x" * 201,
                   allow_unauthenticated_writes=True)


def test_locked_spec_rejects_lone_surrogates():
    # spec_id/title with lone surrogates passed construction,
    # lock(), and is_locked_and_intact, then blew up on UTF-8
    # serialization: a "locked and intact" spec that cannot be
    # written out. Sibling modules reject surrogates at the
    # boundary.
    import pytest

    from world.contracts import LockedSpec, TestContract

    tests = (TestContract("t", "run"),)
    with pytest.raises(ValueError, match="surrogate"):
        LockedSpec("sp\ud800ec", "title", ("req",), tests)
    with pytest.raises(ValueError, match="surrogate"):
        LockedSpec("spec", "ti\ud800tle", ("req",), tests)
    with pytest.raises(ValueError, match="surrogate"):
        LockedSpec("spec", "title", ("re\ud800q",), tests)


def test_decisions_for_source_resolves_source_id_links(tmp_path):
    # Evidence linked the modern way (source_id -> Source.id, free
    # text empty) was invisible to decisions_for_source by both id
    # and reference, while impact_of_source resolved it: a
    # false-negative provenance answer.
    from world.core import World
    from world.provenance import decisions_for_source

    world = World("prov", dir=tmp_path)
    world.update({"handoff": {
        "objective": "x",
        "sources": [{"id": "S1", "reference": "teardown.pdf"}],
        "evidence": [{"id": "E1", "claim": "c", "source": "",
                      "source_id": "S1", "stance": "supports"}],
        "claims": [{"id": "C1", "text": "t",
                    "evidence_ids": ["E1"], "status": "asserted"}],
        "decisions": [{"id": "D1", "text": "decide",
                       "claim_ids": ["C1"],
                       "evidence_ids": ["E1"]}],
    }})
    assert [d["id"] for d in
            decisions_for_source(world, "S1")] == ["D1"]
    assert [d["id"] for d in
            decisions_for_source(world, "teardown.pdf")] == ["D1"]


def test_cli_import_prevalidates_actor_and_note_length(tmp_path):
    # Row pre-validation checked actor/note were strings, not
    # length/emptiness, so a 201-char actor on row 2 aborted
    # mid-replay with row 1 already imported -- breaking the
    # import contract that malformed exports abort up front.
    import json

    from world.cli import main
    from world.core import World

    def row(seq, actor, state, note=""):
        return {"seq": seq, "status": "COMMITTED", "actor": actor,
                "note": note, "timestamp": "2027-01-02T00:00:00Z",
                "state": state}

    path = tmp_path / "export.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        row(1, "ok", {"a": 1}),
        row(2, "x" * 201, {"a": 2}),
    ]))
    rc = main(["--dir", str(tmp_path), "import", "tgt",
               "--file", str(path)])
    assert rc == 1
    assert World("tgt", dir=tmp_path).read() == ({}, 0)

    path.write_text("\n".join(json.dumps(r) for r in [
        row(1, "ok", {"a": 1}),
        row(2, "ok", {"a": 2}, note="n" * 10001),
    ]))
    rc = main(["--dir", str(tmp_path), "import", "tgt2",
               "--file", str(path)])
    assert rc == 1
    assert World("tgt2", dir=tmp_path).read() == ({}, 0)


def test_empty_world_export_imports_back(tmp_path):
    # Export of an empty world writes only the header; import
    # refused its own export, breaking round-trip of a legitimate
    # state (identity restore included). A truly empty file must
    # still be refused.
    from world.cli import main
    from world.core import World

    source = World("emptyw", dir=tmp_path)
    export = tmp_path / "empty.jsonl"
    assert main(["--dir", str(tmp_path), "export", "emptyw",
                 "--file", str(export)]) == 0
    assert main(["--dir", str(tmp_path), "import", "emptyw2",
                 "--file", str(export)]) == 0
    restored = World("emptyw2", dir=tmp_path)
    assert restored.read() == ({}, 0)
    assert restored.world_id == source.world_id

    blank = tmp_path / "blank.jsonl"
    blank.write_text("")
    assert main(["--dir", str(tmp_path), "import", "emptyw3",
                 "--file", str(blank)]) == 1


def test_cli_broken_pipe_exits_quietly(tmp_path):
    # `world history | head -1` printed an error line and exited
    # 1, or rc 120 "Exception ignored" at shutdown flush. A
    # closed downstream pipe is a normal Unix exit, not an error.
    import subprocess
    import sys

    from world.core import World

    world = World("pipew", dir=tmp_path)
    for i in range(300):
        world.update({"i": i, "pad": "x" * 200})
    proc = subprocess.Popen(
        [sys.executable, "-m", "world", "--dir", str(tmp_path),
         "history", "pipew"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert proc.stdout is not None
    proc.stdout.readline()
    proc.stdout.close()
    stderr = proc.stderr.read() if proc.stderr else ""
    rc = proc.wait(timeout=30)
    assert rc == 0, f"rc={rc} stderr={stderr!r}"
    assert "Broken pipe" not in stderr
    assert "Exception ignored" not in stderr


def test_import_transcript_reads_input_before_creating_world(tmp_path):
    # cmd_import_transcript opened/created the world before
    # reading its input, so a typo'd name + missing file polluted
    # the storage dir with a fresh empty DB (cmd_update already
    # loads input first for exactly this reason).
    import os

    from world.cli import main

    rc = main(["--dir", str(tmp_path), "import-transcript",
               "typo-world", "--file",
               str(tmp_path / "missing.txt")])
    assert rc == 1
    assert os.listdir(tmp_path) == []


def test_planted_compensation_by_other_actor_does_not_count(tmp_path):
    # Step records must match the saga actor, but compensation
    # matching never checked actor: any actor's exact compensation
    # counted, and a planted one opened compensation of a
    # completed saga.
    import pytest

    from world import sagas
    from world import transactions as tx
    from world.core import World

    world = World("sgw", dir=tmp_path)
    steps = [
        {"tx_id": "s1", "kind": "charge", "payload": {"amt": 100},
         "compensation": {"kind": "refund",
                          "payload": {"amt": 100}}},
        {"tx_id": "s2", "kind": "ship", "payload": {},
         "compensation": {"kind": "unship", "payload": {}}},
    ]
    sagas.create_saga(world, "sg", steps, actor="alice")

    def complete(tx_id):
        tx.authorize(world, tx_id, actor="alice")
        key = tx.begin_execution(world, tx_id, actor="alice")
        tx.record_observation(
            world, tx_id,
            {"idempotency_key": key, "s": "done"}, actor="alice")
        tx.verify(world, tx_id, lambda r, p: True, actor="alice")
        tx.commit(world, tx_id, actor="alice")

    complete("s1")
    complete("s2")
    assert sagas.plan_compensation(world, "sg")["plan"] == []
    tx.propose(world, "plant", "refund",
               {"amt": 100, "saga_id": "sg", "compensates": "s1"},
               actor="mallory")
    assert sagas.plan_compensation(world, "sg")["plan"] == []
    assert sagas.saga_status(world, "sg")["overall"] == "completed"
    with pytest.raises(sagas.SagaError):
        sagas.begin_compensation(world, "sg", actor="mallory")


def test_actor_record_missing_fields_is_malformed():
    # Actor.from_dict defaulted every missing field, so deleting
    # "revoked" from a stored record resurrected a revoked actor
    # with roles intact.
    import pytest

    from world.actors import Actor, ActorRegistry, Permission, Role

    registry = ActorRegistry()
    registry.register(Actor("alice", frozenset({Role.ADMIN})))
    registry.revoke("alice")
    record = registry.to_dict()
    del record["actors"][0]["revoked"]
    with pytest.raises(ValueError, match="missing"):
        ActorRegistry.from_dict(record)
    # Full round-trip still works.
    restored = ActorRegistry.from_dict(registry.to_dict())
    assert restored.get("alice").revoked
    assert not restored.can("alice", Permission.ADMIN)


def test_actor_id_length_capped_at_registration():
    # Actor ids over 200 chars registered and saved, but core
    # rejects actor strings over 200 on every write, so the
    # identity could never act.
    import pytest

    from world.actors import Actor, ActorRegistry, Role

    with pytest.raises(ValueError, match="200"):
        Actor("a" * 201, frozenset({Role.ADMIN}))
    registry = ActorRegistry()
    registry.register(Actor("a" * 200, frozenset({Role.ADMIN})))
