"""Command-line interface for the WORLD primitive: the ``world`` command."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import __version__
from . import fieldcrypto as _fieldcrypto
from .core import (
    _DEFAULT_DIRNAME,
    _DIR_ENV_VAR,
    _NAME_RE,
    ConflictError,
    Invariant,
    InvariantViolation,
    World,
    _canonical,
    _envelopes_at_field,
    _genesis_prev_hash,
    _loads_state,
    _row_hash,
    _row_hash_legacy,
    _validate_field_key_record,
)

#: Largest CLI input file accepted in bytes (``--max-input-bytes``).
#: Same default as the HTTP server's ``max_body_bytes`` (Prompt 8):
#: a local input over this size is refused rather than loaded whole.
_DEFAULT_MAX_INPUT_BYTES = 1_048_576


def _storage_dir(args: argparse.Namespace) -> Path:
    """Resolve the storage dir the way :class:`World` does.

    Raises ValueError (reported cleanly by :func:`main`) when the
    resolved path exists but is not a directory, naming the config
    source, instead of letting a later file operation traceback.
    """
    if args.dir is not None:
        raw, source = args.dir, "--dir"
    else:
        raw = os.environ.get(_DIR_ENV_VAR, str(Path.home() / _DEFAULT_DIRNAME))
        source = f"${_DIR_ENV_VAR}"
    if not raw:
        # Path("") is ".": an empty --dir or WORLD_DIR listed (and
        # exported against) whatever worlds sit in the cwd.
        raise ValueError(f"storage dir must not be empty (check {source})")
    base = Path(raw).expanduser()
    if base.exists() and not base.is_dir():
        raise ValueError(f"storage dir {base} is not a directory (check {source})")
    return base


def _is_world_db(path: Path) -> bool:
    """True when ``path`` is a WORLD primitive database.

    A storage dir can hold other ``.db`` files (for example the SDK
    sidecars); only a file with the primitive's ``versions`` table
    counts as a world. Unreadable files are skipped, never fatal.
    """
    try:
        # Quote the path: a storage dir containing "?" or "#" would
        # otherwise be parsed as URI query/fragment and list breaks.
        with closing(
            sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)
        ) as cx:
            row = cx.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'versions'"
            ).fetchone()
            return row is not None
    except (sqlite3.Error, UnicodeEncodeError, ValueError):
        # A non-UTF-8 .db filename arrives as surrogates and quote()
        # raised UnicodeEncodeError, crashing world list instead of
        # skipping the foreign file.
        return False


def _print_json(value: Any, *, sort_keys: bool = False) -> None:
    """Print a value as indented JSON, compact when too deep.

    The indented encoder recurses one frame per nesting level, so
    a storable 1200-deep state made state/read/proposal/blame/diff
    exit 1 (Day 29 19:00). The compact encoder is the one storage
    canonicalizes with, so any committed state prints compactly.
    Shallow output is unchanged. Depth is measured iteratively
    first (early exit past 200 levels, far under the indented
    encoder's limit on every supported interpreter) because a
    failed indented attempt costs about 50 ms of recursion and
    unwinding before the compact fallback can run; the
    RecursionError catch stays as a backstop.
    """
    stack: list[tuple[Any, int]] = [(value, 0)]
    deep = False
    while stack and not deep:
        node, depth = stack.pop()
        if isinstance(node, dict):
            deep = depth > 200
            stack.extend((child, depth + 1) for child in node.values())
        elif isinstance(node, list):
            deep = depth > 200
            stack.extend((child, depth + 1) for child in node)
    if deep:
        print(json.dumps(value, sort_keys=sort_keys))
        return
    try:
        print(json.dumps(value, indent=2, sort_keys=sort_keys))
    except RecursionError:
        print(json.dumps(value, sort_keys=sort_keys))


def cmd_list(args: argparse.Namespace) -> int:
    base = _storage_dir(args)
    # Only usable world names: a foreign a.b.db or .hidden.db with
    # a versions table listed a "world" every other command then
    # refused as an invalid name.
    names = [
        p.stem
        for p in sorted(base.glob("*.db"))
        if _NAME_RE.fullmatch(p.stem) and _is_world_db(p)
    ]
    print(json.dumps(names))
    return 0


def _world(
    args: argparse.Namespace,
    invariants: list[Invariant] | None = None,
    *,
    must_exist: bool = False,
) -> World:
    if must_exist:
        # Read commands must not create the world they were asked
        # to read: `verify typo-world` created an empty DB and
        # reported ok, and polluted `world list`.
        if not _NAME_RE.fullmatch(args.name or ""):
            raise ValueError(
                f"invalid world name {args.name!r}: "
                "use letters, digits, '-' and '_'"
            )
        db = _storage_dir(args) / f"{args.name}.db"
        if not _is_world_db(db):
            raise ValueError(
                f"no such world {args.name!r} in {_storage_dir(args)}; "
                "run `world init` first"
            )
    return World(args.name, dir=args.dir, invariants=invariants)


def _read_input(path_str: str, *, max_bytes: int) -> str:
    """Read a CLI input file (``-`` for stdin) as text, capped in bytes.

    Reads at most one byte past the cap, so an oversized input is
    refused without loading it whole. Raises ValueError naming the
    source and the cap when over; a missing file raises OSError,
    reported cleanly by :func:`main`, as before.
    """
    if path_str == "-":
        source = "stdin"
        if sys.stdin is None:
            raise ValueError("stdin is closed; cannot read input from stdin")
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw = buf.read(max_bytes + 1)
        else:
            # A text-only stdin (for example a test double whose
            # read() takes no size): read it whole, then cap by
            # encoded byte length below.
            raw = sys.stdin.read().encode("utf-8")
    else:
        source = path_str
        # Expand ~ like --dir/storage paths do: a quoted "~/in.json"
        # (shell never expands it) failed with ENOENT.
        with open(Path(path_str).expanduser(), "rb") as fh:
            raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(
            f"input from {source} is over {max_bytes} bytes"
            " (use --max-input-bytes to raise the cap)"
        )
    return raw.decode("utf-8")


def _parse_json(text: str) -> Any:
    """``json.loads`` with a deeply nested input reported cleanly.

    The C parser raises RecursionError past its nesting limit; the
    CLI reports that as a ValueError (a clean one-line error) rather
    than a traceback, matching the server's 400 for the same input.
    """

    def reject_duplicates(pairs):
        out = {}
        for key, item in pairs:
            if key in out:
                raise ValueError(f"duplicate key {key!r} in input")
            out[key] = item
        return out

    def reject_constant(name: str):
        raise ValueError(f"non-JSON constant {name} in input")

    try:
        return json.loads(
            text,
            object_pairs_hook=reject_duplicates,
            parse_constant=reject_constant,
        )
    except RecursionError as e:
        raise ValueError("input nested too deeply to parse") from e


def _load_json_file(path_str: str, *, max_bytes: int) -> dict[str, Any]:
    data = _parse_json(_read_input(path_str, max_bytes=max_bytes))
    if not isinstance(data, dict):
        raise TypeError("top-level JSON must be an object")
    return data


def cmd_init(args: argparse.Namespace) -> int:
    w = _world(args)
    print(f"initialized world {w.name!r} at {w.path}")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    # Load the input before opening the world: a missing or
    # malformed file must not create the (possibly typo'd) world.
    state = _load_json_file(args.file, max_bytes=args.max_input_bytes)
    w = _world(args)
    try:
        seq = w.update(
            state,
            actor=args.actor,
            note=args.note or "",
            expected_version=args.expected_version,
            idempotency_key=args.idempotency_key,
        )
    except ConflictError as e:
        print(f"conflict: {e}", file=sys.stderr)
        return 1
    except InvariantViolation as e:
        print(f"rejected (seq {e.seq}): {e.reason}", file=sys.stderr)
        return 1
    print(seq)
    return 0


def cmd_update_many(args: argparse.Namespace) -> int:
    """Apply many updates from a JSONL file (one state per line)."""
    text = _read_input(args.file, max_bytes=args.max_input_bytes)
    # split("\n"), not splitlines(): U+2028/U+2029/U+0085 are
    # legal inside JSON strings and splitlines() broke them.
    states = [_parse_json(line) for line in text.split("\n") if line.strip()]
    if not states:
        # An empty file exited 0 with [] and created the world;
        # that is a wrong/truncated file, not a successful batch.
        raise ValueError("update-many file contains no states")
    w = _world(args)
    try:
        seqs = w.update_many(
            states,
            actor=args.actor,
            note=args.note or "",
            expected_version=args.expected_version,
            idempotency_keys=args.idempotency_key,
        )
    except ConflictError as e:
        print(f"conflict: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except InvariantViolation as e:
        print(f"rejected (seq {e.seq}): {e.reason}", file=sys.stderr)
        return 1
    print(json.dumps(seqs))
    return 0


def cmd_state(args: argparse.Namespace) -> int:
    w = _world(args, must_exist=True)
    try:
        state = w.state(version=args.version, checkpoint=args.checkpoint)
    except (KeyError, ValueError, InvariantViolation) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print_json(state, sort_keys=True)
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    """Print {"version": v, "state": doc}: the OCC read half in one call."""
    w = _world(args, must_exist=True)
    state, version = w.read()
    _print_json({"version": version, "state": state}, sort_keys=True)
    return 0


def cmd_checkpoint(args: argparse.Namespace) -> int:
    # Checkpointing a nonexistent world can never succeed;
    # creating it first only hid the typo.
    w = _world(args, must_exist=True)
    try:
        seq = w.checkpoint(args.cp_name)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(seq)
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    w = _world(args, must_exist=True)
    try:
        seq = w.resume(
            args.cp_name,
            actor=args.actor,
            note=args.note,
            expected_version=args.expected_version,
            idempotency_key=args.idempotency_key,
        )
    except KeyError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except ConflictError as e:
        print(f"conflict: {e}", file=sys.stderr)
        return 1
    except InvariantViolation as e:
        print(f"rejected (seq {e.seq}): {e.reason}", file=sys.stderr)
        return 1
    print(seq)
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    w = _world(args, must_exist=True)
    _print_json(
        w.history(limit=args.limit, since_seq=args.since_seq, tail=args.tail)
    )
    return 0


def cmd_proposal(args: argparse.Namespace) -> int:
    w = _world(args, must_exist=True)
    try:
        proposal = w.proposal(args.seq)
    except KeyError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print_json(proposal, sort_keys=True)
    return 0


def cmd_checkpoints(args: argparse.Namespace) -> int:
    w = _world(args, must_exist=True)
    _print_json(w.checkpoints())
    return 0


def _memory_store(args: argparse.Namespace):
    """Open an existing memory store read-side; never create one.

    MemoryStore.__init__ executes its schema, so pointing a read
    command at a foreign world DB created memory tables inside
    it. Check the schema read-only first and refuse foreign DBs
    without touching them.
    """
    from .memory import MemoryStore

    path = Path(args.db).expanduser()
    if not path.is_file():
        raise ValueError(f"memory store not found: {path}")
    if not _is_memory_store(path):
        raise ValueError(f"not a memory store: {path}")
    return MemoryStore(path)


def _is_memory_store(path: Path) -> bool:
    """True when ``path`` is a SQLite file with the memory schema."""
    try:
        with closing(
            sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)
        ) as cx:
            tables = {
                row[0]
                for row in cx.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
    except sqlite3.Error:
        return False
    return {"facts", "memory_ledger"} <= tables


def _refuse_foreign_db(path: Path) -> None:
    """Refuse to write memory tables into someone else's database.

    The read side already refuses foreign DBs untouched, but the
    write side (remember/import) created facts/memory_ledger
    inside a world DB, after which stats treated the world as a
    memory store. A missing or empty file is a fresh store; an
    existing file must already carry the memory schema.
    """
    if (
        path.is_file()
        and path.stat().st_size > 0
        and not _is_memory_store(path)
    ):
        raise ValueError(
            f"refusing to write memory tables into foreign database: {path}"
        )


def cmd_memory_stats(args: argparse.Namespace) -> int:
    with closing(_memory_store(args)) as store:
        _print_json(store.stats())
    return 0


def cmd_memory_verify(args: argparse.Namespace) -> int:
    with closing(_memory_store(args)) as store:
        ok = store.verify_ledger()
    if ok:
        print("ok")
        return 0
    print("FAILED: memory ledger verification failed", file=sys.stderr)
    return 1


def cmd_memory_recall(args: argparse.Namespace) -> int:
    with closing(_memory_store(args)) as store:
        hits = store.recall(
            args.query, limit=args.limit,
            subject=args.subject, predicate=args.predicate,
        )
    _print_json([
        {
            "subject": h.fact.subject,
            "predicate": h.fact.predicate,
            "object": h.fact.object,
            "text": h.fact.text,
            "score": h.score,
            "fts_rank": h.fts_rank,
            "vector_rank": h.vector_rank,
        }
        for h in hits
    ])
    return 0


def cmd_memory_export(args: argparse.Namespace) -> int:
    with closing(_memory_store(args)) as store:
        _print_json(store.export_facts(subject=args.subject))
    return 0


def _fact_json(fact) -> dict:
    return {
        "id": fact.id,
        "subject": fact.subject,
        "predicate": fact.predicate,
        "object": fact.object,
        "text": fact.text,
        "valid_from": fact.valid_from,
        "valid_to": fact.valid_to,
        "recorded_at": fact.recorded_at,
        "superseded_at": fact.superseded_at,
        "supersedes_id": fact.supersedes_id,
    }


def cmd_memory_history(args: argparse.Namespace) -> int:
    with closing(_memory_store(args)) as store:
        facts = store.history(args.subject, args.predicate)
    _print_json([_fact_json(f) for f in facts])
    return 0


def cmd_memory_current(args: argparse.Namespace) -> int:
    with closing(_memory_store(args)) as store:
        fact = store.current(args.subject, args.predicate)
    _print_json(_fact_json(fact) if fact is not None else None)
    return 0


def cmd_memory_subjects(args: argparse.Namespace) -> int:
    with closing(_memory_store(args)) as store:
        _print_json(store.subjects())
    return 0


def cmd_memory_remember(args: argparse.Namespace) -> int:
    """Write one fact, creating the store if needed.

    The write side of the memory CLI: without it, seeding a store
    from the shell meant writing Python or importing a dump.
    """
    from .memory import MemoryStore

    path = Path(args.db).expanduser()
    _refuse_foreign_db(path)
    with closing(MemoryStore(path)) as store:
        fact = store.remember(
            args.subject,
            args.predicate,
            args.object,
            args.text,
            valid_from=args.valid_from,
            valid_to=args.valid_to,
        )
    _print_json(_fact_json(fact))
    return 0


def cmd_memory_retract(args: argparse.Namespace) -> int:
    """Withdraw the current belief; the store must already exist."""
    with closing(_memory_store(args)) as store:
        fact = store.retract(args.subject, args.predicate)
    _print_json(_fact_json(fact) if fact is not None else None)
    return 0


def cmd_memory_belief_at(args: argparse.Namespace) -> int:
    """The bitemporal query: believed then, about then."""
    with closing(_memory_store(args)) as store:
        fact = store.belief_at(
            args.subject,
            args.predicate,
            as_of_valid=args.as_of_valid,
            as_of_recorded=args.as_of_recorded,
        )
    _print_json(_fact_json(fact) if fact is not None else None)
    return 0


def cmd_memory_beliefs(args: argparse.Namespace) -> int:
    """Everything the store currently believes, as JSON."""
    with closing(_memory_store(args)) as store:
        facts = store.current_beliefs(args.subject)
    _print_json([_fact_json(f) for f in facts])
    return 0


def cmd_memory_import(args: argparse.Namespace) -> int:
    """Restore an export dump into a new/empty memory store."""
    from .memory import MemoryStore

    data = _parse_json(
        _read_input(args.file, max_bytes=args.max_input_bytes)
    )
    if not isinstance(data, list):
        raise ValueError(  # noqa: TRY004 - CLI input shape
            "memory import file must be a JSON array"
        )
    path = Path(args.db).expanduser()
    _refuse_foreign_db(path)
    # Parse first, create second: a malformed dump must not leave a
    # fresh empty .db behind that looks like a successful restore.
    # Record-level validation happens inside import_facts, after
    # the file exists, so clean up a store this call created.
    existed = path.exists()
    # Resolve before creation: through a symlink, cleanup
    # unlinked the link but left the created target DB behind.
    resolved = path.resolve()
    try:
        with closing(MemoryStore(path)) as store:
            count = store.import_facts(data)
            ok = store.verify_ledger()
    except Exception:
        if not existed:
            for base in (path, resolved):
                for suffix in ("", "-wal", "-shm"):
                    Path(f"{base}{suffix}").unlink(missing_ok=True)
        raise
    if not ok:
        raise ValueError("imported store failed ledger verification")
    _print_json({"imported": count, "db": str(path)})
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    w = _world(args, must_exist=True)
    report = w.verify_report()
    if report["ok"]:
        print("ok")
        return 0
    print(
        f"FAILED: hash chain broken at seq {report['seq']} ({report['reason']})",
        file=sys.stderr,
    )
    return 1


def _diff_values(old: Any, new: Any, prefix: str, out: list[dict[str, Any]]) -> None:
    # Explicit stack, not recursion: a storable state can nest past
    # the interpreter recursion limit (Day 29), and `world diff`
    # must still walk it. Items are ("pair", old, new, path) to
    # compare or ("emit", record) for an added or removed key,
    # which is a leaf. Children are pushed in reverse order so
    # popping visits depth-first, in sorted-key and list-index
    # order, exactly the order the recursive walk emitted changes.
    stack: list[tuple[Any, ...]] = [("pair", old, new, prefix)]
    while stack:
        item = stack.pop()
        if item[0] == "emit":
            out.append(item[1])
            continue
        _, old, new, prefix = item
        children: list[tuple[Any, ...]] = []
        if isinstance(old, dict) and isinstance(new, dict):
            for key in sorted(set(old) | set(new)):
                path = f"{prefix}.{key}" if prefix else str(key)
                if key not in old:
                    children.append(
                        (
                            "emit",
                            {
                                "path": path,
                                "change": "added",
                                "old": None,
                                "new": new[key],
                            },
                        )
                    )
                elif key not in new:
                    children.append(
                        (
                            "emit",
                            {
                                "path": path,
                                "change": "removed",
                                "old": old[key],
                                "new": None,
                            },
                        )
                    )
                else:
                    children.append(("pair", old[key], new[key], path))
            stack.extend(reversed(children))
        elif isinstance(old, list) and isinstance(new, list):
            for i in range(max(len(old), len(new))):
                path = f"{prefix}.{i}" if prefix else str(i)
                if i >= len(old):
                    children.append(
                        (
                            "emit",
                            {
                                "path": path,
                                "change": "added",
                                "old": None,
                                "new": new[i],
                            },
                        )
                    )
                elif i >= len(new):
                    children.append(
                        (
                            "emit",
                            {
                                "path": path,
                                "change": "removed",
                                "old": old[i],
                                "new": None,
                            },
                        )
                    )
                else:
                    children.append(("pair", old[i], new[i], path))
            stack.extend(reversed(children))
        elif not _canon_equal(old, new):
            out.append({"path": prefix, "change": "modified", "old": old, "new": new})


def _canon_equal(a: Any, b: Any) -> bool:
    """Canonical-JSON equality: 1, True, and 1.0 are distinct values.

    Plain ``==`` equates them, so a type-changing edit was invisible
    to immutable_fields/respect_locks. JSON text distinguishes them.
    Iterative structural comparison: the json.dumps form recursed
    out on very deep values and the ``==`` fallback recursed too,
    leaking a raw RecursionError instead of a verdict.
    """
    stack = [(a, b)]
    while stack:
        left, right = stack.pop()
        if left is right:
            continue
        if type(left) is not type(right):
            return False
        if isinstance(left, dict):
            if len(left) != len(right) or set(left) != set(right):
                return False
            stack.extend((left[key], right[key]) for key in left)
        elif isinstance(left, list):
            if len(left) != len(right):
                return False
            stack.extend(zip(left, right, strict=True))
        elif isinstance(left, float):
            # repr distinguishes -0.0 from 0.0 as JSON text does;
            # NaN is unequal to everything, including itself.
            if math.isnan(left) or math.isnan(right) or repr(left) != repr(right):
                return False
        elif left != right:
            return False
    return True


def cmd_blame(args: argparse.Namespace) -> int:
    w = _world(args, must_exist=True)
    try:
        result = w.blame(args.path, version=args.version)
    except (KeyError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print_json(result, sort_keys=True)
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    w = _world(args, must_exist=True)
    try:
        old = w.state(version=args.from_version)
        new = (
            w.state(version=args.to_version)
            if args.to_version is not None
            else w.state()
        )
    except (KeyError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    out: list[dict[str, Any]] = []
    _diff_values(old, new, "", out)
    _print_json(out, sort_keys=True)
    return 0


def _envelope_key_ids(state: Any, prefix: str = "") -> list[tuple[str, str]]:
    """``(dot path, key_id)`` for every encryption envelope in a state.

    Paths use the same dot notation as :meth:`World.decrypt_fields`
    (numeric parts for list indices).
    """
    # Explicit stack, not recursion: a storable state can nest past
    # the interpreter recursion limit (Day 29), and the import
    # envelope scan runs after the version is already imported, so
    # tripping here reported a partial import as a failure. Items
    # are ("node", value, path) to walk or ("found", key_id, path)
    # for an envelope, which is a leaf. Children are pushed in
    # reverse order so popping visits depth-first, in dict
    # insertion order and list order, exactly the order the
    # recursive walk found envelopes. The envelope check runs on
    # every child before descending, so an envelope sitting
    # directly in a list is found too; the recursive walk checked
    # dict values only and silently missed those.
    found: list[tuple[str, str]] = []
    # None marks the root when no prefix is given: "" as the root
    # path collapsed a leading empty-string key, reporting an
    # envelope at {"": {"a": env}} as field "a" instead of ".a".
    root: str | None = prefix if prefix else None
    stack: list[tuple[str, Any, str | None]] = [("node", state, root)]
    while stack:
        kind, node, path = stack.pop()
        if kind == "found":
            found.append((path or "", node))
            continue
        if isinstance(node, dict):
            items = [
                (value, str(key) if path is None else f"{path}.{key}")
                for key, value in node.items()
            ]
        elif isinstance(node, list):
            items = [
                # A top-level list keeps its pinned ".0" path
                # quirk; only dict keys get the bare-key root.
                (value, f".{i}" if path is None else f"{path}.{i}")
                for i, value in enumerate(node)
            ]
        else:
            items = []
        for value, child_path in reversed(items):
            if _fieldcrypto.is_envelope(value):
                stack.append(("found", str(value.get("key_id", "")), child_path))
            else:
                stack.append(("node", value, child_path))
    return found


def cmd_export(args: argparse.Namespace) -> int:
    """Dump every proposal row as JSONL (committed and rejected).

    The first line names the source world; each row carries its
    chain ``hash``; checkpoints follow as ``{"type": "checkpoint",
    ...}`` lines with their pinned hash, and wrapped field keys as
    ``{"type": "field_key", ...}`` lines, so an import that
    restores this world's identity restores decryptability. The wrapped
    keys are useless without the master key, which is never stored in
    the world and must be carried separately. Envelopes are bound to
    this world's world_id (AAD; legacy envelopes to its name), so
    importing into a world with a different identity keeps the
    ciphertext but decryption fails authentication there by design;
    see ``cmd_import``.
    """
    if args.file == "":
        # An unset shell variable (--file "$OUT") must not dump
        # the full export, wrapped field keys included, to stdout.
        raise ValueError("--file must not be empty; use '-' for stdout")
    if args.file and args.file != "-":
        # Refuse the world's own db and sidecars before opening it:
        # opening runs hot-journal recovery, which deletes a
        # -journal file, so checking only afterwards still
        # destroyed the sidecar the refusal exists to protect.
        target = Path(args.file).expanduser().resolve()
        base = _storage_dir(args).expanduser().resolve()
        own_paths = {
            Path(str(base / f"{args.name}.db") + suffix).resolve()
            for suffix in ("", "-wal", "-shm", "-journal")
        }
        if target in own_paths:
            raise ValueError(
                f"refusing to export over the world's own database {target}"
            )
    w = _world(args, must_exist=True)
    if args.file and args.file != "-":
        target = Path(args.file).expanduser().resolve()
        own = {w.path.resolve()}
        own.update(
            Path(str(w.path) + suffix).resolve()
            for suffix in ("-wal", "-shm", "-journal")
        )
        if target in own:
            raise ValueError(
                f"refusing to export over the world's own database {target}"
            )
        # The path check alone missed two destructive targets: any
        # other world's .db file (exporting over it destroys that
        # world), and a hardlink to a database file under an
        # innocent name (same inode, different path). Refuse any
        # existing world database, any .db target inside the
        # storage dir, and any file sharing an inode with a world
        # database or its wal/shm/journal sidecars. The journal
        # sidecar was missing: exporting over <world>.db-journal
        # overwrote live rollback data.
        storage = w.path.parent.resolve()
        if target.suffix.lower() == ".db" and target.parent == storage:
            raise ValueError(
                f"refusing to export over a database file in the storage dir {target}"
            )
        if target.exists():
            # Any existing world database, whatever its name: an
            # uppercase .DB suffix or a hardlink under an innocent
            # name is still the same database file, and writing
            # the export over it destroys that world.
            if _is_world_db(target):
                raise ValueError(f"refusing to export over a world database {target}")
            protected = list(own)
            for db in storage.iterdir():
                if db.suffix.lower() == ".db" and _is_world_db(db):
                    protected.append(db.resolve())
                    protected.extend(
                        Path(str(db) + suffix).resolve()
                        for suffix in ("-wal", "-shm", "-journal")
                    )
            for candidate in protected:
                try:
                    if candidate.exists() and os.path.samefile(target, candidate):
                        raise ValueError(
                            "refusing to export over a file linked to "
                            f"a world database {target}"
                        )
                except OSError:
                    continue
    lines = [
        json.dumps(
            {"type": "world", "name": w.name, "world_id": w.world_id},
            sort_keys=True,
        )
    ]
    # One read snapshot for rows, checkpoints, and field keys: a
    # concurrent writer must not split the export across instants.
    snapshot = w._export_snapshot()
    lines += [json.dumps(row, sort_keys=True) for row in snapshot["rows"]]
    # Checkpoints ride along with their source pin; import
    # validates the pin against the exported row hash, then
    # re-pins to the remapped row in the new chain.
    lines += [
        json.dumps({"type": "checkpoint", **record}, sort_keys=True)
        for record in snapshot["checkpoints"]
    ]
    lines += [
        json.dumps({"type": "field_key", **record}, sort_keys=True)
        for record in snapshot["field_keys"]
    ]
    text = "\n".join(lines) + ("\n" if lines else "")
    if args.file and args.file != "-":
        # The export carries the full state and wrapped field keys,
        # so the file is private like the database: created 0o600,
        # and an existing file is tightened before any content
        # lands in it (write_text kept a pre-existing 0o644).
        # Write the expanded path the checks validated: os.open on
        # the literal "~/out.jsonl" landed the export in ./~/ .
        fd = os.open(
            Path(args.file).expanduser(),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = -1
                fh.write(text)
        finally:
            if fd >= 0:
                os.close(fd)
    else:
        print(text, end="")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    """Replay an export file's COMMITTED rows as new updates.

    The import builds a fresh hash chain (new timestamps, new hashes);
    use ``export`` + ``verify`` on the source for audit fidelity. Rejected
    rows are skipped: they were never state, only evidence. Checkpoint
    lines are restored re-pinned to the remapped seq of the row they
    named, after validating the carried pin against that row's
    exported hash (a mismatch refuses the import before anything
    lands); legacy exports without checkpoint lines import as before.

    The exported chain is verified from genesis before anything
    lands (see below), and each row imports under a deterministic
    idempotency key, so re-importing the same export appends
    nothing instead of duplicating history.

    Escrowed field keys from the export are stored alongside the
    replay, each re-tagged with the new seq of the first imported
    version whose state holds its envelope, so encrypted fields stay
    decryptable when the target restores the source identity (a fresh
    target adopts the source world_id; envelopes are bound to it, and
    legacy envelopes to the source name). Two warnings, both on
    stderr, cover the cases where decryptability does not survive:
    an imported envelope with no escrowed key (the export predates
    key export, or the field was redacted in the source), and an
    import into a world whose identity differs from the source.
    """
    text = _read_input(args.file, max_bytes=args.max_input_bytes)
    source_name: str | None = None
    source_world_id: str | None = None
    key_records: list[dict[str, Any]] = []
    checkpoint_records: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    seen_content = False
    # split("\n"), not splitlines(): U+2028/U+2029/U+0085 inside
    # a JSON string are data, not line breaks (update-many
    # already learned this; import had not).
    for line in text.split("\n"):
        if not line.strip():
            continue
        row = _parse_json(line)
        if not isinstance(row, dict):
            raise TypeError("export line must be a JSON object")
        line_type = row.get("type")
        # Unknown keys are refused per line type: a typo'd
        # pinned_hash or world_id used to import cleanly with the
        # pin or the source identity silently dropped, and extra
        # row keys rode along as unauthenticated claims.
        allowed_keys = {
            "world": {"type", "name", "world_id"},
            "field_key": {
                "type",
                "key_id",
                "seq",
                "field",
                "wrapped_key",
                "key_fp",
                "created_at",
            },
            "checkpoint": {"type", "name", "seq", "timestamp", "pinned_hash"},
            None: {"seq", "timestamp", "actor", "note", "status", "state", "hash"},
        }.get(line_type)
        if allowed_keys is not None:
            unknown = sorted(set(row) - allowed_keys)
            if unknown:
                raise ValueError(
                    f"malformed export: unknown key {unknown[0]!r} "
                    f"on {line_type or 'version'} line"
                )
        if line_type == "world":
            # Export writes exactly one header, first. A second
            # header silently replaced the source name the
            # decryptability warning reports, and a header after
            # the rows was accepted as if it headed the file.
            if seen_content:
                raise ValueError(
                    "malformed export: world header must be the "
                    "first line and appear once"
                )
            source_name = row.get("name")
            if not isinstance(source_name, str) or not source_name:
                raise ValueError("malformed export header: missing world name")
            try:
                source_name.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(
                    "malformed export header: name must not contain lone surrogates"
                ) from None
            raw_world_id = row.get("world_id")
            if raw_world_id is not None:
                if (
                    not isinstance(raw_world_id, str)
                    or len(raw_world_id) != 32
                    or any(c not in "0123456789abcdef" for c in raw_world_id)
                ):
                    raise ValueError("malformed export header: bad world_id")
                source_world_id = raw_world_id
            seen_content = True
        elif line_type == "field_key":
            seen_content = True
            for field in ("key_id", "field", "wrapped_key", "key_fp", "created_at"):
                if field not in row:
                    raise ValueError(f"malformed field_key record: missing {field!r}")
                if not isinstance(row[field], str):
                    raise TypeError(
                        f"malformed field_key record: {field!r} must be a string"
                    )
            if row.get("seq") is not None and type(row.get("seq")) is not int:
                raise ValueError("malformed field_key record: 'seq' must be an integer")
            key_records.append(
                {
                    "key_id": row["key_id"],
                    "seq": row.get("seq"),
                    "field": row["field"],
                    "wrapped_key": row["wrapped_key"],
                    "key_fp": row["key_fp"],
                    "created_at": row["created_at"],
                }
            )
        elif line_type == "checkpoint":
            seen_content = True
            name = row.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("malformed checkpoint record: missing 'name'")
            try:
                name.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(
                    "malformed checkpoint record: name must not contain lone surrogates"
                ) from None
            if not _NAME_RE.fullmatch(name):
                # _restore_checkpoint enforces this after replay;
                # checking only there imported every version first
                # and a retry then duplicated history.
                raise ValueError(
                    f"malformed checkpoint record: invalid checkpoint name {name!r}"
                )
            if type(row.get("seq")) is not int or row["seq"] < 1:
                raise ValueError(
                    "malformed checkpoint record: 'seq' must be a positive integer"
                )
            pinned = row.get("pinned_hash")
            if pinned is not None and (
                not isinstance(pinned, str)
                or len(pinned) != 64
                or any(c not in "0123456789abcdef" for c in pinned)
            ):
                raise ValueError(
                    "malformed checkpoint record: 'pinned_hash' must be"
                    " a 64-char hex hash or null"
                )
            checkpoint_records.append(
                {"name": name, "seq": row["seq"], "pinned_hash": pinned}
            )
        elif line_type is not None:
            raise ValueError(f"unknown export line type {line_type!r}")
        else:
            seen_content = True
            rows.append(row)
    # Validate every row and key record up front so a malformed
    # export aborts before anything is imported, with a clean error
    # instead of a partial import that a retry then duplicates.
    # Seq must be strictly increasing integers and status one of the
    # two verdicts: out-of-order rows used to build a wrong timeline
    # and a lowercase "committed" was silently counted as rejected.
    previous_seq: int | None = None
    for row in rows:
        seq = row.get("seq")
        if type(seq) is not int or seq < 1:
            raise ValueError(
                f"malformed export row: 'seq' must be a positive integer, got {seq!r}"
            )
        if previous_seq is not None and seq <= previous_seq:
            raise ValueError(
                f"malformed export: seq {seq} does not follow "
                f"{previous_seq}; rows must be in increasing seq order"
            )
        previous_seq = seq
        if row.get("status") not in ("COMMITTED", "REJECTED"):
            raise ValueError(
                f"malformed export row seq {seq}: 'status' must be "
                f"COMMITTED or REJECTED, got {row.get('status')!r}"
            )
        for name in ("note", "actor", "timestamp"):
            if row.get(name) is not None and not isinstance(row.get(name), str):
                raise ValueError(
                    f"malformed export row seq {seq}: {name!r} must be a string"
                )
            if isinstance(row.get(name), str):
                try:
                    row[name].encode("utf-8")
                except UnicodeEncodeError:
                    raise ValueError(
                        f"malformed export row seq {seq}: {name!r} must "
                        "not contain lone surrogates"
                    ) from None
        # Actor/note limits core enforces at replay: checking
        # only stringness here aborted mid-replay with earlier
        # rows already imported.
        actor = row.get("actor")
        if isinstance(actor, str) and (not actor or len(actor) > 200):
            raise ValueError(
                f"malformed export row seq {seq}: 'actor' must be "
                "non-empty and at most 200 chars"
            )
        note = row.get("note")
        if isinstance(note, str) and len(note) > 10_000:
            raise ValueError(
                f"malformed export row seq {seq}: 'note' is too "
                "long (max 10000)"
            )
        if row.get("status") != "COMMITTED":
            continue
        if "state" not in row:
            raise ValueError(
                f"malformed export row seq {row.get('seq')}: missing 'state'"
            )
        if not isinstance(row["state"], dict):
            raise TypeError(
                f"malformed export row seq {row.get('seq')}: 'state' must be an object"
            )
        # Canonicalize now: a surrogate string, non-finite number,
        # or too-deep state must abort before row 1 lands, not
        # midway through the replay.
        try:
            _canonical(row["state"])
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"malformed export row seq {seq}: state is not storable: {e}"
            ) from e
    # Verify the exported chain from genesis before importing
    # anything. Export rows carry their chain hash but import used
    # to replay state without recomputing it, so a state edited in
    # the export file imported cleanly and the new chain verified.
    # A headed export (every modern export) must carry a hash on
    # every row and verify end to end under the source name,
    # legacy v1 hashes only as a prefix, mirroring verify_report.
    # A headerless legacy export whose rows all carry hashes is
    # verified under the target name (the only name it can be
    # checked against); headerless rows with no hashes at all are
    # the pre-hash format and import unverified, as before. Mixed
    # hashed and unhashed rows are refused: dropping one hash must
    # not exempt one row from verification.
    hashed = [row for row in rows if row.get("hash") is not None]
    if rows and (source_name is not None or hashed):
        if len(hashed) != len(rows):
            raise ValueError(
                "malformed export: every row must carry its chain "
                "hash; refusing to import an export with missing hashes"
            )
        prev_hash = _genesis_prev_hash(source_name or args.name)
        seen_v2_only = False
        for expected_seq, row in enumerate(rows, start=1):
            if row["seq"] != expected_seq:
                raise ValueError(
                    f"malformed export: seq {row['seq']} breaks the "
                    f"chain at position {expected_seq}; refusing to import"
                )
            if not isinstance(row.get("timestamp"), str) or not isinstance(
                row.get("note"), str
            ):
                raise ValueError(  # noqa: TRY004 - malformed export, CLI value error
                    f"malformed export row seq {row['seq']}: 'timestamp' "
                    "and 'note' must be strings to verify the chain hash"
                )
            if not isinstance(row.get("state"), dict):
                raise ValueError(  # noqa: TRY004 - malformed export, CLI value error
                    f"malformed export row seq {row['seq']}: 'state' "
                    "must be an object to verify the chain hash"
                )
            kwargs = {
                "prev_hash": prev_hash,
                "seq": row["seq"],
                "timestamp": row["timestamp"],
                "actor": row.get("actor"),
                "note": row["note"],
                "status": row["status"],
                "state_text": _canonical(row["state"]),
            }
            if row["hash"] == _row_hash(**kwargs):
                seen_v2_only = True
            elif seen_v2_only or row["hash"] != _row_hash_legacy(**kwargs):
                raise ValueError(
                    f"export row seq {row['seq']} does not match its "
                    "chain hash; the export was tampered with or "
                    "corrupted, refusing to import"
                )
            prev_hash = row["hash"]
    # Field-key records get the same up-front treatment: an empty
    # key_id, a surrogate string, or conflicting duplicates used to
    # fail in store_field_keys only after versions were imported.
    seen_keys: dict[str, dict[str, Any]] = {}
    for record in key_records:
        _validate_field_key_record(record)
        prior = seen_keys.get(record["key_id"])
        if prior is not None and prior != record:
            raise ValueError(
                f"conflicting field_key records for key_id {record['key_id']!r}"
            )
        seen_keys[record["key_id"]] = record
    key_records = list(seen_keys.values())
    # Checkpoint records likewise: the pinned seq must be a
    # COMMITTED row in this export, and a carried pin must match
    # that row's exported hash. A mismatch means the export was
    # tampered with or the checkpoint was repointed in the source;
    # refuse before importing anything rather than re-pin blindly.
    # Legacy exports carry no checkpoint lines and skip all of this.
    rows_by_seq = {row["seq"]: row for row in rows}
    seen_checkpoints: dict[str, dict[str, Any]] = {}
    for record in checkpoint_records:
        prior = seen_checkpoints.get(record["name"])
        if prior is not None and prior != record:
            raise ValueError(f"conflicting checkpoint records for {record['name']!r}")
        seen_checkpoints[record["name"]] = record
        target = rows_by_seq.get(record["seq"])
        if target is None or target.get("status") != "COMMITTED":
            raise ValueError(
                f"malformed export: checkpoint {record['name']!r} pins"
                f" seq {record['seq']}, which is not a committed row"
                " in this export; refusing to import"
            )
        pinned = record["pinned_hash"]
        if pinned is not None:
            row_hash = target.get("hash")
            if row_hash is None:
                print(
                    f"warning: checkpoint {record['name']!r} carries a"
                    " pin but its row has no exported hash to validate"
                    " it against; re-pinning to the imported row.",
                    file=sys.stderr,
                )
            elif row_hash != pinned:
                raise ValueError(
                    f"checkpoint {record['name']!r} pin does not match"
                    f" the exported row hash at seq {record['seq']};"
                    " refusing to import"
                )
    checkpoint_records = list(seen_checkpoints.values())
    if not rows:
        if source_name is None or key_records:
            # A truly empty/truncated file (no header) is refused;
            # a header-only file is the export of an empty world
            # and must round-trip, identity included.
            raise ValueError("import file contains no export rows")
        w = _world(args)
        if source_world_id is not None and source_world_id != w.world_id:
            if w.version == 0 and not w.history():
                w._adopt_world_id(source_world_id)
            else:
                print(
                    "warning: this export is bound to a different "
                    "world_id; its signed events will verify as "
                    "foreign here and append_event will refuse to "
                    "extend that log.",
                    file=sys.stderr,
                )
        print("imported 0 versions, skipped 0 rejected")
        return 0
    w = _world(args)
    existing_keys = {record["key_id"]: record for record in w.field_keys()}
    # Predict the seq each imported envelope will land at, so an
    # existing key whose remapped seq would differ is refused
    # before any version imports instead of after.
    history = w.history()
    next_seq = (history[-1]["seq"] + 1) if history else 1
    # Each imported row lands under a deterministic idempotency key
    # bound to the source identity, its seq, and its verified chain
    # hash (or its content, for pre-hash legacy rows). Re-importing
    # the same export is therefore a no-op instead of duplicating
    # history, and retrying a partially landed import resumes
    # where it stopped. Prediction accounts for rows already here.
    source_identity = source_world_id or source_name or args.name

    def import_key(row: dict[str, Any]) -> str:
        material = row.get("hash") or _canonical(row["state"])
        digest = hashlib.sha256(
            f"{source_identity}:{row['seq']}:{material}".encode()
        ).hexdigest()
        return f"world-import:{digest}"

    with closing(w._connect()) as cx:
        already_imported = {
            str(r["key"]): r["seq"]
            for r in cx.execute("SELECT key, seq FROM idempotency")
            if str(r["key"]).startswith("world-import:")
        }
        existing_states = {
            r["seq"]: r["state"]
            for r in cx.execute("SELECT seq, state FROM versions")
            if type(r["seq"]) is int
        }
    # A pre-existing import idempotency key must point at a real
    # row holding this row's payload. An orphan key (seq deleted or
    # never landed) or a payload mismatch used to surface only
    # mid-replay, after earlier rows had already imported.
    for row in rows:
        if row.get("status") != "COMMITTED":
            continue
        landed = already_imported.get(import_key(row))
        if landed is None:
            continue
        if type(landed) is not int or landed not in existing_states:
            raise ValueError(
                f"import idempotency key for export seq {row['seq']} "
                f"points at missing seq {landed!r} in this world; "
                "refusing to import"
            )
        if existing_states[landed] != _canonical(row["state"]):
            raise ValueError(
                f"import idempotency key for export seq {row['seq']} "
                f"points at seq {landed} holding a different payload; "
                "refusing to import"
            )
    predicted: dict[str, int] = {}
    seq_map: dict[int, int] = {}
    for row in rows:
        if row.get("status") != "COMMITTED":
            continue
        landed = already_imported.get(import_key(row))
        if landed is not None:
            seq_map[row["seq"]] = landed
        else:
            seq_map[row["seq"]] = next_seq
            next_seq += 1
        for _path, key_id in _envelope_key_ids(row["state"]):
            predicted.setdefault(key_id, seq_map[row["seq"]])
    # A checkpoint name already taken in the target by a different
    # row is refused now, not after the versions land.
    existing_checkpoints = {c["name"]: c["seq"] for c in w.checkpoints()}
    for record in checkpoint_records:
        existing_seq = existing_checkpoints.get(record["name"])
        if existing_seq is not None and existing_seq != seq_map[record["seq"]]:
            raise ValueError(
                f"checkpoint {record['name']!r} already exists in this"
                " world pinning a different row; refusing to import"
            )
    for record in key_records:
        existing = existing_keys.get(record["key_id"])
        if existing is None:
            continue
        remapped_seq = predicted.get(record["key_id"], record.get("seq"))
        if (
            any(
                existing[name] != record[name]
                for name in ("field", "wrapped_key", "key_fp", "created_at")
            )
            or existing["seq"] != remapped_seq
        ):
            raise ValueError(
                f"field key {record['key_id']!r} already exists in this "
                "world with different content; refusing to import"
            )
    # Field-key linkage against the predicted landing seqs, before
    # replay: a tampered field name, or a record seq naming an
    # existing row with no such envelope, used to fail in
    # store_field_keys only after every version had imported (and
    # checkpoints were never restored). A record seq that will not
    # exist here after replay stays a foreign provenance tag, as
    # store_field_keys treats it.
    first_envelope_state: dict[str, dict[str, Any]] = {}
    imported_state_by_seq: dict[int, dict[str, Any]] = {}
    for row in rows:
        if row.get("status") != "COMMITTED":
            continue
        imported_state_by_seq[seq_map[row["seq"]]] = row["state"]
        for _path, key_id in _envelope_key_ids(row["state"]):
            first_envelope_state.setdefault(key_id, row["state"])
    for record in key_records:
        remapped_seq = predicted.get(record["key_id"], record.get("seq"))
        if remapped_seq is None:
            continue
        if record["key_id"] in first_envelope_state:
            state: dict[str, Any] | None = first_envelope_state[record["key_id"]]
        elif remapped_seq in imported_state_by_seq:
            state = imported_state_by_seq[remapped_seq]
        elif remapped_seq in existing_states:
            try:
                state = _loads_state(existing_states[remapped_seq])
            except ValueError:
                raise ValueError(
                    f"field key {record['key_id']!r}: cannot verify "
                    f"escrow linkage, state at seq {remapped_seq} is "
                    "corrupt; refusing to import"
                ) from None
        else:
            continue
        linked = _envelopes_at_field(state, record["field"])
        if not any(str(env.get("key_id")) == record["key_id"] for env in linked):
            raise ValueError(
                f"field key {record['key_id']!r}: no envelope for this "
                f"key at field {record['field']!r} in seq "
                f"{remapped_seq}; refusing to import"
            )
    if source_world_id is not None and source_world_id != w.world_id:
        if w.version == 0 and not history:
            # Restoring into a fresh world adopts the source
            # identity, so bound signed events stay appendable.
            w._adopt_world_id(source_world_id)
        else:
            print(
                "warning: this export is bound to a different world_id;"
                " its signed events will verify as foreign here and"
                " append_event will refuse to extend that log.",
                file=sys.stderr,
            )
    imported = skipped = already_present = 0
    envelopes: list[tuple[str, str]] = []
    key_id_to_new_seq: dict[str, int] = {}
    for row in rows:
        if row.get("status") != "COMMITTED":
            skipped += 1
            continue
        note = f"imported seq {row.get('seq')}"
        if row.get("note"):
            prefixed = f"{note}: {row['note']}"
            # The prefix must not push a legal note over the
            # 10000-char cap mid-replay (partial import, stuck
            # forever): keep the full original note instead.
            note = prefixed if len(prefixed) <= 10_000 else row["note"]
        try:
            # Operator import replays an exported ledger verbatim,
            # reserved trust-root sections included; this is the
            # documented migration path, not a plain update.
            new_seq = w.update(
                row["state"],
                actor=row.get("actor"),
                note=note,
                idempotency_key=import_key(row),
                _allow_reserved={"actors", "signed_events", "transactions", "sagas"},
            )
        except InvariantViolation as e:
            print(
                f"error: import aborted: row seq {row.get('seq')} was rejected"
                f" (seq {e.seq}): {e.reason}; {imported} versions were"
                " already imported and remain in this world",
                file=sys.stderr,
            )
            return 1
        except ConflictError as e:
            print(
                f"error: import aborted: conflict on row seq {row.get('seq')}:"
                f" {e}; {imported} versions were already imported and"
                " remain in this world",
                file=sys.stderr,
            )
            return 1
        seq_map[row["seq"]] = new_seq
        for path, key_id in _envelope_key_ids(row["state"]):
            envelopes.append((path, key_id))
            key_id_to_new_seq.setdefault(key_id, new_seq)
        if import_key(row) in already_imported:
            already_present += 1
        else:
            imported += 1
    stored = 0
    if key_records:
        remapped = [
            {
                **record,
                "seq": key_id_to_new_seq.get(record["key_id"], record.get("seq")),
            }
            for record in key_records
        ]
        w.store_field_keys(remapped)
        stored = len(remapped)
    restored_checkpoints = 0
    for record in checkpoint_records:
        # Re-pin to the remapped row: _restore_checkpoint computes
        # the pin from the imported row's hash and refuses a name
        # pinning a different row, so a restored checkpoint always
        # verifies against this chain.
        if w._restore_checkpoint(record["name"], seq_map[record["seq"]]):
            restored_checkpoints += 1
    escrowed = {record["key_id"] for record in w.field_keys()}
    for path, key_id in sorted({(p, k) for p, k in envelopes if k not in escrowed}):
        print(
            f"warning: field {path!r} (key {key_id}) has no escrowed key in"
            " this world, so it cannot be decrypted here (the export"
            " predates key export, or the field was redacted in the source)",
            file=sys.stderr,
        )
    identity_restored = source_world_id is not None and source_world_id == w.world_id
    if (
        envelopes
        and not identity_restored
        and (
            source_world_id is not None
            or (source_name is not None and source_name != w.name)
        )
    ):
        # New envelopes bind the source world_id and legacy ones
        # the source name; with neither restored here they will
        # not decrypt. A fresh target adopts the world_id, so a
        # differently named restore still decrypts and stays quiet.
        print(
            f"warning: this export is from world {source_name!r} but this"
            f" world is {w.name!r} with a different identity; encrypted"
            " fields are bound to the source world and will not"
            " decrypt here. Import into a fresh world to restore them.",
            file=sys.stderr,
        )
    summary = f"imported {imported} versions, skipped {skipped} rejected"
    if already_present:
        summary += f", {already_present} already present"
    if stored:
        summary += f", {stored} field keys"
    if restored_checkpoints:
        summary += f", {restored_checkpoints} checkpoints"
    print(summary)
    return 0


def cmd_import_transcript(args: argparse.Namespace) -> int:
    from .producers import import_transcript

    # Read input first: a missing/malformed file must not create
    # the (possibly typo'd) world, matching cmd_update.
    text = _read_input(args.file, max_bytes=args.max_input_bytes)
    w = _world(args)
    try:
        seq = import_transcript(w, text, actor=args.actor)
    except ImportError:
        print(
            "error: `world import-transcript` needs the world_engine package"
            " (the transcript parser ships with this repo): install it with"
            " `pip install -e .` from the repo root",
            file=sys.stderr,
        )
        return 2
    print(seq)
    return 0


def _load_invariants(spec: str) -> list[Invariant]:
    mod_name, _, attr = spec.partition(":")
    if not attr:
        raise ValueError("use --invariants module:attribute")
    try:
        mod = importlib.import_module(mod_name)
    except Exception as e:
        # Prompt 7: an unimportable module is a config error naming
        # the module, not a traceback. That includes a module that
        # raises at import time or does not parse, not only a
        # missing one.
        raise ValueError(f"cannot import invariants module {mod_name!r}: {e}") from e
    try:
        invs = getattr(mod, attr)
    except AttributeError:
        raise ValueError(
            f"invariants module {mod_name!r} has no attribute {attr!r}"
        ) from None
    if not isinstance(invs, (list, tuple)):
        # list("abc") is characters and list({...}) is keys: both
        # used to fail later as a confusing per-item callable
        # error instead of naming the spec.
        raise ValueError(  # noqa: TRY004 - config error, like the rest here
            f"invariants {spec!r} must be a list or tuple of callables, "
            f"got {type(invs).__name__}"
        )
    return list(invs)


def _serve_allowed_hosts(args: argparse.Namespace) -> list[str] | None:
    """Host allowlist for `world serve` (DNS-rebinding guard).

    Explicit --allowed-host wins. A loopback bind allows only
    loopback names. A wildcard bind (0.0.0.0/::) is the operator
    choosing exposure, so no allowlist is imposed; any other
    bind host allows itself plus loopback names.
    """
    explicit = getattr(args, "allowed_host", None)
    if explicit:
        return list(explicit)
    host = args.host.strip().lower()
    if host in ("0.0.0.0", "::", "[::]"):
        return None
    if host in ("127.0.0.1", "localhost", "::1", "[::1]"):
        return ["127.0.0.1", "localhost", "::1"]
    return [host, "127.0.0.1", "localhost", "::1"]


def cmd_serve(args: argparse.Namespace) -> int:
    # Validate flags before the server-extra import, so a bad
    # flag fails the same way with or without uvicorn installed.
    # Empty strings are the dangerous case: --host "" binds all
    # interfaces in uvicorn, --api-key "" (an unset shell
    # variable) silently fell back to the environment or to no
    # key at all, and --invariants "" silently dropped them.
    if not args.host or not args.host.strip():
        raise ValueError("--host must not be empty (empty binds all interfaces)")
    if args.api_key is not None and args.api_key == "":
        raise ValueError("--api-key must not be empty; omit it for no key")
    if args.invariants is not None and args.invariants == "":
        raise ValueError("--invariants must not be empty; omit it for none")
    for host in getattr(args, "allowed_host", None) or []:
        if not host.strip():
            raise ValueError("--allowed-host must not be empty")
    invariants = _load_invariants(args.invariants) if args.invariants else []
    try:
        import uvicorn  # lazy: `world` works without server deps installed

        from .server import create_app
    except ImportError:
        print(
            'error: `world serve` needs the server extra: pip install -e ".[server]"',
            file=sys.stderr,
        )
        return 2

    api_key = args.api_key or os.environ.get("WORLD_API_KEY")
    app = create_app(
        args.name,
        dir=args.dir,
        invariants=invariants,
        api_key=api_key,
        write_limit_per_min=args.rate_limit,
        read_limit_per_min=args.read_rate_limit,
        max_body_bytes=args.max_body_bytes,
        allow_unauthenticated_writes=args.allow_unauthenticated,
        allowed_hosts=_serve_allowed_hosts(args),
    )
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


_STRICT_INT_RE = re.compile(r"[+-]?[0-9]+")


def _strict_int(text: str) -> int:
    """Parse an integer strictly: no underscores, whitespace, or Unicode digits.

    ``int()`` accepts "8_0", " 80 ", and non-ASCII digits, so a
    mistyped flag silently became a different number.
    """
    if _STRICT_INT_RE.fullmatch(text) is None:
        # Truncate the echo: a mistyped flag value can be
        # thousands of characters and argparse prints it whole.
        raise argparse.ArgumentTypeError(f"invalid integer: {text[:40]!r}")
    digits = text.lstrip("+-").lstrip("0") or "0"
    if len(digits) > 19:
        # Past SQLite range either way; int() itself refuses
        # past 4300 digits, which turned a huge --limit into an
        # argparse error echoing the whole value. A sentinel
        # keeps the semantics: huge limit reads all, huge
        # version is unknown, huge port is out of range.
        return -(10**19) if text.startswith("-") else 10**19
    return int(text)


def _port_number(text: str) -> int:
    try:
        value = _strict_int(text)
    except argparse.ArgumentTypeError:
        raise argparse.ArgumentTypeError(
            f"invalid port number: {text[:40]!r}"
        ) from None
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError(
            f"port must be between 1 and 65535, got {value}"
        )
    return value


def _non_negative_int(text: str) -> int:
    value = _strict_int(text)
    if value < 0:
        raise argparse.ArgumentTypeError(f"value must be >= 0, got {value}")
    return value


def _positive_int(text: str) -> int:
    value = _strict_int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"value must be >= 1, got {value}")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="world", description="WORLD work-state primitive")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument(
        "--dir", default=None, help="storage dir (default $WORLD_DIR or ~/.world)"
    )
    p.add_argument(
        "--max-input-bytes",
        type=_positive_int,
        default=_DEFAULT_MAX_INPUT_BYTES,
        help="largest CLI input file accepted in bytes (error over it; "
        "same default as the server's --max-body-bytes)",
    )

    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("list", help="list worlds in the storage dir as JSON")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("init", help="create (or open) a world")
    s.add_argument("name")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser(
        "update", help="replace the document (reads JSON file, '-' for stdin)"
    )
    s.add_argument("name")
    s.add_argument("--file", required=True)
    s.add_argument("--actor", default=None)
    s.add_argument("--note", default="")
    s.add_argument("--expected-version", type=_strict_int, default=None)
    s.add_argument("--idempotency-key", default=None)
    s.set_defaults(func=cmd_update)

    s = sub.add_parser(
        "update-many", help="apply many updates, one JSONL state per line"
    )
    s.add_argument("name")
    s.add_argument("--file", required=True, help="JSONL file, '-' for stdin")
    s.add_argument("--actor", default=None)
    s.add_argument("--note", default="")
    s.add_argument("--expected-version", type=_strict_int, default=None)
    s.add_argument(
        "--idempotency-key",
        action="append",
        default=None,
        help="idempotency key for one state, in file order; repeat per state",
    )
    s.set_defaults(func=cmd_update_many)

    s = sub.add_parser("state", help="print the document as JSON")
    s.add_argument("name")
    s.add_argument("--version", type=_strict_int, default=None)
    s.add_argument("--checkpoint", default=None)
    s.set_defaults(func=cmd_state)

    s = sub.add_parser("read", help="print {version, state} atomically (OCC read half)")
    s.add_argument("name")
    s.set_defaults(func=cmd_read)

    s = sub.add_parser("checkpoint", help="pin the current version under a name")
    s.add_argument("name")
    s.add_argument("cp_name")
    s.set_defaults(func=cmd_checkpoint)

    s = sub.add_parser("resume", help="restore a checkpoint as a new version")
    s.add_argument("name")
    s.add_argument("cp_name")
    s.add_argument("--actor", default=None)
    s.add_argument("--note", default=None)
    s.add_argument("--expected-version", type=_strict_int, default=None)
    s.add_argument("--idempotency-key", default=None)
    s.set_defaults(func=cmd_resume)

    s = sub.add_parser("history", help="print the verdict log as JSON")
    s.add_argument("name")
    s.add_argument("--limit", type=_strict_int, default=None)
    s.add_argument("--since-seq", type=_strict_int, default=None,
                   help="only rows with seq greater than this")
    s.add_argument("--tail", action="store_true",
                   help="with --limit, the most recent rows")
    s.set_defaults(func=cmd_history)

    s = sub.add_parser("proposal", help="print one proposal row as JSON (any status)")
    s.add_argument("name")
    s.add_argument("seq", type=_strict_int)
    s.set_defaults(func=cmd_proposal)

    s = sub.add_parser("checkpoints", help="list checkpoints as JSON")
    s.add_argument("name")
    s.set_defaults(func=cmd_checkpoints)

    s = sub.add_parser("verify", help="check the hash chain")
    s.add_argument("name")
    s.set_defaults(func=cmd_verify)

    s = sub.add_parser("diff", help="diff two versions as JSON")
    s.add_argument("name")
    s.add_argument("--from", dest="from_version", type=_strict_int, required=True)
    s.add_argument("--to", dest="to_version", type=_strict_int, default=None)
    s.set_defaults(func=cmd_diff)

    s = sub.add_parser("blame", help="show who last changed a field as JSON")
    s.add_argument("name")
    s.add_argument("path", help="dot-separated field path, e.g. budget.total")
    s.add_argument(
        "--version",
        dest="version",
        type=_strict_int,
        default=None,
        help="blame as of this committed version (default: latest)",
    )
    s.set_defaults(func=cmd_blame)

    s = sub.add_parser("export", help="dump every proposal row as JSONL")
    s.add_argument("name")
    s.add_argument("--file", default="-", help="output file ('-' for stdout)")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser(
        "import",
        help="replay an export JSONL into a world (fresh hash chain; "
        "rejected rows are skipped)",
    )
    s.add_argument("name")
    s.add_argument("--file", required=True, help="export file ('-' for stdin)")
    s.set_defaults(func=cmd_import)

    s = sub.add_parser(
        "import-transcript", help="fold a chat transcript into the document"
    )
    s.add_argument("name")
    s.add_argument("--file", required=True, help="transcript file ('-' for stdin)")
    s.add_argument("--actor", default=None)
    s.set_defaults(func=cmd_import_transcript)

    s = sub.add_parser(
        "memory", help="inspect a bitemporal memory store (kernel layer)"
    )
    mem = s.add_subparsers(dest="memory_cmd", required=True)
    m = mem.add_parser("stats", help="fact/belief/ledger counts as JSON")
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.set_defaults(func=cmd_memory_stats)
    m = mem.add_parser("verify", help="check the memory ledger hash chain")
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.set_defaults(func=cmd_memory_verify)
    m = mem.add_parser("recall", help="hybrid recall over stored facts")
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.add_argument("query")
    m.add_argument("--limit", type=_positive_int, default=5)
    m.add_argument("--subject", default=None,
                   help="only recall this subject's facts")
    m.add_argument("--predicate", default=None,
                   help="only recall this predicate's facts")
    m.set_defaults(func=cmd_memory_recall)
    m = mem.add_parser("export", help="dump every fact as JSON")
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.add_argument("--subject", default=None)
    m.set_defaults(func=cmd_memory_export)
    m = mem.add_parser(
        "history", help="every version of one belief as JSON"
    )
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.add_argument("subject")
    m.add_argument("predicate")
    m.set_defaults(func=cmd_memory_history)
    m = mem.add_parser(
        "current", help="the current belief for subject+predicate"
    )
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.add_argument("subject")
    m.add_argument("predicate")
    m.set_defaults(func=cmd_memory_current)
    m = mem.add_parser(
        "subjects", help="subjects with fact/current counts as JSON"
    )
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.set_defaults(func=cmd_memory_subjects)
    m = mem.add_parser(
        "remember", help="write one fact (creates the store if needed)"
    )
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.add_argument("subject")
    m.add_argument("predicate")
    m.add_argument("object")
    m.add_argument("text")
    m.add_argument("--valid-from", type=float, default=None,
                   help="valid-time start (epoch seconds)")
    m.add_argument("--valid-to", type=float, default=None,
                   help="valid-time end (epoch seconds)")
    m.set_defaults(func=cmd_memory_remember)
    m = mem.add_parser(
        "retract", help="withdraw the current belief for subject+predicate"
    )
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.add_argument("subject")
    m.add_argument("predicate")
    m.set_defaults(func=cmd_memory_retract)
    m = mem.add_parser(
        "belief-at",
        help="belief at a point on both time axes as JSON",
    )
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.add_argument("subject")
    m.add_argument("predicate")
    m.add_argument("--as-of-valid", type=float, default=None,
                   help="valid-time point (epoch seconds, default now)")
    m.add_argument("--as-of-recorded", type=float, default=None,
                   help="recorded-time point (epoch seconds, default now)")
    m.set_defaults(func=cmd_memory_belief_at)
    m = mem.add_parser(
        "beliefs", help="every current belief as JSON"
    )
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.add_argument("--subject", default=None,
                   help="only this subject's beliefs")
    m.set_defaults(func=cmd_memory_beliefs)
    m = mem.add_parser(
        "import", help="restore an export dump into a new/empty store"
    )
    m.add_argument("--db", required=True, help="memory store SQLite file")
    m.add_argument("--file", required=True,
                   help="export JSON file ('-' for stdin)")
    m.set_defaults(func=cmd_memory_import)

    s = sub.add_parser("serve", help="serve the world over HTTP")
    s.add_argument("name")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=_port_number, default=8000)
    s.add_argument("--api-key", default=None)
    s.add_argument(
        "--invariants", default=None, help="module:attribute with invariant list"
    )
    s.add_argument(
        "--rate-limit",
        type=_non_negative_int,
        default=60,
        help="writes/min/IP, 0 to disable",
    )
    s.add_argument(
        "--read-rate-limit",
        type=_non_negative_int,
        default=300,
        help="reads/min/IP, 0 to disable (Prompt 8; /health is exempt)",
    )
    s.add_argument(
        "--max-body-bytes",
        type=_positive_int,
        default=1048576,
        help="largest write body accepted in bytes (413 over it)",
    )
    s.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        help="Host header value to allow (repeatable); default: "
        "loopback names for a loopback bind, none for 0.0.0.0",
    )
    s.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="when no API key is set, allow unauthenticated writes "
        "(local development only; writes fail closed without it)",
    )
    s.set_defaults(func=cmd_serve)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rc = args.func(args)
        # Flush inside the try: buffered output otherwise breaks
        # at interpreter shutdown as rc 120 "Exception ignored".
        sys.stdout.flush()
        return rc
    except BrokenPipeError:
        # `world history | head -1`: downstream closed the pipe.
        # Normal Unix exit, not an error line. Point stdout at
        # devnull so shutdown flush cannot re-raise.
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        return 0
    except (ValueError, TypeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except RecursionError:
        # Prompt 8: a deeply nested committed state recurses past
        # the interpreter limit in a path that runs after parsing
        # (for example `world diff` walking the document); report
        # it as a clean error, not a traceback.
        print("error: input nested too deeply", file=sys.stderr)
        return 1
    except OSError as e:
        # Prompt 7: input/output failures (missing --file, unwritable
        # export path, unopenable storage) are recoverable user
        # errors: one line naming the file, not a traceback.
        print(f"error: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        # Prompt 7: a storage file that cannot be opened as a
        # database (for example a directory named <world>.db) is
        # reported the same way.
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
