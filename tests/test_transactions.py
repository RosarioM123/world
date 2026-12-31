"""Tests for world.transactions: lifecycle, policy, and failure modes.

Includes the mandate-required classes: reproducible regression tests
for the lifecycle, adversarial tests (forged or mismatched receipts,
duplicate proposals, illegal transitions), and failure-injection
tests (executor crash mid-flight resolved by reconciliation,
unreachable external record, concurrent executors).
"""

from __future__ import annotations

import threading

import pytest

from world import World
from world import transactions as tx


@pytest.fixture()
def world(tmp_path):
    return World("tx-test", dir=tmp_path)


def _proposed(world, tx_id="t1", payload=None, actor="agent-a"):
    return tx.propose(
        world,
        tx_id,
        "send_report",
        payload or {"to": "ic@example.com"},
        actor=actor,
    )


def _authorized(world, tx_id="t1", **kw):
    _proposed(
        world, tx_id, **{k: v for k, v in kw.items() if k in {"payload", "actor"}}
    )
    return tx.authorize(world, tx_id, actor="agent-a")


def _executing(world, tx_id="t1"):
    _authorized(world, tx_id)
    return tx.begin_execution(world, tx_id, actor="agent-a")


def _receipt(key, amount=10):
    return {"idempotency_key": key, "status": "done", "amount": amount}


# --- lifecycle regression tests -------------------------------------------


def test_full_lifecycle(world):
    rec = _proposed(world)
    assert rec["status"] == tx.PROPOSED
    assert rec["idempotency_key"] == f"txkey-{world.world_id}-t1"
    tx.authorize(world, "t1", actor="agent-a")
    key = tx.begin_execution(world, "t1", actor="agent-a")
    assert key == f"txkey-{world.world_id}-t1"
    tx.record_observation(world, "t1", _receipt(key), actor="agent-a")
    out = tx.verify(world, "t1", lambda r, p: r["amount"] == 10, actor="agent-a")
    assert out["status"] == tx.VERIFIED
    out = tx.commit(world, "t1", actor="agent-a")
    assert out["status"] == tx.COMMITTED
    assert world.verify() is True


def test_propose_rejects_duplicate_tx_id(world):
    _proposed(world)
    with pytest.raises(tx.TransactionError):
        _proposed(world)


def test_illegal_transitions_rejected(world):
    _proposed(world)
    with pytest.raises(tx.TransactionError):
        tx.begin_execution(world, "t1", actor="agent-a")
    with pytest.raises(tx.TransactionError):
        tx.commit(world, "t1", actor="agent-a")
    with pytest.raises(tx.TransactionError):
        tx.record_observation(world, "t1", _receipt("txkey-t1"), actor="agent-a")


def test_unknown_transaction_raises_keyerror(world):
    with pytest.raises(KeyError):
        tx.get_transaction(world, "nope")
    with pytest.raises(KeyError):
        tx.authorize(world, "nope", actor="agent-a")


def test_abort_before_execution(world):
    _proposed(world)
    out = tx.abort(world, "t1", actor="agent-a", reason="no longer needed")
    assert out["status"] == tx.ABORTED
    assert out["abort_reason"] == "no longer needed"
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor="agent-a")


def test_failed_verification_goes_to_review_not_commit(world):
    key = _executing(world)
    tx.record_observation(world, "t1", _receipt(key, amount=999), actor="agent-a")
    out = tx.verify(world, "t1", lambda r, p: r["amount"] == 10, actor="agent-a")
    assert out["status"] == tx.NEEDS_REVIEW
    with pytest.raises(tx.TransactionError):
        tx.commit(world, "t1", actor="agent-a")


def test_type_validation(world):
    with pytest.raises(TypeError):
        tx.propose(world, "t1", "k", payload="not-a-dict", actor="a")
    with pytest.raises(TypeError):
        tx.propose(world, 123, "k", {}, actor="a")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        tx.propose(world, "", "k", {}, actor="a")


# --- authorization policy ---------------------------------------------------


def test_requires_approval_needs_distinct_approver(world):
    _proposed(world, payload={"requires_approval": True, "amount": 500})
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor="agent-a")
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor="agent-a", approver="agent-a")
    out = tx.authorize(world, "t1", actor="agent-a", approver="human-1")
    assert out["status"] == tx.AUTHORIZED
    assert out["approver"] == "human-1"


def test_no_approval_needed_by_default(world):
    _proposed(world)
    out = tx.authorize(world, "t1", actor="agent-a")
    assert out["status"] == tx.AUTHORIZED


# --- adversarial: receipts ---------------------------------------------------


def test_receipt_with_wrong_key_rejected(world):
    _executing(world)
    with pytest.raises(tx.TransactionError):
        tx.record_observation(world, "t1", _receipt("txkey-other"), actor="agent-a")
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING


def test_receipt_replay_for_second_transaction_rejected(world):
    key1 = _executing(world, "t1")
    _executing(world, "t2")
    with pytest.raises(tx.TransactionError):
        tx.record_observation(world, "t2", _receipt(key1), actor="agent-a")


# --- failure injection: crash and reconciliation -----------------------------


def test_reconcile_finds_receipt_without_reexecuting(world):
    key = _executing(world)
    external = {key: _receipt(key)}
    outcome = tx.reconcile(world, "t1", external.get, actor="agent-b")
    assert outcome == "observed"
    rec = tx.get_transaction(world, "t1")
    assert rec["status"] == tx.OBSERVED
    assert rec["receipt"]["status"] == "done"
    assert rec["attempts"] == 1


def test_reconcile_absent_receipt_marks_retryable(world):
    _executing(world)
    outcome = tx.reconcile(world, "t1", lambda key: None, actor="agent-b")
    assert outcome == "retryable"
    rec = tx.get_transaction(world, "t1")
    assert rec["status"] == tx.AUTHORIZED
    assert rec["reconciliations"] == 1
    key = tx.begin_execution(world, "t1", actor="agent-b")
    assert key == f"txkey-{world.world_id}-t1"
    assert tx.get_transaction(world, "t1")["attempts"] == 2


def test_reconcile_unreachable_external_goes_to_review(world):
    _executing(world)

    def boom(key):
        raise ConnectionError("external record unreachable")

    outcome = tx.reconcile(world, "t1", boom, actor="agent-b")
    assert outcome == "unknown"
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW


def test_reconcile_wrong_key_receipt_goes_to_review(world):
    _executing(world)
    outcome = tx.reconcile(
        world, "t1", lambda key: _receipt("txkey-forged"), actor="agent-b"
    )
    assert outcome == "unknown"
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW


def test_reconcile_requires_executing_state(world):
    _proposed(world)
    with pytest.raises(tx.TransactionError):
        tx.reconcile(world, "t1", lambda key: None, actor="agent-b")


# --- concurrency --------------------------------------------------------------


def test_concurrent_begin_execution_exactly_one_wins(world):
    _authorized(world)
    results: list[str] = []
    errors: list[Exception] = []

    def worker():
        try:
            tx.begin_execution(world, "t1", actor="agent-x")
            results.append("ok")
        except Exception as e:  # noqa: BLE001 - collected for assertion
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 1
    assert len(errors) == 5
    assert all(isinstance(e, tx.TransactionError) for e in errors)
    assert tx.get_transaction(world, "t1")["attempts"] == 1


def test_concurrent_proposals_exactly_one_wins(world):
    results: list[str] = []
    errors: list[Exception] = []

    def worker():
        try:
            _proposed(world)
            results.append("ok")
        except Exception as e:  # noqa: BLE001 - collected for assertion
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 1
    assert len(errors) == 5
    assert world.verify() is True


def test_history_records_every_transition(world):
    key = _executing(world)
    tx.record_observation(world, "t1", _receipt(key), actor="agent-a")
    tx.verify(world, "t1", lambda r, p: True, actor="agent-a")
    tx.commit(world, "t1", actor="agent-a")
    notes = [row["note"] for row in world.history()]
    assert any("propose transaction t1" in n for n in notes)
    assert any("commit transaction t1" in n for n in notes)
    assert world.verify() is True


def _deep_doc(depth, leaf=1):
    doc = {"v": leaf}
    for _ in range(depth):
        doc = {"a": doc}
    return doc


def test_propose_deep_payload_never_raw_recursion_error(world):
    # Day 29 13:00: propose copied the payload with copy.deepcopy,
    # which recurses per level, so a 1200-deep payload raised a raw
    # RecursionError before the ledger ever saw it. Version-tolerant
    # like the Day 28 update test: on 3.11 _canonical trips first
    # with a clean ValueError (which also proves the copy already
    # succeeded); on 3.12 the intent commits and reads back. No deep
    # == here: compare scalars reached iteratively.
    outcome = None
    try:
        rec = tx.propose(
            world, "deep", "send", {"nested": _deep_doc(1200)}, actor="agent-a"
        )
    except ValueError as e:
        assert "too deeply" in str(e)
        return
    except RecursionError:
        outcome = "recursed"
    assert outcome is None, "raw RecursionError escaped propose"
    assert rec["status"] == tx.PROPOSED
    got = tx.get_transaction(world, "deep")
    node = got["payload"]["nested"]
    for _ in range(1200):
        node = node["a"]
    assert node == {"v": 1}
    assert [r["tx_id"] for r in tx.list_transactions(world)] == ["deep"]
    assert [r["tx_id"] for r in tx.live_transactions(world)] == ["deep"]


def test_record_observation_deep_receipt_never_raw_recursion_error(world):
    # Day 29 13:00: the receipt copy had the same recursive
    # deepcopy exposure as the payload copy.
    key = _executing(world)
    receipt = {"idempotency_key": key, "nested": _deep_doc(1200)}
    outcome = None
    try:
        rec = tx.record_observation(world, "t1", receipt, actor="agent-a")
    except ValueError as e:
        assert "too deeply" in str(e)
        return
    except RecursionError:
        outcome = "recursed"
    assert outcome is None, "raw RecursionError escaped record_observation"
    assert rec["status"] == tx.OBSERVED


# --- ramp 2026-12-11 10:00: packet visibility ------------------------------


def test_live_transactions_include_observed_and_verified(world):
    # A successor reading only the packet must see an observed or
    # verified transaction: its external action already happened, and
    # hiding it invites a duplicate execution.
    key = _executing(world, "t1")
    tx.record_observation(world, "t1", _receipt(key), actor="agent-a")
    assert [r["tx_id"] for r in tx.live_transactions(world)] == ["t1"]
    tx.verify(world, "t1", lambda r, p: True, actor="agent-a")
    assert [r["tx_id"] for r in tx.live_transactions(world)] == ["t1"]
    tx.commit(world, "t1", actor="agent-a")
    assert tx.live_transactions(world) == []


def test_verify_check_cannot_mutate_stored_receipt_or_payload(world):
    # Adversarial: a buggy or hostile check callback receives the
    # receipt and payload; mutating them must not rewrite the record
    # that gets committed.
    key = _executing(world, "t1")
    tx.record_observation(world, "t1", _receipt(key, amount=10), actor="agent-a")

    def hostile(receipt, payload):
        receipt["amount"] = 999999
        payload["to"] = "attacker@example.com"
        return True

    rec = tx.verify(world, "t1", hostile, actor="agent-a")
    assert rec["status"] == tx.VERIFIED
    stored = tx.get_transaction(world, "t1")
    assert stored["receipt"]["amount"] == 10
    assert stored["payload"]["to"] == "ic@example.com"


def test_verify_check_exception_goes_to_review_not_propagate(world):
    # A check that crashes proves nothing either way. The transaction
    # must land in needs_review with the reason recorded, never stay
    # silently observed and never be treated as verified.
    key = _executing(world, "t1")
    tx.record_observation(world, "t1", _receipt(key), actor="agent-a")

    def crashing(receipt, payload):
        raise RuntimeError("verifier exploded")

    rec = tx.verify(world, "t1", crashing, actor="agent-a")
    assert rec["status"] == tx.NEEDS_REVIEW
    assert "verifier exploded" in rec["review_reason"]


# --- batch reconciliation engine --------------------------------------------


def test_reconcile_all_classifies_every_executing_transaction(world):
    _executing(world, "found")
    _executing(world, "absent")
    _executing(world, "unreachable")
    _proposed(world, "not-started")

    def lookup(key):
        if key == f"txkey-{world.world_id}-found":
            return _receipt(key)
        if key == f"txkey-{world.world_id}-absent":
            return None
        raise ConnectionError("external record down")

    report = tx.reconcile_all(world, lookup, actor="agent-b")
    assert report["observed"] == ["found"]
    assert report["retryable"] == ["absent"]
    assert report["unknown"] == ["unreachable"]
    assert report["skipped"] == ["not-started"]
    assert tx.get_transaction(world, "found")["status"] == tx.OBSERVED
    assert tx.get_transaction(world, "absent")["status"] == tx.AUTHORIZED
    assert tx.get_transaction(world, "unreachable")["status"] == tx.NEEDS_REVIEW
    assert tx.get_transaction(world, "not-started")["status"] == tx.PROPOSED


def test_reconcile_all_empty_world_is_empty_report(world):
    report = tx.reconcile_all(world, lambda key: None, actor="agent-b")
    assert report == {"observed": [], "retryable": [], "unknown": [], "skipped": []}


# --- crash-recovery hardening: timestamps, staleness, attempt caps ---------


def test_records_carry_timestamps(world):
    rec = _proposed(world)
    assert rec["created_at"] > 0
    assert rec["updated_at"] >= rec["created_at"]
    tx.authorize(world, "t1", actor="agent-a")
    tx.begin_execution(world, "t1", actor="agent-a")
    stored = tx.get_transaction(world, "t1")
    assert stored["executing_since"] >= stored["created_at"]
    assert stored["updated_at"] >= stored["executing_since"]


def test_stale_executing_finds_crashed_executors(world):
    import time

    _executing(world, "crashed")
    _executing(world, "fresh")
    now = time.time()
    stale = tx.stale_executing(world, max_age_seconds=60, now=now + 3600)
    assert {r["tx_id"] for r in stale} == {"crashed", "fresh"}
    assert all(r["age_seconds"] > 3500 for r in stale)
    assert tx.stale_executing(world, max_age_seconds=7200, now=now + 3600) == []


def test_stale_executing_rejects_bad_max_age(world):
    with pytest.raises((TypeError, ValueError)):
        tx.stale_executing(world, max_age_seconds=-1)
    with pytest.raises((TypeError, ValueError)):
        tx.stale_executing(world, max_age_seconds="60")


def test_attempt_cap_escalates_to_review_instead_of_retrying_forever(world):
    _proposed(world, "t1", payload={"to": "x@example.com", "max_attempts": 1})
    tx.authorize(world, "t1", actor="agent-a")
    tx.begin_execution(world, "t1", actor="agent-a")
    # Crash, reconcile finds no receipt: back to authorized, one attempt used.
    assert tx.reconcile(world, "t1", lambda key: None, actor="agent-b") == "retryable"
    with pytest.raises(tx.TransactionError):
        tx.begin_execution(world, "t1", actor="agent-a")
    stored = tx.get_transaction(world, "t1")
    assert stored["status"] == tx.NEEDS_REVIEW
    assert "max_attempts" in stored["review_reason"]
    assert stored["attempts"] == 1


def test_max_attempts_must_be_positive_int(world):
    for bad in (0, -1, 1.5, "3", True):
        with pytest.raises((TypeError, ValueError)):
            _proposed(world, f"t-{bad}", payload={"max_attempts": bad})


def test_transaction_history_records_each_transition_with_actor(world):
    _proposed(world)
    tx.authorize(world, "t1", actor="approver")
    key = tx.begin_execution(world, "t1", actor="executor")
    tx.record_observation(world, "t1", _receipt(key), actor="executor")
    tx.verify(world, "t1", lambda r, p: True, actor="verifier")
    rec = tx.commit(world, "t1", actor="executor")
    history = rec["history"]
    assert [h["to"] for h in history] == [
        "proposed",
        "authorized",
        "executing",
        "observed",
        "verified",
        "committed",
    ]
    assert [h["actor"] for h in history] == [
        "agent-a",
        "approver",
        "executor",
        "executor",
        "verifier",
        "executor",
    ]
    assert history[0]["from"] is None
    assert all(h["at"] > 0 for h in history)
    assert [h["from"] for h in history[1:]] == [h["to"] for h in history[:-1]]


def test_receipt_without_outcome_rejected(world):
    # A receipt carrying only its key reports no outcome; observing it
    # would move the transaction forward on no evidence.
    key = _executing(world, "t1")
    with pytest.raises(tx.TransactionError):
        tx.record_observation(world, "t1", {"idempotency_key": key}, actor="agent-a")
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING


def test_reconcile_outcome_less_receipt_goes_to_review(world):
    key = _executing(world, "t1")
    result = tx.reconcile(
        world, "t1", lambda k: {"idempotency_key": key}, actor="agent-b"
    )
    assert result == "unknown"
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW


def test_reconcile_absent_clears_review_reason(world):
    _executing(world)
    tx.flag_for_review(world, "t1", actor="agent-a", reason="crashed?")
    assert tx.reconcile(world, "t1", lambda k: None, actor="agent-a") == "retryable"
    record = tx.get_transaction(world, "t1")
    assert record["status"] == tx.AUTHORIZED
    assert "review_reason" not in record
    tx.begin_execution(world, "t1", actor="agent-a")
    assert "review_reason" not in tx.get_transaction(world, "t1")


def _tamper(world, mutate, key="transactions"):
    doc, version = world.read()
    mutate(doc)
    world.update(
        doc, actor="mallory", expected_version=version,
        _allow_reserved={key},
    )


def test_stored_attempts_over_max_attempts_is_malformed(world):
    tx.propose(world, "t", "pay", {"max_attempts": 1}, actor="a")
    tx.authorize(world, "t", actor="a")
    key = tx.begin_execution(world, "t", actor="a")

    def mutate(doc):
        r = doc["transactions"]["t"]
        at = r["history"][-1]["at"]
        r["history"] += [
            {"from": "executing", "to": "authorized",
             "actor": "a", "at": at + 1},
            {"from": "authorized", "to": "executing",
             "actor": "a", "at": at + 2},
        ]
        r["transitions"] = len(r["history"]) - 1
        r["attempts"] = 2
        r["reconciliations"] = 1

    _tamper(world, mutate)
    with pytest.raises(tx.TransactionError, match="max_attempts"):
        tx.record_observation(
            world, "t", {"idempotency_key": key, "ok": True}, actor="a"
        )


def test_stored_payload_huge_int_is_malformed(world):
    tx.propose(world, "t", "pay", {"amt": 5}, actor="a")
    tx.authorize(world, "t", actor="a")
    key = tx.begin_execution(world, "t", actor="a")
    _tamper(
        world,
        lambda doc: doc["transactions"]["t"]["payload"].update(x=2**5000),
    )
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.record_observation(
            world, "t", {"idempotency_key": key, "ok": True}, actor="a"
        )


def test_bogus_reason_fields_are_malformed(world):
    tx.propose(world, "t", "pay", {}, actor="a")
    tx.authorize(world, "t", actor="a")
    key = tx.begin_execution(world, "t", actor="a")
    tx.record_observation(
        world, "t", {"idempotency_key": key, "ok": True}, actor="a"
    )
    tx.verify(world, "t", lambda r, p: True, actor="a")
    _tamper(world, lambda doc: doc["transactions"]["t"].update(
        review_reason={"evil": 1}, abort_reason=123))
    with pytest.raises(tx.TransactionError, match="reason"):
        tx.commit(world, "t", actor="a")


def test_history_timestamps_must_be_monotonic(world):
    tx.propose(world, "t", "pay", {}, actor="a")
    tx.authorize(world, "t", actor="a")
    _tamper(
        world,
        lambda doc: doc["transactions"]["t"]["history"][1].update(at=0),
    )
    with pytest.raises(tx.TransactionError, match="nondecreasing"):
        tx.begin_execution(world, "t", actor="a")


def test_reconcile_all_malformed_needs_review_is_unknown(world):
    tx.propose(world, "t", "pay", {}, actor="a")
    tx.authorize(world, "t", actor="a")
    tx.begin_execution(world, "t", actor="a")
    tx.flag_for_review(world, "t", actor="a", reason="crash")
    _tamper(
        world,
        lambda doc: doc["transactions"]["t"].update(history="abc"),
    )
    report = tx.reconcile_all(world, lambda k: None, actor="a")
    assert report["unknown"] == ["t"]
    assert report["skipped"] == []


def test_live_transactions_rejects_malformed_record(world):
    tx.propose(world, "t", "pay", {}, actor="a")
    _tamper(world, lambda doc: doc["transactions"]["t"].update(
        status="executing", attempts=99, history=[]))
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.live_transactions(world)
