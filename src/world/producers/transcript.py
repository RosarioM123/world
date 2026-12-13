"""Producer: fold a chat transcript into a World's document.

Parses the transcript with the deterministic ``world_engine`` parser and
merges the extracted items (decisions, assumptions, questions, constraints,
notes) into ``state["transcript"]``. The import is idempotent on the
transcript text while its items are present: re-importing the same text
is a no-op. If the imported items were later deleted, re-importing
restores the missing ones instead of reading the old idempotency record
as proof they are still there.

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


def _merge_items(state: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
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
    for item in items:
        kind_key = _KIND_KEYS.get(item.get("kind", ""), "notes")
        bucket.setdefault(kind_key, []).append(
            {"speaker": item.get("speaker", ""), "text": item.get("text", "")}
        )
    return merged


def _missing_items(
    state: dict[str, Any], items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Parsed items not already present in the transcript bucket.

    Presence is counted with multiplicity, so a transcript that
    legitimately repeats a line needs that many copies present.
    The caller validates the bucket shape first via
    :func:`_merge_items`.
    """
    bucket = state.get("transcript") or {}
    present: dict[tuple[str, Any, Any], int] = {}
    for kind_key, entries in bucket.items():
        for entry in entries:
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


def _merge_restoring_order(
    state: dict[str, Any], items: list[dict[str, Any]]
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
            marker = (entry.get("speaker", ""), entry.get("text", ""))
            present_counts[marker] = present_counts.get(marker, 0) + 1
            existing_positions.setdefault(marker, []).append(position)
        missing = []
        present_at: dict[int, int] = {}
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
        return work.version
    key = "transcript:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    note = f"transcript import: {len(items)} items"
    key_suffix = ""
    for _attempt in range(_MAX_ATTEMPTS):
        state, version = work.read()
        # Validates the existing bucket shape before anything else.
        _merge_items(state, [])
        missing = _missing_items(state, items)
        if not missing:
            return version
        try:
            return work.update(
                _merge_restoring_order(state, items),
                actor=actor,
                note=note,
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
