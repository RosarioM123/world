"""Shipped invariant helpers for the WORLD primitive.

An invariant is a callable ``(old_state, new_state) -> None`` that raises
:class:`~world.core.InvariantViolation` to reject a proposed transition.
These helpers build the common ones; anything else is a plain function.

Path patterns are dot-separated, with ``*`` matching every key (or list
item) at one level: ``"totals.*"``, ``"tasks.0.status"``. With no patterns,
helpers apply to every matching leaf in the document.
"""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Iterator
from typing import Any

from .core import Invariant, InvariantViolation, _deepcopy_state

__all__ = [
    "all_of",
    "finite_numbers",
    "immutable_fields",
    "monotonic",
    "no_negative",
    "require_keys",
    "respect_locks",
    "type_stable",
]


# Paths are carried internally as tuples of actual keys/indices, never
# as dotted strings: a literal key "a.b" and the nested path a -> b
# produce the same dotted string, so re-resolving a dotted string
# against the old state (or keying a dict by it) let a literal dotted
# key bypass monotonic/type_stable and hid changes from
# immutable_fields/respect_locks. Dotted strings are display only.
_Path = tuple[Any, ...]
_MISSING: Any = object()


def _display(path: _Path) -> str:
    # A planted surrogate key must not make the violation reason
    # itself unencodable evidence.
    text = ".".join(
        str.__str__(part) if isinstance(part, str) else str(part) for part in path
    )
    return "".join("\ufffd" if 0xD800 <= ord(char) <= 0xDFFF else char for char in text)


def _is_index_part(part: str) -> bool:
    # Only ASCII digits are list indices. Unicode digits (superscript
    # two, Arabic-Indic digits) are dict keys; str.isdigit() accepts
    # them and int() then raises or misparses. The length cap keeps a
    # thousands-of-digits part from tripping int conversion limits; no
    # in-memory list is that long.
    return part.isascii() and part.isdigit() and len(part) <= 18


def _resolve(doc: Any, parts: list[str]) -> Iterator[tuple[_Path, Any]]:
    """Yield (tuple_path, value) for a path pattern over ``doc``.

    Iterative (explicit stack, Day 28): the recursive form consumed
    one Python frame per pattern part, so a pattern with thousands of
    parts tripped the recursion limit. Yield order is unchanged:
    depth-first, dict insertion order, list order.
    """
    stack: list[tuple[Any, int, _Path]] = [(doc, 0, ())]
    while stack:
        node, index, pfx = stack.pop()
        if index == len(parts):
            yield pfx, node
            continue
        head = parts[index]
        if head == "*":
            if isinstance(node, dict):
                children: Any = list(dict.items(node))
            elif isinstance(node, list):
                children = [
                    (i, list.__getitem__(node, i)) for i in range(list.__len__(node))
                ]
            else:
                children = []
            for key, value in reversed(children):
                stack.append((value, index + 1, pfx + (key,)))
        elif isinstance(node, dict) and dict.__contains__(node, head):
            stack.append((dict.__getitem__(node, head), index + 1, pfx + (head,)))
        elif (
            isinstance(node, list)
            and _is_index_part(head)
            and int(head) < list.__len__(node)
        ):
            stack.append(
                (list.__getitem__(node, int(head)), index + 1, pfx + (int(head),))
            )


def _walk_leaves(doc: Any) -> Iterator[tuple[_Path, Any]]:
    """Yield (tuple_path, value) for every leaf in ``doc``.

    Iterative (explicit stack, Day 28): the recursive form consumed
    one Python frame per document level, so judging a state nested
    past the recursion limit raised a raw RecursionError even though
    the state itself parses and stores fine. Yield order is
    unchanged: depth-first, dict insertion order, list order.
    """
    stack: list[tuple[Any, _Path]] = [(doc, ())]
    while stack:
        node, pfx = stack.pop()
        if isinstance(node, dict):
            for key in reversed(list(dict.keys(node))):
                stack.append((dict.__getitem__(node, key), pfx + (key,)))
        elif isinstance(node, list):
            for i in reversed(range(list.__len__(node))):
                stack.append((list.__getitem__(node, i), pfx + (i,)))
        else:
            yield pfx, node


def _walk_descendants(doc: Any, pfx: _Path) -> Iterator[tuple[_Path, Any]]:
    """Every node below ``doc``: containers and leaves alike.

    Scoped patterns used to yield only leaves (plus empty
    containers) under the named container, so a nested container
    was never itself a target: ``type_stable("a")`` missed
    ``a.b`` dict -> list and ``monotonic("a")`` missed a number at
    ``a.b`` hidden under a container, both of which the unscoped
    walk catches. Yielding every descendant node makes the scoped
    form at least as strong as the unscoped form inside the
    covered subtree. Numeric checks ignore the extra container
    targets as before.
    """
    stack: list[tuple[Any, _Path]] = []
    if isinstance(doc, dict):
        stack.extend(
            (dict.__getitem__(doc, k), pfx + (k,))
            for k in reversed(list(dict.keys(doc)))
        )
    elif isinstance(doc, list):
        stack.extend(
            (list.__getitem__(doc, i), pfx + (i,))
            for i in reversed(range(list.__len__(doc)))
        )
    while stack:
        node, path = stack.pop()
        yield path, node
        if isinstance(node, dict):
            for key in reversed(list(dict.keys(node))):
                stack.append((dict.__getitem__(node, key), path + (key,)))
        elif isinstance(node, list):
            for i in reversed(range(list.__len__(node))):
                stack.append((list.__getitem__(node, i), path + (i,)))


def _walk_all(doc: Any) -> Iterator[tuple[_Path, Any]]:
    """Every node below the root: containers and leaves alike.

    A leaf-only walk is container-blind with no paths:
    ``{"a": {"b": 1}} -> {"a": [1]}`` produced only missing-path
    leaves, so type_stable saw nothing, and
    ``{"a": 10} -> {"a": {"b": 0}}`` hid the numeric field behind a
    container so monotonic saw nothing. Yielding each container
    as its own target makes both transitions visible.
    """
    stack: list[tuple[Any, _Path]] = []
    if isinstance(doc, dict):
        stack.extend(
            (dict.__getitem__(doc, k), (k,)) for k in reversed(list(dict.keys(doc)))
        )
    elif isinstance(doc, list):
        stack.extend(
            (list.__getitem__(doc, i), (i,)) for i in reversed(range(list.__len__(doc)))
        )
    while stack:
        node, path = stack.pop()
        yield path, node
        if isinstance(node, dict):
            for key in reversed(list(dict.keys(node))):
                stack.append((dict.__getitem__(node, key), path + (key,)))
        elif isinstance(node, list):
            for i in reversed(range(list.__len__(node))):
                stack.append((list.__getitem__(node, i), path + (i,)))


def _targets(
    new: dict[str, Any], paths: tuple[str, ...]
) -> Iterator[tuple[_Path, Any]]:
    if not paths:
        yield from _walk_all(new)
    else:
        for pattern in paths:
            for path, value in _resolve(new, pattern.split(".")):
                if isinstance(value, (dict, list)):
                    # A pattern naming a container covers its
                    # contents: no_negative("a") must see
                    # {"a": {"b": -1}}, and type_stable("a") must
                    # see the container itself (1 -> {} is a kind
                    # change even though {} has no leaves). Yield
                    # the container, then descend.
                    yield path, value
                    yield from _walk_descendants(value, path)
                else:
                    yield path, value


def _pattern_matches(doc: Any, parts: list[str]) -> Iterator[tuple[_Path, Any, bool]]:
    """Yield (path, value, shadowed) for a pattern over ``doc``.

    Exact matches resolve part by part. A match is *shadowed* when
    resolution only succeeds by seeing through a restructured
    parent: a non-numeric part meeting a list descends into the
    elements retrying the same part (``a.b`` over
    ``{"a": [{"b": -100}]}``), and a scalar standing where the
    pattern still has parts left blocks the path (``a.b`` over
    ``{"a": 0}``). Shadowed matches are where scoped invariants
    used to go blind: the field was present in every sense that
    matters, just not at the exact structural location, so one
    restructuring step bridged monotonic decreases and hid
    negatives and kind changes.
    """
    stack: list[tuple[Any, int, _Path, bool]] = [(doc, 0, (), False)]
    while stack:
        node, index, pfx, shadowed = stack.pop()
        if index == len(parts):
            yield pfx, node, shadowed
            continue
        head = parts[index]
        if head == "*":
            if isinstance(node, dict):
                children: Any = list(dict.items(node))
            elif isinstance(node, list):
                children = [
                    (i, list.__getitem__(node, i)) for i in range(list.__len__(node))
                ]
            else:
                yield pfx, node, True
                continue
            for key, value in reversed(children):
                stack.append((value, index + 1, pfx + (key,), shadowed))
        elif isinstance(node, dict):
            if dict.__contains__(node, head):
                stack.append(
                    (dict.__getitem__(node, head), index + 1, pfx + (head,), shadowed)
                )
            # Absent key: the field is genuinely not there (removal
            # or never set), not shadowed.
        elif isinstance(node, list):
            if _is_index_part(head):
                if int(head) < list.__len__(node):
                    stack.append(
                        (
                            list.__getitem__(node, int(head)),
                            index + 1,
                            pfx + (int(head),),
                            shadowed,
                        )
                    )
            else:
                # Restructured parent: the named field can only be
                # inside the elements now. Descend transparently
                # and mark anything found as shadowed.
                for i in reversed(range(list.__len__(node))):
                    stack.append((list.__getitem__(node, i), index, pfx + (i,), True))
        else:
            # A scalar where the pattern expects a container blocks
            # the path; the scalar itself is the shadow target.
            yield pfx, node, True


def _shadow_targets(
    new: dict[str, Any], paths: tuple[str, ...]
) -> Iterator[tuple[_Path, Any]]:
    """Shadowed matches for scoped patterns, containers expanded."""
    for pattern in paths:
        for path, value, shadowed in _pattern_matches(new, pattern.split(".")):
            if not shadowed:
                continue
            yield path, value
            if isinstance(value, (dict, list)):
                yield from _walk_descendants(value, path)


def _check_not_restructured(
    old: dict[str, Any], new: dict[str, Any], paths: tuple[str, ...], label: str
) -> None:
    """Reject scoped paths hidden by a restructured parent.

    Two shapes: the field survives only as a shadowed match in the
    new state (list parent, scalar parent), or it resolved in the
    old state and an ancestor changed kind in the new state while
    the field itself vanished (``{"a": {"b": 10}}`` to
    ``{"a": []}``). Plain removal under an unchanged ancestor
    stays ignored, as documented; removal is the caller's
    explicit act, restructuring is how a decrease or kind change
    was bridged past judgment in two steps.
    """
    for pattern in paths:
        parts = pattern.split(".")
        for path, _value, shadowed in _pattern_matches(new, parts):
            if shadowed:
                raise InvariantViolation(
                    f"{label}: {_display(path)} is shadowed by a "
                    f"restructured parent for scoped path {pattern!r}; "
                    "the field must stay at its structural location"
                )
        for path, _value in _resolve(old, parts):
            if _lookup(new, path) is not _MISSING:
                continue
            for depth in range(1, len(path)):
                prefix = path[:depth]
                old_node = _lookup(old, prefix)
                new_node = _lookup(new, prefix)
                if new_node is _MISSING:
                    continue
                if _kind(old_node) != _kind(new_node):
                    raise InvariantViolation(
                        f"{label}: {_display(prefix)} changed "
                        f"{_kind(old_node)} -> {_kind(new_node)} while "
                        f"scoped path {pattern!r} was set; restructuring "
                        "a parent cannot bridge judgment"
                    )


def _lookup(doc: Any, path: _Path) -> Any:
    """Value at an exact tuple path in ``doc``, or _MISSING.

    An int element came from a list index; in the other document it
    also matches a numeric string dict key (the dotted notation
    "a.0" names both), and vice versa for a digit string element.
    Literal dotted keys stay literal: ("a.b",) never resolves as
    ("a", "b").
    """
    cur = doc
    for part in path:
        if isinstance(cur, dict):
            if dict.__contains__(cur, part):
                cur = dict.__getitem__(cur, part)
            elif isinstance(part, int) and dict.__contains__(cur, str(part)):
                cur = dict.__getitem__(cur, str(part))
            elif isinstance(part, int):
                # A leading-zero key ("01") names the same index
                # the dotted pattern resolved in the other
                # document; without this, restructuring dict to
                # list hid the old value and monotonic/type_stable
                # passed a decrease. Scan only on the miss path.
                match = _MISSING
                for key in dict.keys(cur):
                    if type(key) is str and _is_index_part(key) and int(key) == part:
                        match = dict.__getitem__(cur, key)
                        break
                if match is _MISSING:
                    return _MISSING
                cur = match
            else:
                return _MISSING
        elif isinstance(cur, list):
            if isinstance(part, int):
                idx = part
            elif isinstance(part, str) and _is_index_part(part):
                idx = int(part)
            else:
                return _MISSING
            if idx < 0 or idx >= list.__len__(cur):
                return _MISSING
            cur = list.__getitem__(cur, idx)
        else:
            return _MISSING
    return cur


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


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _plain_number(value: Any) -> int | float:
    """Underlying numeric value, bypassing subclass comparisons.

    An int subclass with lying __lt__/__ge__ passed no_negative
    and monotonic while carrying a negative or decreased value.
    """
    if isinstance(value, float):
        return float.__float__(value)
    return int.__int__(value)


def _validate_paths(paths: tuple[Any, ...]) -> tuple[str, ...]:
    plain_paths: list[str] = []
    for path in paths:
        if not isinstance(path, str):
            raise TypeError(f"path must be a string, got {type(path).__name__}")
        if not path:
            raise ValueError("path must not be empty")
        try:
            path.encode("utf-8")
        except UnicodeEncodeError:
            # A surrogate path can never name a stored key (the
            # write gate rejects surrogate keys), and embedding it
            # in a violation reason made the reason itself
            # unencodable. Fail at construction, naming the cause.
            raise ValueError("path must not contain lone surrogates") from None
        # Plain text only: a str subclass overriding split()
        # redirected the check to a different field entirely.
        plain_paths.append(str.__str__(path))
    return tuple(plain_paths)


def no_negative(*paths: str) -> Invariant:
    """Reject a transition that would leave a numeric field negative."""
    paths = _validate_paths(paths)

    def check(old: dict[str, Any], new: dict[str, Any]) -> None:
        # Shadow targets included: a negative one list level below
        # a restructured parent is still the scoped field's value
        # in hiding, not an unrelated number.
        for path, value in _targets(new, paths):
            if _is_number(value) and _plain_number(value) < 0:
                raise InvariantViolation(f"no_negative: {_display(path)} = {value}")
        for path, value in _shadow_targets(new, paths):
            if _is_number(value) and _plain_number(value) < 0:
                raise InvariantViolation(
                    f"no_negative: {_display(path)} = {value} "
                    "(shadowed by a restructured parent)"
                )

    return check


def monotonic(*paths: str, strict: bool = False) -> Invariant:
    """Reject a transition that decreases a numeric field.

    With ``strict=False`` (default) the value may stay equal; with
    ``strict=True`` it must strictly increase. Missing old values are
    treated as negative infinity (first write always passes); a field
    removed in the new state is ignored.

    Bool is not numeric here, and no non-number can bridge a
    decrease: ``10 -> True -> 0`` and ``10 -> "x" -> 0`` used to
    pass both steps because each step had a non-numeric side. A
    transition between a number and any non-number (bool, string,
    null, container) rejects; non-number to non-number is not a
    numeric field and passes.
    """
    paths = _validate_paths(paths)
    if not isinstance(strict, bool):
        # strict="false" is truthy: it silently enabled strict
        # mode, the opposite of what the caller spelled.
        raise TypeError(f"strict must be a bool, got {type(strict).__name__}")

    def check(old: dict[str, Any], new: dict[str, Any]) -> None:
        _check_not_restructured(old, new, paths, "monotonic")
        for path, new_value in _targets(new, paths):
            old_value = _lookup(old, path)
            if old_value is _MISSING:
                continue  # first write always passes
            if _is_number(new_value) != _is_number(old_value):
                raise InvariantViolation(
                    f"monotonic: {_display(path)} went {old_value} -> "
                    f"{new_value} (non-number cannot bridge a decrease)"
                )
            if not _is_number(new_value):
                continue  # was not numeric: nothing to compare
            plain_new = _plain_number(new_value)
            plain_old = _plain_number(old_value)
            ok = plain_new > plain_old if strict else plain_new >= plain_old
            if not ok:
                raise InvariantViolation(
                    f"monotonic: {_display(path)} went {old_value} -> {new_value}"
                )

    return check


def type_stable(*paths: str) -> Invariant:
    """Reject a transition that changes the type of a set field.

    The first write of a field fixes its type: ``int``/``float`` are
    treated as one numeric kind (JSON has a single number type), and
    ``bool`` is distinct from numbers. A field removed in the new state
    is ignored; use :func:`immutable_fields` when removal must also fail.
    """
    paths = _validate_paths(paths)

    def check(old: dict[str, Any], new: dict[str, Any]) -> None:
        _check_not_restructured(old, new, paths, "type_stable")
        for path, new_value in _targets(new, paths):
            old_value = _lookup(old, path)
            if old_value is _MISSING:
                continue  # first write fixes the type
            if _kind(new_value) != _kind(old_value):
                raise InvariantViolation(
                    f"type_stable: {_display(path)} changed "
                    f"{_kind(old_value)} -> {_kind(new_value)}"
                )

    return check


def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return "null"


def immutable_fields(*paths: str) -> Invariant:
    """Reject a transition that changes or removes a once-set field.

    Unlike :func:`respect_locks` (dynamic: the lock list lives in the
    document and is itself versioned), the immutable paths are declared
    once at handle construction. A field that is absent in the old state
    may be set exactly once; afterwards its value must be identical.
    """
    paths = _validate_paths(paths)

    def check(old: dict[str, Any], new: dict[str, Any]) -> None:
        if not paths:
            # No patterns means every leaf (module contract, as
            # the other helpers honor via _targets). Iterating
            # the empty tuple made immutable_fields() a silent
            # no-op: a=1 then a=2 both committed.
            old_vals = dict(_walk_all(old))
            new_vals = dict(_walk_all(new))
            for path, old_value in old_vals.items():
                if path not in new_vals:
                    raise InvariantViolation(
                        f"immutable_fields: {_display(path)} removed after being set"
                    )
                if not _canon_equal(new_vals[path], old_value):
                    raise InvariantViolation(
                        f"immutable_fields: {_display(path)} changed after being set"
                    )
            return
        for pattern in paths:
            old_vals = dict(_resolve(old, pattern.split(".")))
            new_vals = dict(_resolve(new, pattern.split(".")))
            for path, old_value in old_vals.items():
                if path not in new_vals:
                    raise InvariantViolation(
                        f"immutable_fields: {_display(path)} removed after being set"
                    )
                if not _canon_equal(new_vals[path], old_value):
                    raise InvariantViolation(
                        f"immutable_fields: {_display(path)} changed after being set"
                    )

    return check


def finite_numbers(*paths: str) -> Invariant:
    """Reject non-finite numbers (inf; NaN is already rejected at the gate)."""
    paths = _validate_paths(paths)

    def check(old: dict[str, Any], new: dict[str, Any]) -> None:
        for path, value in _targets(new, paths):
            # Ints are always finite; math.isfinite converts to float
            # and overflows on huge ints (10**400) with a raw
            # OverflowError and no REJECTED row.
            if isinstance(value, float) and not math.isfinite(float.__float__(value)):
                raise InvariantViolation(f"finite_numbers: {_display(path)} = {value}")
        for path, value in _shadow_targets(new, paths):
            if isinstance(value, float) and not math.isfinite(float.__float__(value)):
                raise InvariantViolation(
                    f"finite_numbers: {_display(path)} = {value} "
                    "(shadowed by a restructured parent)"
                )

    return check


def require_keys(*paths: str) -> Invariant:
    """Reject a transition missing any of the required paths."""
    if not paths:
        # No sensible "all keys" semantics: silently guarding
        # nothing disarms the check on a typo'd path list.
        raise ValueError(
            "require_keys needs at least one path to require"
        )
    paths = _validate_paths(paths)

    def check(old: dict[str, Any], new: dict[str, Any]) -> None:
        for pattern in paths:
            if not any(True for _ in _resolve(new, pattern.split("."))):
                raise InvariantViolation(f"require_keys: missing {pattern}")

    return check


def respect_locks(lock_key: str = "_locks") -> Invariant:
    """Reject changes to locked paths.

    Convention: ``old[lock_key]`` is a list of path patterns. A locked path's
    value must be identical in the new state, and locked paths cannot be
    removed. Locking and unlocking are ordinary versioned updates (edit the
    list), so every lock change is itself audited. A missing lock
    key means nothing is locked. A present but malformed lock list
    (not a list, or holding non-string or empty patterns) rejects:
    silently ignoring it turned ``{"_locks": "budget"}`` into no
    locks at all, so the locked field could change freely.
    """
    if not isinstance(lock_key, str):
        raise TypeError(f"lock_key must be a string, got {type(lock_key).__name__}")
    lock_key = str.__str__(lock_key)
    if not lock_key:
        raise ValueError("lock_key must not be empty")
    try:
        lock_key.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("lock_key must not contain lone surrogates") from None

    def check(old: dict[str, Any], new: dict[str, Any]) -> None:
        if not dict.__contains__(old, lock_key):
            return
        locked = dict.__getitem__(old, lock_key)
        if not isinstance(locked, list):
            raise InvariantViolation(
                f"respect_locks: {lock_key} must be a list of path "
                f"patterns, got {type(locked).__name__}"
            )
        for raw_pattern in [
            list.__getitem__(locked, i) for i in range(list.__len__(locked))
        ]:
            pattern = (
                str.__str__(raw_pattern)
                if isinstance(raw_pattern, str)
                else raw_pattern
            )
            if not isinstance(pattern, str) or not pattern:
                raise InvariantViolation(
                    f"respect_locks: lock patterns must be nonempty "
                    f"strings, got {pattern!r:.80}"
                )
            try:
                pattern.encode("utf-8")
            except UnicodeEncodeError:
                raise InvariantViolation(
                    "respect_locks: lock pattern must not contain "
                    "lone surrogates"
                ) from None
            if pattern != pattern.strip() or any(
                unicodedata.category(ch) in ("Cf", "Cc")
                for ch in pattern
            ):
                # A pattern that can never name the stored key it
                # looks like silently disarms the lock.
                raise InvariantViolation(
                    f"respect_locks: lock pattern {pattern!r:.80} "
                    "is padded or carries format/control characters"
                )
            old_vals = dict(_resolve(old, pattern.split(".")))
            new_vals = dict(_resolve(new, pattern.split(".")))
            for path, old_value in old_vals.items():
                if path not in new_vals:
                    raise InvariantViolation(
                        f"respect_locks: {_display(path)} removed while locked"
                    )
                if not _canon_equal(new_vals[path], old_value):
                    raise InvariantViolation(
                        f"respect_locks: {_display(path)} changed while locked"
                    )

    return check


def all_of(*invs: Invariant) -> Invariant:
    """Conjunction: reject when any sub-invariant rejects, reporting every reason.

    The engine short-circuits on the first rejecting invariant in the list,
    so a plain list reports only one reason. ``all_of`` evaluates every
    sub-invariant and raises a single :class:`InvariantViolation` joining
    all reasons, so operators see every violated rule at once.

    Verdict-equivalent to listing the sub-invariants separately: the
    COMMITTED/REJECTED outcome is identical, only the reported reason is
    richer (see ``docs/spec/invariant-composition.md``). ``all_of()`` with
    no sub-invariants accepts everything. A crashing sub-invariant (any
    exception other than ``InvariantViolation``) propagates, matching
    engine behavior.
    """
    for inv in invs:
        if not callable(inv):
            raise TypeError(f"invariant must be callable, got {type(inv).__name__}")

    def check(old: dict[str, Any], new: dict[str, Any]) -> None:
        reasons: list[str] = []
        for inv in invs:
            try:
                # Copy isolation: a sub-invariant that mutates its
                # arguments must not change what later
                # sub-invariants judge or the caller's dicts.
                result = inv(_deepcopy_state(old), _deepcopy_state(new))
                # Same fail-closed rule as the engine: a
                # predicate-style False/reason-string return is a
                # rejection, not a silent pass.
                if result is False:
                    reasons.append("invariant returned False")
                elif isinstance(result, str) and result:
                    reasons.append(result)
                elif result is not None and result is not True:
                    reasons.append(
                        "invariant returned "
                        f"{type(result).__name__}, expected None"
                    )
            except InvariantViolation as e:
                # A non-string reason used to crash the join with a
                # raw TypeError, masking every real reason.
                text = e.reason if isinstance(e.reason, str) else str(e.reason)
                reasons.append(text.encode("utf-8", "replace").decode("utf-8"))
        if reasons:
            raise InvariantViolation("; ".join(reasons))

    return check
