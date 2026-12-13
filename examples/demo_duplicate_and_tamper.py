"""The two failures WORLD exists to prevent, end to end.

Run:
    python examples/demo_duplicate_and_tamper.py

Beat 1, duplicate action: an agent records a payment, the process
dies before it sees the acknowledgement, and the successor retries
the same action. The idempotency key makes the retry return the
original version instead of applying the payment twice, and
reusing the key for a different payment is refused outright.
This covers retries of writes to WORLD itself; an external system
that does not honor idempotency keys can still be double-charged,
which is what the transaction and receipt layer in
docs/TRANSACTIONS.md is for.

Beat 2, tamper detection: someone edits the stored document
directly in SQLite, bypassing WORLD. verify() fails and
verify_report() names the first broken row. The hash chain is
tamper-evident, not immutable: an attacker who rewrites every row
and recomputes every hash produces a chain that verifies, which
is why signed tips (keys held out of band) exist.

Uses a throwaway directory (not ~/.world) so the demo is
self-contained and leaves nothing behind in your home directory.
"""

import os
import sqlite3
import tempfile

os.environ.setdefault("WORLD_DIR", tempfile.mkdtemp(prefix="world-demo-"))

from world import IdempotencyConflictError, World


def main() -> None:
    work = World("payments")

    # Beat 1: the payment lands, the acknowledgement is lost, the
    # successor retries with the same idempotency key.
    seq = work.update(
        {"payments": [{"id": "pay-1", "amount": 500}], "balance": 9500},
        actor="agent-a",
        note="pay vendor invoice 1042",
        idempotency_key="pay-1",
    )
    print(f"payment committed as version {seq}")
    retry = work.update(
        {"payments": [{"id": "pay-1", "amount": 500}], "balance": 9500},
        actor="agent-b",
        note="retry after lost acknowledgement",
        idempotency_key="pay-1",
    )
    print(f"retry returned version {retry}, no duplicate applied")
    print(f"payments on record: {len(work.state()['payments'])}")

    # The same key carrying a different payment is a conflict,
    # never a silent second application.
    try:
        work.update(
            {"payments": [{"id": "pay-1", "amount": 900}], "balance": 9100},
            actor="agent-b",
            idempotency_key="pay-1",
        )
    except IdempotencyConflictError:
        print("same key, different payment: refused")

    print(f"chain valid before tampering: {work.verify()}")

    # Beat 2: edit history directly in SQLite, behind WORLD's back.
    with sqlite3.connect(work.path) as cx:
        cx.execute(
            "UPDATE versions SET state = ? WHERE seq = 1",
            ('{"balance": 99999, "payments": []}',),
        )
    print(f"chain valid after tampering: {work.verify()}")
    report = work.verify_report()
    print(f"first broken row: seq {report['seq']} ({report['reason']})")


if __name__ == "__main__":
    main()
