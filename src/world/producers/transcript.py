"""Producer: fold a chat transcript into a World's document.

Parses the transcript with the deterministic ``world_engine`` parser and
merges the extracted items (decisions, assumptions, questions, constraints,
notes) into ``state["transcript"]``. Each imported entry records the
SHA-256 of its transcript text under ``transcript``, and presence is
scoped to that source: the same line in a different transcript is a
distinct recorded occurrence, not already present. (Legacy entries
without the field count as present for any transcript; their source
is unknowable, and counting them avoids duplicating a legacy import
on re-import.) The import is idempotent on the transcript text while
its items are present: re-importing the same text is a no-op. If the
imported items were later deleted, re-importing restores the missing
ones instead of reading the old idempotency record as proof they are
still there. The ledger note counts items actually added, not items
parsed.

Concurrency: the import is a read-modify-write, so it runs the optimistic
concurrency loop: ``read()`` for ``(state, version)``, then ``update()``
with ``expected_version=version``. A concurrent writer makes the update
raise :class:`ConflictError` before anything is appended; the import
re-reads and retries instead of silently overwriting the other writer's
merged items. Retries are bounded; exhaustion raises ``ConflictError``.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from ..core import ConflictError, IdempotencyConflictError, World, _deepcopy_state

__all__ = ["import_transcript"]

_KIND_KEYS = {
    "DECISION": "decisions",
    "ASSUMPTION": "assumptions",
    "QUESTION": "questions",
    "CONSTRAINT": "constraints",
    "NOTE": "notes",
}

# Upper bound on optimistic-concurrency retries. Each attempt re-reads the
# current document, so a retry under sustained contention converges as
# soon as one attempt lands between other writers' commits.
_MAX_ATTEMPTS = 10


def _merge_items(
    state: dict[str, Any],
    items: list[dict[str, Any]],
    source: str | None = None,
) -> dict[str, Any]:
    """Return a copy of *state* with the parsed *items* appended.

    An existing ``transcript`` bucket must already have the shape
    this producer writes (a dict of lists of item dicts). Anything
    else is rejected instead of being silently
    replaced (losing whatever was recorded there) or crashing on
    append: strict validation over silent data loss.
    """
    merged = _deepcopy_state(state)
    bucket = merged.get("transcript")
    if bucket is None:
        bucket = {}
        merged["transcript"] = bucket
    if not isinstance(bucket, dict):
        raise TypeError(
            f"existing transcript bucket must be a dict, "
            f"got {type(bucket).__name__}: refusing to discard it"
        )
    for kind_key, entries in bucket.items():
        if not isinstance(entries, list) or not all(
            isinstance(entry, dict) for entry in entries
        ):
            raise ValueError(
                f"existing transcript bucket entry {kind_key!r} must "
                "be a list of item dicts: refusing to discard it"
            )
        for entry in entries:
            # An entry whose speaker or text is not a string never
            # matches a parsed item, so every re-import appended
            # another copy instead of reading as already present;
            # a missing field counted as an empty item and could
            # suppress a real one.
            if not isinstance(entry.get("speaker"), str) or not isinstance(
                entry.get("text"), str
            ):
                raise TypeError(
                    f"existing transcript bucket entry {kind_key!r} items "
                    "must carry string speaker and text: refusing to "
                    "discard or duplicate them"
                )
            if "transcript" in entry and not isinstance(entry["transcript"], str):
                raise TypeError(
                    f"existing transcript bucket entry {kind_key!r} items "
                    "must carry a string transcript source: refusing to "
                    "discard or duplicate them"
                )
    for item in items:
        kind_key = _KIND_KEYS.get(item.get("kind", ""), "notes")
        entry = {"speaker": item.get("speaker", ""), "text": item.get("text", "")}
        if source is not None:
            entry["transcript"] = source
        bucket.setdefault(kind_key, []).append(entry)
    return merged


def _counts_as_present(entry: dict[str, Any], source: str | None) -> bool:
    """Whether an existing entry can satisfy this transcript's item.

    Entries recorded from a different transcript never count;
    legacy entries without a source count for any transcript.
    """
    recorded = entry.get("transcript")
    return recorded is None or source is None or recorded == source


def _missing_items(
    state: dict[str, Any],
    items: list[dict[str, Any]],
    source: str | None = None,
) -> list[dict[str, Any]]:
    """Parsed items not already present in the transcript bucket.

    Presence is counted with multiplicity, so a transcript that
    legitimately repeats a line needs that many copies present,
    and scoped to *source*: an identical line recorded from a
    different transcript does not satisfy this one. The caller
    validates the bucket shape first via :func:`_merge_items`.
    """
    bucket = state.get("transcript") or {}
    present: dict[tuple[str, Any, Any], int] = {}
    for kind_key, entries in bucket.items():
        for entry in entries:
            if not _counts_as_present(entry, source):
                continue
            marker = (kind_key, entry.get("speaker", ""), entry.get("text", ""))
            present[marker] = present.get(marker, 0) + 1
    missing: list[dict[str, Any]] = []
    for item in items:
        kind_key = _KIND_KEYS.get(item.get("kind", ""), "notes")
        marker = (kind_key, item.get("speaker", ""), item.get("text", ""))
        if present.get(marker, 0) > 0:
            present[marker] -= 1
        else:
            missing.append(item)
    return missing


def _order_preserving_match(
    desired: list[tuple[Any, Any]],
    existing_markers: list[tuple[Any, Any] | None],
) -> tuple[dict[int, int], list[int]] | None:
    """Match desired occurrences to existing positions in order.

    Greedy first-occurrence matching misassigns duplicated lines:
    desired [ship, hire, ship] against surviving [hire, ship]
    matched the first ship to the surviving copy and restored
    the second ship at the tail, yielding [hire, ship, ship]
    instead of the original order. A longest-common-subsequence
    match assigns hire and the second ship, so the first ship is
    the missing one and is restored before hire.

    Returns None when no order-preserving match covers every
    present copy (the surviving entries were reordered by hand)
    or the table would be unreasonably large; the caller then
    falls back to greedy count matching, which still inserts
    exactly the missing copies.
    """
    from collections import Counter

    desired_counts = Counter(desired)
    existing_counts = Counter(m for m in existing_markers if m is not None)
    present_total = sum(
        min(count, existing_counts.get(marker, 0))
        for marker, count in desired_counts.items()
    )
    if len(desired) * max(len(existing_markers), 1) > 2_000_000:
        return None
    # dp[i][j]: LCS length of desired[:i] and existing[:j].
    dp = [[0] * (len(existing_markers) + 1) for _ in range(len(desired) + 1)]
    for i, marker in enumerate(desired, start=1):
        row, previous = dp[i], dp[i - 1]
        for j, existing_marker in enumerate(existing_markers, start=1):
            if existing_marker is not None and marker == existing_marker:
                row[j] = previous[j - 1] + 1
            else:
                row[j] = max(previous[j], row[j - 1])
    if dp[-1][-1] < present_total:
        return None
    present_at: dict[int, int] = {}
    i, j = len(desired), len(existing_markers)
    while i > 0 and j > 0:
        if (
            existing_markers[j - 1] is not None
            and desired[i - 1] == existing_markers[j - 1]
            and dp[i][j] == dp[i - 1][j - 1] + 1
        ):
            present_at[i - 1] = j - 1
            i -= 1
            j -= 1
        elif dp[i - 1][j] >= dp[i][j - 1]:
            i -= 1
        else:
            j -= 1
    missing = [index for index in range(len(desired)) if index not in present_at]
    return present_at, missing


def _merge_restoring_order(
    state: dict[str, Any],
    items: list[dict[str, Any]],
    source: str | None = None,
) -> dict[str, Any]:
    """Merge *items*, restoring deleted ones at their original place.

    Appending missing items at the end reversed the transcript
    order after a partial deletion (delete the first decision,
    re-import, and it landed after the second). A restored item is
    inserted before the next surviving item from the same
    transcript; entries that did not come from this transcript
    keep their relative order. Presence is counted with
    multiplicity, matching :func:`_missing_items`, so exactly the
    missing copies are inserted, never duplicates.
    """
    merged = _merge_items(state, [])
    bucket = merged["transcript"]
    by_kind: dict[str, list[tuple[Any, Any]]] = {}
    for item in items:
        kind_key = _KIND_KEYS.get(item.get("kind", ""), "notes")
        by_kind.setdefault(kind_key, []).append(
            (item.get("speaker", ""), item.get("text", ""))
        )
    for kind_key, desired in by_kind.items():
        existing = bucket.get(kind_key, [])
        present_counts: dict[tuple[Any, Any], int] = {}
        existing_positions: dict[tuple[Any, Any], list[int]] = {}
        for position, entry in enumerate(existing):
            if not _counts_as_present(entry, source):
                continue
            marker = (entry.get("speaker", ""), entry.get("text", ""))
            present_counts[marker] = present_counts.get(marker, 0) + 1
            existing_positions.setdefault(marker, []).append(position)
        existing_markers: list[tuple[Any, Any] | None] = [
            (entry.get("speaker", ""), entry.get("text", ""))
            if _counts_as_present(entry, source)
            else None
            for entry in existing
        ]
        matched = _order_preserving_match(desired, existing_markers)
        if matched is not None:
            present_at, missing = matched
        else:
            missing = []
            present_at = {}
            for index, marker in enumerate(desired):
                if present_counts.get(marker, 0) > 0:
                    present_counts[marker] -= 1
                    present_at[index] = existing_positions[marker].pop(0)
                else:
                    missing.append(index)
        if not missing:
            continue
        before: dict[int, list[dict[str, Any]]] = {}
        tail: list[dict[str, Any]] = []
        for index in missing:
            speaker, text = desired[index]
            entry = {"speaker": speaker, "text": text}
            if source is not None:
                entry["transcript"] = source
            anchor = next(
                (
                    present_at[j]
                    for j in range(index + 1, len(desired))
                    if j in present_at
                ),
                None,
            )
            if anchor is None:
                tail.append(entry)
            else:
                before.setdefault(anchor, []).append(entry)
        restored: list[dict[str, Any]] = []
        for position, entry in enumerate(existing):
            restored.extend(before.get(position, []))
            restored.append(entry)
        restored.extend(tail)
        bucket[kind_key] = restored
    return merged


def import_transcript(work: World, text: str, *, actor: str | None = None) -> int:
    """Parse *text* and merge its items into the world's document."""
    if not isinstance(work, World):
        raise TypeError(f"work must be a World, got {type(work).__name__}")
    if not isinstance(text, str):
        raise TypeError(f"text must be a string, got {type(text).__name__}")
    if actor is not None and not isinstance(actor, str):
        # Validated here, not only inside update(): an empty
        # transcript returns early and used to accept any actor.
        raise TypeError(f"actor must be a string or None, got {type(actor).__name__}")
    if actor is not None:
        # An empty, blank, or NUL actor committed as-is (or, on an
        # empty transcript, was accepted without any write), so
        # history attributed the import to nobody.
        if not actor.strip():
            raise ValueError("actor must be nonempty and non-blank")
        if "\x00" in actor:
            raise ValueError("actor must not contain NUL")
        # " alice " committed as a distinct identity from "alice"
        # in blame/history; canonicalize like other identity fields.
        actor = actor.strip()
    if "\x00" in text:
        # NUL in text parsed to a silent no-op or was stored in
        # item text; reject up front, as actor already is.
        raise ValueError("text must not contain NUL")
    # Lone surrogates cannot be encoded as UTF-8: in the text they
    # crashed the idempotency-key hash with a raw
    # UnicodeEncodeError, and a surrogate actor was accepted
    # whenever the transcript parsed to zero items and returned
    # before update() could reject it.
    for label, value in (("text", text), ("actor", actor)):
        if value is None:
            continue
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(f"{label} must not contain lone surrogates") from None
    from world_engine.ingestion.transcript import parse_transcript

    items = parse_transcript(text)
    if not items:
        # Still validate the existing bucket: returning success
        # over a corrupt planted bucket read as a clean no-op.
        state, version = work.read()
        _merge_items(state, [])
        return version
    source = hashlib.sha256(text.encode("utf-8")).hexdigest()
    key = "transcript:" + source
    key_suffix = ""
    for _attempt in range(_MAX_ATTEMPTS):
        state, version = work.read()
        # Validates the existing bucket shape before anything else.
        _merge_items(state, [])
        missing = _missing_items(state, items, source)
        if not missing:
            return version
        try:
            return work.update(
                _merge_restoring_order(state, items, source),
                actor=actor,
                # Items actually added, not items parsed: a
                # partial restore or an overlapping transcript
                # used to overcount in the ledger note.
                note=f"transcript import: {len(missing)} items",
                # Scope the key to the version the missing items were
                # observed at: a plain text key made reimport after
                # deletion replay the original commit and restore
                # nothing, while concurrent imports at one version
                # still share a key and converge on one commit.
                idempotency_key=f"{key}:{version}{key_suffix}",
                expected_version=version,
            )
        except IdempotencyConflictError:
            key_suffix = f":retry:{uuid.uuid4().hex}"
            continue
        except ConflictError:
            continue
    raise ConflictError(
        f"transcript import aborted after {_MAX_ATTEMPTS} conflicting attempts"
    )
