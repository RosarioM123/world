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
                raise ValueError(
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
                _merge_items(state, missing),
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
