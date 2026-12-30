"""Tests for the WORLD v0.2 primitive core (world.core)."""

import json
import os
import sqlite3
import subprocess
import sys
import threading

import pytest

from world import ConflictError, InvariantViolation, World
from world.invariants import no_negative


def make_world(tmp_path, name="proj", **kwargs):
    return World(name, dir=str(tmp_path), **kwargs)


def test_create_empty_world(tmp_path):
    w = make_world(tmp_path)
    assert w.version == 0
    assert w.state() == {}
    assert w.history() == []
    assert w.verify() is True
    assert w.path.exists()


def test_invalid_names_rejected(tmp_path):
    with pytest.raises(ValueError):
        World("bad name!", dir=str(tmp_path))
    with pytest.raises(ValueError):
        World("../escape", dir=str(tmp_path))
    with pytest.raises(ValueError):
        World("", dir=str(tmp_path))


def test_update_returns_seq_and_replaces_document(tmp_path):
    w = make_world(tmp_path)
    assert w.update({"a": 1}, actor="agent-a", note="first") == 1
    assert w.update({"b": 2}) == 2  # full replacement, not a merge
    assert w.state() == {"b": 2}
    assert w.version == 2
    entry = w.history()[0]
    assert entry["actor"] == "agent-a" and entry["note"] == "first"
    assert entry["status"] == "COMMITTED"


def test_update_rejects_non_dict_and_bad_json(tmp_path):
    w = make_world(tmp_path)
    with pytest.raises(TypeError):
        w.update(["not", "a", "dict"])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        w.update({"x": float("nan")})
    with pytest.raises(ValueError):
        w.update({"x": float("inf")})
    assert w.version == 0  # nothing appended


def test_checkpoint_and_point_in_time_reads(tmp_path):
    w = make_world(tmp_path)
    w.update({"step": 1})
    assert w.checkpoint("v1") == 1
    w.update({"step": 2})
    assert w.state() == {"step": 2}
    assert w.state(checkpoint="v1") == {"step": 1}
    assert w.state(version=1) == {"step": 1}
    assert w.checkpoints() == [
        {"name": "v1", "seq": 1, "timestamp": w.checkpoints()[0]["timestamp"]}
    ]


def test_checkpoint_errors(tmp_path):
    w = make_world(tmp_path)
    with pytest.raises(ValueError, match="empty"):
        w.checkpoint("v1")
    w.update({"a": 1})
    w.checkpoint("v1")
    with pytest.raises(ValueError, match="already exists"):
        w.checkpoint("v1")
    with pytest.raises(ValueError):
        w.checkpoint("bad name!")
    with pytest.raises(KeyError):
        w.state(checkpoint="nope")
    with pytest.raises(KeyError):
        w.state(version=99)
    with pytest.raises(ValueError):
        w.state(version=1, checkpoint="v1")


def test_checkpoint_and_resume_reject_non_string_name(tmp_path):
    # Prompt 8: a None name used to reach the regex as a TypeError
    # (checkpoint) or silently mean "the current tip" (resume, which
    # re-committed it as a phantom version). Both refuse it cleanly.
    w = make_world(tmp_path)
    w.update({"a": 1})
    with pytest.raises(TypeError, match="must be a string"):
        w.checkpoint(None)
    with pytest.raises(TypeError, match="must be a string"):
        w.checkpoint(123)
    with pytest.raises(TypeError, match="must be a string"):
        w.resume(None)
    with pytest.raises(TypeError, match="must be a string"):
        w.resume(123)
    assert w.version == 1


def test_resume_restores_as_new_version(tmp_path):
    w = make_world(tmp_path)
    w.update({"step": 1})
    w.checkpoint("v1")
    w.update({"step": 2})
    seq = w.resume("v1", actor="agent-b")
    assert seq == 3
    assert w.state() == {"step": 1}  # restored
    assert w.version == 3  # appended, not rewritten
    assert w.history()[-1]["note"] == "resumed from checkpoint 'v1'"
    assert w.history()[-1]["actor"] == "agent-b"
    with pytest.raises(KeyError):
        w.resume("nope")


def test_rejected_attempt_is_recorded_as_evidence(tmp_path):
    w = make_world(tmp_path, invariants=[no_negative("balance")])
    w.update({"balance": 100}, actor="a")
    with pytest.raises(InvariantViolation) as exc_info:
        w.update({"balance": -5}, actor="b", note="oops")
    assert exc_info.value.seq == 2
    assert "no_negative" in exc_info.value.reason
    # Current state is untouched; the attempt is in the log.
    assert w.version == 1
    assert w.state() == {"balance": 100}
    statuses = [h["status"] for h in w.history()]
    assert statuses == ["COMMITTED", "REJECTED"]
    assert w.history()[1]["note"] == "oops | REJECTED: no_negative: balance = -5"
    # The attempt is auditable via proposal(), but it was never a version:
    # time travel is committed-only.
    assert w.proposal(2)["state"] == {"balance": -5}
    with pytest.raises(KeyError, match="REJECTED"):
        w.state(version=2)
    assert w.verify() is True


def test_resume_is_judged_by_current_invariants(tmp_path):
    plain = make_world(tmp_path, name="p")
    plain.update({"balance": -10})
    plain.checkpoint("bad")
    guarded = make_world(tmp_path, name="p", invariants=[no_negative("balance")])
    with pytest.raises(InvariantViolation):
        guarded.resume("bad")
    assert guarded.version == 1  # the pre-existing commit stands; nothing new committed
    assert guarded.state() == {"balance": -10}
    assert any(h["status"] == "REJECTED" for h in guarded.history())


def test_non_violation_exceptions_are_not_recorded(tmp_path):
    def boom(old, new):
        raise RuntimeError("invariant bug")

    w = make_world(tmp_path, invariants=[boom])
    with pytest.raises(RuntimeError):
        w.update({"a": 1})
    assert w.version == 0
    assert w.history() == []


def test_idempotent_update(tmp_path):
    w = make_world(tmp_path)
    s1 = w.update({"a": 1}, idempotency_key="k1")
    assert w.update({"a": 1}, idempotency_key="k1") == s1
    # Pin updated Day 31 10am: reusing the key with a different
    # payload used to return the original seq as if it committed.
    with pytest.raises(ConflictError):
        w.update({"a": 999}, idempotency_key="k1")
    assert w.version == 1
    assert w.state() == {"a": 1}


def test_expected_version_conflict(tmp_path):
    w = make_world(tmp_path)
    w.update({"a": 1})
    with pytest.raises(ConflictError):
        w.update({"a": 2}, expected_version=0)
    assert w.version == 1
    assert w.update({"a": 2}, expected_version=1) == 2


def test_handles_are_stateless_views(tmp_path):
    w1 = make_world(tmp_path, name="shared")
    w2 = make_world(tmp_path, name="shared")
    w1.update({"n": 1})
    # w2 never "refreshes" — every read hits the database.
    assert w2.state() == {"n": 1}
    assert w2.version == 1
    w2.checkpoint("c1")
    assert w1.checkpoints()[0]["name"] == "c1"


def test_fresh_process_loads_previous_state(tmp_path):
    """State persists across processes: a new interpreter sees everything."""
    env = dict(os.environ, WORLD_DIR=str(tmp_path))
    seed = (
        "from world import World; "
        "w = World('xp'); "
        "w.update({'step': 1}, actor='a'); "
        "w.checkpoint('v1'); "
        "print(w.version)"
    )
    r1 = subprocess.run(
        [sys.executable, "-c", seed],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r1.returncode == 0, r1.stderr
    assert r1.stdout.strip() == "1"

    read = (
        "from world import World; "
        "w = World('xp'); "
        "print(w.version); "
        "print(w.state()['step']); "
        "print(w.checkpoints()[0]['name']); "
        "print(w.verify())"
    )
    r2 = subprocess.run(
        [sys.executable, "-c", read],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r2.returncode == 0, r2.stderr
    assert r2.stdout.splitlines() == ["1", "1", "v1", "True"]


def test_rejected_attempts_ignore_idempotency_key(tmp_path):
    """Idempotency dedupes COMMITTED updates only; rejections are evidence."""
    w = make_world(tmp_path, invariants=[no_negative("balance")])
    assert w.update({"balance": 100}, idempotency_key="k") == 1
    for _ in range(2):
        with pytest.raises(InvariantViolation):
            w.update({"balance": -1}, idempotency_key="k")
    assert w.version == 1  # nothing new committed
    assert w.state() == {"balance": 100}
    assert [h["status"] for h in w.history()] == [
        "COMMITTED",
        "REJECTED",
        "REJECTED",
    ]


def test_history_limit_returns_oldest_first(tmp_path):
    w = make_world(tmp_path)
    for i in range(1, 4):
        w.update({"i": i})
    limited = w.history(limit=2)
    assert [h["seq"] for h in limited] == [1, 2]
    assert [h["seq"] for h in w.history()] == [1, 2, 3]


def test_checkpoints_listed_in_creation_order(tmp_path):
    w = make_world(tmp_path)
    w.update({"a": 1})
    w.checkpoint("first")
    w.update({"a": 2})
    w.checkpoint("second")
    assert [(c["name"], c["seq"]) for c in w.checkpoints()] == [
        ("first", 1),
        ("second", 2),
    ]


def test_concurrent_updates_serialize(tmp_path):
    w = make_world(tmp_path, name="conc")
    seqs: list[int] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        seq = make_world(tmp_path, name="conc").update(
            {"i": i}, idempotency_key=f"w{i}"
        )
        with lock:
            seqs.append(seq)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(seqs) == list(range(1, 9))
    assert w.version == 8
    assert w.verify() is True


def test_verify_detects_tampering(tmp_path):
    w = make_world(tmp_path)
    w.update({"a": 1})
    w.update({"b": 2})
    assert w.verify() is True

    cx = sqlite3.connect(w.path)
    cx.execute("UPDATE versions SET state = ? WHERE seq = 1", (json.dumps({"a": 999}),))
    cx.commit()
    cx.close()
    assert w.verify() is False

    # And a broken link (prev_hash) is caught too.
    w2 = make_world(tmp_path, name="p2")
    w2.update({"a": 1})
    cx = sqlite3.connect(w2.path)
    cx.execute("UPDATE versions SET prev_hash = 'tampered' WHERE seq = 1")
    cx.commit()
    cx.close()
    assert w2.verify() is False


def _world_with_rejection(tmp_path):
    w = make_world(tmp_path, "timetravel", invariants=[no_negative("bal")])
    w.update({"bal": 10}, actor="alice")  # seq 1 COMMITTED
    with pytest.raises(InvariantViolation):
        w.update({"bal": -1}, actor="bob", note="bad idea")  # seq 2 REJECTED
    w.update({"bal": 20}, actor="alice")  # seq 3 COMMITTED
    return w


def test_state_version_is_committed_only(tmp_path):
    w = _world_with_rejection(tmp_path)
    assert w.version == 3
    assert w.state() == {"bal": 20}
    assert w.state(version=1) == {"bal": 10}
    assert w.state(version=3) == {"bal": 20}
    # A rejected proposal is not a historical version.
    with pytest.raises(KeyError, match="REJECTED"):
        w.state(version=2)
    with pytest.raises(KeyError, match="unknown version"):
        w.state(version=99)


def test_proposal_audits_rejected_attempts(tmp_path):
    w = _world_with_rejection(tmp_path)
    p = w.proposal(2)
    assert p["status"] == "REJECTED"
    assert p["state"] == {"bal": -1}
    assert p["actor"] == "bob"
    assert "no_negative" in p["note"]
    # Committed rows are auditable too.
    p1 = w.proposal(1)
    assert p1["status"] == "COMMITTED"
    assert p1["state"] == {"bal": 10}
    with pytest.raises(KeyError, match="unknown version"):
        w.proposal(99)


def test_checkpoint_time_travel_still_committed_only(tmp_path):
    w = _world_with_rejection(tmp_path)
    w.checkpoint("good")
    assert w.state(checkpoint="good") == {"bal": 20}


def _deep_dict(depth):
    """A dict nested ``depth`` levels deep."""
    d: dict = {}
    cur = d
    for _ in range(depth):
        cur["a"] = {}
        cur = cur["a"]
    return d


def test_update_rejects_too_deeply_nested_state(tmp_path):
    # CI (3.11) failed on this shape: _canonical raised a raw
    # RecursionError instead of a clean ValueError (Day 27 13:00).
    # 20000 trips the encoder on every supported version (3.12
    # trips at 10000, measured; 3.11 trips below 1500, per CI).
    w = make_world(tmp_path)
    assert w.update({"n": 1}) == 1
    with pytest.raises(ValueError, match="nested too deeply"):
        w.update(_deep_dict(20000))
    assert w.version == 1  # nothing appended


def test_update_many_rejects_too_deeply_nested_state(tmp_path):
    w = make_world(tmp_path)
    with pytest.raises(ValueError, match="nested too deeply"):
        w.update_many([{"n": 1}, _deep_dict(20000)])
    assert w.version == 0  # nothing appended


def _seed_deep_committed_state(w, depth=20000):
    """Seed a deeply nested COMMITTED row with a valid hash chain.

    The library cannot commit a state this deep on every interpreter
    (3.11 raises while canonicalizing 1500 levels; see the Day 27
    13:00 log entry), so the row is written directly with a
    hand-built canonical string: the scenario under test is a world
    file whose deep state was committed elsewhere, for example on
    another interpreter version. ``verify()`` still passes, so the
    seeded chain is genuine, not a forgery.
    """
    from world.core import _row_hash, _utcnow

    w.update({"n": 1})
    deep_text = '{"a":' * depth + "{}" + "}" * depth
    cx = sqlite3.connect(w.path)
    try:
        prev_hash = cx.execute("SELECT hash FROM versions WHERE seq = 1").fetchone()[0]
        timestamp = _utcnow()
        row_hash = _row_hash(
            prev_hash=prev_hash,
            seq=2,
            timestamp=timestamp,
            actor=None,
            note="",
            status="COMMITTED",
            state_text=deep_text,
        )
        cx.execute(
            "INSERT INTO versions(seq, timestamp, actor, note, state,"
            " status, prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (2, timestamp, None, "", deep_text, "COMMITTED", prev_hash, row_hash),
        )
        cx.commit()
    finally:
        cx.close()


def test_loads_state_converts_recursion_error_to_value_error(tmp_path, monkeypatch):
    # The parse ceiling differs per interpreter, so the conversion is
    # pinned by stubbing json.loads to raise exactly what the C
    # parser raises past its nesting limit (Day 27 19:00).
    from world import core

    def _too_deep(_text, **_kw):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(core.json, "loads", _too_deep)
    with pytest.raises(ValueError, match="nested too deeply to parse"):
        core._loads_state("{}")


def test_read_paths_never_raise_raw_recursion_error_on_deep_stored_state(tmp_path):
    # A world file whose deep state was committed on another
    # interpreter version must never surface a raw RecursionError
    # from a read path (Day 27 19:00). Whether the read succeeds or
    # fails cleanly is version-dependent (3.12 trips parsing 20000
    # levels; the loads ceiling differs per interpreter), so the
    # pinned guarantee is the same on every version: no raw
    # RecursionError, and a clean failure names the cause.
    w = make_world(tmp_path)
    _seed_deep_committed_state(w)
    assert w.verify() is True
    for label, fn in [
        ("state", lambda: w.state()),
        ("read", lambda: w.read()),
        ("proposal", lambda: w.proposal(2)),
        ("blame", lambda: w.blame("a")),
        ("redact_field", lambda: w.redact_field("nope", b"x" * 32)),
    ]:
        try:
            result = fn()
        except RecursionError:
            pytest.fail(f"{label}() raised a raw RecursionError")
        except ValueError as e:
            assert "nested too deeply" in str(e), label
        else:
            assert result is not None, label
    assert w.verify() is True


def test_update_on_deep_current_tip_never_appends_half_state(tmp_path):
    # update() parses the current tip before judging: on an
    # interpreter that cannot parse the depth it must fail cleanly
    # with nothing appended, and where it can parse it the shallow
    # replacement commits normally. Either way no raw RecursionError
    # and no half-appended row (Day 27 19:00).
    w = make_world(tmp_path)
    _seed_deep_committed_state(w)
    try:
        seq = w.update({"n": 2})
    except RecursionError:
        pytest.fail("update() raised a raw RecursionError")
    except ValueError as e:
        assert "nested too deeply" in str(e)
        assert w.version == 2  # nothing appended
    else:
        assert seq == 3
        assert w.state() == {"n": 2}
    assert w.verify() is True


def test_update_many_on_deep_current_tip_never_appends_half_state(tmp_path):
    w = make_world(tmp_path)
    _seed_deep_committed_state(w)
    try:
        seqs = w.update_many([{"n": 2}])
    except RecursionError:
        pytest.fail("update_many() raised a raw RecursionError")
    except ValueError as e:
        assert "nested too deeply" in str(e)
        assert w.version == 2  # nothing appended
    else:
        assert seqs == [3]
        assert w.state() == {"n": 2}
    assert w.verify() is True


# Day 30: non-string dict keys must not be silently coerced.
# json.dumps stringifies int/bool/None/float keys, so update({1: "a"})
# used to commit {"1": "a"} with no error, and encrypt_fields on an
# int-keyed secret skipped the field as absent and returned plaintext.


@pytest.mark.parametrize(
    "bad_state",
    [
        {1: "a"},
        {True: "a"},
        {None: "a"},
        {1.5: "a"},
        {(1, 2): "a"},
        {"x": {1: "a"}},
        {"x": [{1: "a"}]},
        {1: "a", "1": "b"},
    ],
)
def test_update_rejects_non_string_keys(tmp_path, bad_state):
    w = make_world(tmp_path)
    with pytest.raises(ValueError, match="keys must be strings"):
        w.update(bad_state, actor="a")
    assert w.version == 0  # nothing appended
    assert w.state() == {}


def test_update_many_rejects_non_string_keys_atomically(tmp_path):
    w = make_world(tmp_path)
    with pytest.raises(ValueError, match="keys must be strings"):
        w.update_many([{"ok": 1}, {1: "a"}], actor="a")
    assert w.version == 0  # validated before the transaction opens


def test_numeric_looking_string_keys_still_commit(tmp_path):
    w = make_world(tmp_path)
    assert w.update({"1": "a", "true": "b", "null": "c"}, actor="a") == 1
    assert w.state() == {"1": "a", "true": "b", "null": "c"}


def test_encrypt_fields_rejects_non_string_keys(tmp_path):
    # The dangerous shape: field "1" does not resolve against the
    # int key 1, so the secret used to come back as plaintext with
    # no key records and no error.
    w = make_world(tmp_path)
    with pytest.raises(ValueError, match="keys must be strings"):
        w.encrypt_fields(b"k" * 32, {1: "secret"}, ["1"])


def test_decrypt_fields_rejects_non_string_keys(tmp_path):
    w = make_world(tmp_path)
    with pytest.raises(ValueError, match="keys must be strings"):
        w.decrypt_fields(b"k" * 32, {"x": {1: "a"}})


def test_string_key_check_is_iterative_on_deep_states(tmp_path):
    # The key walk must not recurse: a deep string-keyed state is
    # judged by the same depth rules as before (clean ValueError
    # where the interpreter encoder trips, commit where it does not).
    w = make_world(tmp_path)
    deep: object = 1
    for _ in range(1200):
        deep = {"a": deep}
    try:
        seq = w.update({"x": deep}, actor="a")
    except RecursionError:
        pytest.fail("update() raised a raw RecursionError")
    except ValueError as e:
        assert "nested too deeply" in str(e)
    else:
        assert seq == 1


def test_checkpoint_and_metadata_length_caps(tmp_path):
    w = World("caps", dir=tmp_path)
    w.update({"a": 1})
    with pytest.raises(ValueError, match="too long"):
        w.checkpoint("x" * 5000)
    with pytest.raises(ValueError, match="actor"):
        w.update({"a": 2}, actor="a" * 201)
    with pytest.raises(ValueError, match="idempotency_key"):
        w.update({"a": 2}, idempotency_key="k" * 201)
    with pytest.raises(ValueError, match="note"):
        w.update({"a": 2}, note="n" * 10_001)
    assert w.version == 1  # nothing appended by rejected writes
