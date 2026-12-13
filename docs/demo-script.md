# WORLD: 2-minute demo script

Perform live. Spoken lines are quoted; bracketed lines are stage
directions (not spoken). Target pace: unhurried, about 130
words/min. Total spoken: about 260 words. The whole demo is one
command, `python examples/demo_duplicate_and_tamper.py`, whose
output is pinned by `tests/test_examples.py`, so what the script
says will happen is what the terminal prints.

## Setup (do before the clock starts)

- `pip install -e .` done in a fresh venv; terminal open at the
  repo root, font large enough to read from the back row.
- Run the demo once beforehand to confirm it prints cleanly. It
  uses a throwaway directory, so rerunning live is safe.
- Say on the record that the payment data is illustrative.

## The script

**[0:00, to camera]**
"AI agents do work that outlives a session. The failure I care
about is what happens at the boundary: a successor agent that
cannot tell what already happened will do it again, and a record
anyone can quietly edit proves nothing. WORLD is the verifiable
continuity layer for that work."

**[0:25, terminal; run the demo, first lines print]**
"An agent pays a vendor invoice and dies before it sees the
acknowledgement. Its successor retries the same payment with the
same idempotency key. Watch: the retry returns version 1, the
original. One payment on record, not two. And the same key
carrying a different amount is refused outright, never silently
applied."

**[0:55, terminal; tamper lines print]**
"Now the second failure. I edit history directly in SQLite,
behind WORLD's back, inflating the balance. Every verdict,
committed or rejected, sits in a SHA-256 hash-chained log, so
verify fails, and the report names the exact row that broke:
seq 1, hash mismatch."

**[1:25, to camera]**
"Two honest limits. The chain is tamper-evident, not immutable:
rewrite every row and recompute every hash and it verifies,
which is why signed tips with keys held out of band exist. And
idempotency covers writes to WORLD; an external system has to
honor the key too, which is what the transaction and receipt
layer is for."

**[1:50, to camera]**
"Structured state a successor can load, verdicts a verifier can
check, duplicates refused, edits caught. That is WORLD: not
memory, verified continuity."

## If the live demo breaks

- Import error: the venv is not active. `source .venv/bin/activate`
  and rerun; the demo needs nothing beyond the stdlib core.
- Anything else: fall back to `python examples/quickstart.py`
  (rejected overspend stays in the log as evidence) and
  `python examples/handoff_quickstart.py` (Agent B recovers Agent
  A's state from the world name alone). Same story, smaller beats.
