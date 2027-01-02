"""Agent handoff interface: the first agent-facing API on the WORLD primitive.

Two operations, stdlib only, no LLM provider dependency:

    save_state(world, state, ...) -> int   # returns the committed version
    load_state(world, ...) -> AgentState

The work state is a structured document with seven sections:
objective, decisions, assumptions, evidence, tasks, open questions,
next actions. Prompt 9 adds four more, for evidence-backed state:
sources, claims, artifacts, and verifications (see
``docs/EVIDENCE_MODEL.md``). The new sections are additive; states
saved before they existed load with them empty. It is stored under
the reserved ``"handoff"`` key of the world's JSON document. A
fresh agent needs nothing but the world name to recover the
canonical state:

    state = load_state("research-acme")   # objective, decisions, ...

Decisions, assumptions, and evidence carry the research state model's
identity and provenance fields (``docs/state-model.md``): stable ids,
lifecycle status, supersession links, confidence, and evidence links.
``save_state`` validates the revision graph's referential integrity
before proposing, and :func:`revision_chain` derives one decision's
revision history from the committed snapshots.

A successor agent that never saw the conversation continues from a
continuation packet (:func:`continuation_packet`), a provider-neutral
bundle carrying the eleven fields Prompt 4 names (objective,
completed work, remaining tasks, decisions with rationale, evidence,
unresolved questions, artifact references, dependencies, known
errors, state version, next action), available as JSON or as
deterministic plain text (:func:`render_packet_text`).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .core import (
    _DEFAULT_DIRNAME,
    _DIR_ENV_VAR,
    _NAME_RE,
    ConflictError,
    IdempotencyConflictError,
    World,
    _deepcopy_state,
    _validate_write_metadata,
)
from .transactions import live_transactions

__all__ = [
    "AgentState",
    "Artifact",
    "Assumption",
    "Claim",
    "Decision",
    "Evidence",
    "Source",
    "Task",
    "VerificationResult",
    "content_hash_for",
    "continuation_packet",
    "load_state",
    "packet_from_state",
    "project_state",
    "render_packet_text",
    "revision_chain",
    "save_state",
    "validate_state",
]

#: Reserved top-level key of the world document holding the handoff state.
HANDOFF_KEY = "handoff"

#: Version of the continuation packet format. The packet is plain JSON
#: plus a plain-text rendering; it names no model provider and uses no
#: provider-specific formatting, so any agent can consume it.
PACKET_FORMAT = "world-continuation/1"

#: Lifecycle states of a decision (docs/state-model.md).
DECISION_STATUSES = ("proposed", "accepted", "superseded", "reversed")
#: Confidence levels of an assumption (docs/state-model.md).
ASSUMPTION_CONFIDENCES = ("low", "medium", "high")
#: Lifecycle states of an assumption (docs/state-model.md).
ASSUMPTION_STATUSES = ("active", "validated", "invalidated", "stale")
#: Lifecycle states of a task (docs/DATA_MODEL_PROPOSAL.md).
TASK_STATUSES = ("proposed", "in_progress", "blocked", "done", "dropped")
#: Lifecycle states of a claim (Prompt 9, docs/EVIDENCE_MODEL.md).
CLAIM_STATUSES = ("asserted", "contested", "superseded", "retracted")
#: Verification states of a claim. These record the outcome of
#: deterministic integrity checks (content hashes match, cited
#: evidence is present and unchallenged). They never assert that
#: the claim is factually true; see docs/EVIDENCE_MODEL.md.
CLAIM_VERIFICATIONS = ("unverified", "verified", "disputed", "refuted")
#: Stances an evidence item takes toward the claims it bears on.
EVIDENCE_STANCES = ("supports", "contradicts", "context")
#: Subject kinds a verification result can name.
VERIFICATION_SUBJECT_KINDS = ("claim", "evidence", "source", "artifact", "decision")
#: Outcomes of a verification check.
VERIFICATION_OUTCOMES = ("passed", "failed")

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


def _require_no_surrogates(value: Any, label: str) -> None:
    """Reject lone surrogates anywhere in a nested JSON-shaped value.

    validate_state rejects them in stored state, but the reading
    views (packet, projection, rendered text) accepted them and
    then crashed UTF-8 encoding of what a successor receives.
    Iterative with a seen set, so a cyclic hand-built packet
    cannot hang the check.
    """
    seen: set[int] = set()
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            try:
                node.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(f"{label} must not contain lone surrogates") from None
        elif isinstance(node, dict):
            if id(node) in seen:
                continue
            seen.add(id(node))
            stack.extend(node.keys())
            stack.extend(node.values())
        elif isinstance(node, (list, tuple)):
            if id(node) in seen:
                continue
            seen.add(id(node))
            stack.extend(node)


def content_hash_for(content: str | bytes) -> str:
    """SHA-256 hex digest of source or artifact content.

    The deterministic way to fill a ``content_hash`` field: hash
    the exact bytes the source or artifact held when it was
    recorded. A later reader rehashes the content it holds and
    compares; a mismatch proves the content changed, which is an
    integrity statement about the record, not a truth statement
    about any claim the content supports.
    """
    if isinstance(content, str):
        _require_no_surrogates(content, "content")
        data = content.encode("utf-8")
    elif isinstance(content, bytes):
        data = content
    else:
        raise TypeError(
            f"content must be a string or bytes, got {type(content).__name__}"
        )
    return hashlib.sha256(data).hexdigest()


def _require_content_hash(value: Any, field_name: str) -> str:
    _require_str_field(value, field_name)
    # Plain text: a str subclass with __bool__ False skipped the
    # format check and committed a state load_state rejects.
    value = str.__str__(value)
    if value and not _SHA256_HEX_RE.fullmatch(value):
        raise ValueError(
            f"{field_name} must be empty or a lowercase SHA-256 hex digest "
            f"(64 hex characters), got {value!r}"
        )
    return value


def _require_str_field(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string, got {type(value).__name__}")
    return value


def _require_optional_str_field(value: Any, field_name: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise TypeError(
            f"{field_name} must be a string or None, got {type(value).__name__}"
        )
    return value


def _snapshot_sequence(value: Any) -> list:
    """Stored contents of a list/tuple, bypassing __iter__ overrides.

    A list subclass whose __iter__ flips between calls passed
    validation on its first contents and stored the second, so a
    str list could carry ints into the saved state.
    """
    if isinstance(value, list):
        return [list.__getitem__(value, i) for i in range(list.__len__(value))]
    return [tuple.__getitem__(value, i) for i in range(tuple.__len__(value))]


def _require_section(value: Any, field_name: str, item_type: type) -> list:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise TypeError(
            f"{field_name} must be a list or tuple, got {type(value).__name__}"
        )
    entries = _snapshot_sequence(value)
    for entry in entries:
        if not isinstance(entry, item_type):
            raise TypeError(
                f"{field_name} entries must be {item_type.__name__} instances, "
                f"got {type(entry).__name__}"
            )
    return entries


def _require_str_list(value: Any, field_name: str) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise TypeError(
            f"{field_name} must be a list or tuple of strings, "
            f"got {type(value).__name__}"
        )
    entries = _snapshot_sequence(value)
    for entry in entries:
        if not isinstance(entry, str):
            raise TypeError(
                f"{field_name} entries must be strings, got {type(entry).__name__}"
            )
    return entries


def _check_record_keys(
    cls: type, data: dict[str, Any], label: str, required: tuple[str, ...] = ()
) -> None:
    """Reject unknown or missing keys in a stored record.

    Silently dropping an unknown key loses links and stances to a
    typo (``evidence_id`` for ``evidence_ids`` loaded as no
    evidence at all); a missing required key used to surface as a
    bare KeyError far from the malformed record.
    """
    from dataclasses import fields as _fields

    allowed = {f.name for f in _fields(cls)}
    unknown = sorted(set(data) - allowed, key=repr)
    if unknown:
        raise ValueError(f"{label} record has unknown keys {unknown}")
    missing = [key for key in required if key not in data]
    if missing:
        raise ValueError(f"{label} record is missing {missing}")


@dataclass
class Source:
    """A first-class source a claim or evidence item rests on.

    ``reference`` is the citation (a path, URL, or document name);
    WORLD stores the reference, not the content. ``content_hash``
    is the SHA-256 of the content as recorded (see
    :func:`content_hash_for`), so a later reader holding the
    content can check it is the same content; an empty hash means
    none was recorded. ``retrieved_by`` and ``retrieved_at`` are
    attribution: the actor string and timestamp the recorder
    asserted. Actor is self-asserted everywhere in WORLD, so these
    fields record what was claimed, never a verified identity.
    """

    reference: str
    id: str = ""
    title: str = ""
    kind: str = ""
    content_hash: str = ""
    retrieved_by: str = ""
    retrieved_at: str = ""

    def __post_init__(self) -> None:
        _require_str_field(self.reference, "reference")
        _require_str_field(self.id, "id")
        _require_str_field(self.title, "title")
        _require_str_field(self.kind, "kind")
        _require_content_hash(self.content_hash, "content_hash")
        _require_str_field(self.retrieved_by, "retrieved_by")
        _require_str_field(self.retrieved_at, "retrieved_at")
        _parse_timestamp(self.retrieved_at, "retrieved_at")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Source:
        if not isinstance(data, dict):
            raise TypeError(f"source must be a dict, got {type(data).__name__}")
        _check_record_keys(cls, data, "source", ("reference",))
        return cls(
            reference=data["reference"],
            id=data.get("id", ""),
            title=data.get("title", ""),
            kind=data.get("kind", ""),
            content_hash=data.get("content_hash", ""),
            retrieved_by=data.get("retrieved_by", ""),
            retrieved_at=data.get("retrieved_at", ""),
        )


@dataclass
class Claim:
    """An assertion whose support can be inspected and challenged.

    Before Prompt 9 a claim existed only as the free-text ``claim``
    field inside an :class:`Evidence` item, so nothing could link
    to it, contest it, or track its revisions. As an entity it
    carries: ``evidence_ids``, the evidence items bearing on it
    (each item's ``stance`` says whether it supports, contradicts,
    or merely contextualizes the claim); ``confidence`` on the same
    scale assumptions use; ``verification``, the outcome state of
    deterministic integrity checks over the claim's record (see
    ``CLAIM_VERIFICATIONS``: integrity only, never factual truth);
    ``status``, the lifecycle state, with ``supersedes`` giving
    revision and supersession history the way decisions have it;
    and ``asserted_by`` / ``asserted_at`` attribution (actor is
    self-asserted, as everywhere in WORLD).
    """

    text: str
    id: str = ""
    status: str = "asserted"
    confidence: str = "medium"
    verification: str = "unverified"
    evidence_ids: list[str] = field(default_factory=list)
    supersedes: str | None = None
    asserted_by: str = ""
    asserted_at: str = ""

    def __post_init__(self) -> None:
        _require_str_field(self.text, "text")
        _require_str_field(self.id, "id")
        _require_str_field(self.status, "status")
        if self.status not in CLAIM_STATUSES:
            raise ValueError(
                f"invalid claim status {self.status!r}: "
                f"use one of {', '.join(CLAIM_STATUSES)}"
            )
        _require_str_field(self.confidence, "confidence")
        if self.confidence not in ASSUMPTION_CONFIDENCES:
            raise ValueError(
                f"invalid claim confidence {self.confidence!r}: "
                f"use one of {', '.join(ASSUMPTION_CONFIDENCES)}"
            )
        _require_str_field(self.verification, "verification")
        if self.verification not in CLAIM_VERIFICATIONS:
            raise ValueError(
                f"invalid claim verification {self.verification!r}: "
                f"use one of {', '.join(CLAIM_VERIFICATIONS)}"
            )
        object.__setattr__(
            self, "evidence_ids", _require_str_list(self.evidence_ids, "evidence_ids")
        )
        _require_optional_str_field(self.supersedes, "supersedes")
        _require_str_field(self.asserted_by, "asserted_by")
        _require_str_field(self.asserted_at, "asserted_at")
        _parse_timestamp(self.asserted_at, "asserted_at")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Claim:
        if not isinstance(data, dict):
            raise TypeError(f"claim must be a dict, got {type(data).__name__}")
        _check_record_keys(cls, data, "claim", ("text",))
        return cls(
            text=data["text"],
            id=data.get("id", ""),
            status=data.get("status", "asserted"),
            confidence=data.get("confidence", "medium"),
            verification=data.get("verification", "unverified"),
            evidence_ids=data.get("evidence_ids", []),
            supersedes=data.get("supersedes"),
            asserted_by=data.get("asserted_by", ""),
            asserted_at=data.get("asserted_at", ""),
        )


@dataclass
class Decision:
    """A decision the agent made, with the reasoning behind it.

    ``id`` is a stable, author-assigned identifier that persists across
    revisions; it is required once revision features are used.
    ``status`` is the lifecycle state (default ``"accepted"``).
    ``supersedes`` names the id of the decision this one replaces, and
    ``evidence_ids`` links to the :class:`Evidence` items backing it.
    ``claim_ids`` links to the :class:`Claim` objects the decision
    rests on, so evidence can reach the decision through the claims
    it supports (Prompt 9 dependency propagation).
    """

    text: str
    rationale: str = ""
    id: str = ""
    status: str = "accepted"
    supersedes: str | None = None
    evidence_ids: list[str] = field(default_factory=list)
    claim_ids: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        _require_str_field(self.text, "text")
        _require_str_field(self.rationale, "rationale")
        _require_str_field(self.id, "id")
        _require_str_field(self.status, "status")
        if self.status not in DECISION_STATUSES:
            raise ValueError(
                f"invalid decision status {self.status!r}: "
                f"use one of {', '.join(DECISION_STATUSES)}"
            )
        _require_optional_str_field(self.supersedes, "supersedes")
        object.__setattr__(
            self, "evidence_ids", _require_str_list(self.evidence_ids, "evidence_ids")
        )
        object.__setattr__(
            self, "claim_ids", _require_str_list(self.claim_ids, "claim_ids")
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Decision:
        if not isinstance(data, dict):
            raise TypeError(f"decision must be a dict, got {type(data).__name__}")
        _check_record_keys(cls, data, "decision", ("text",))
        return cls(
            text=data["text"],
            rationale=data.get("rationale", ""),
            id=data.get("id", ""),
            status=data.get("status", "accepted"),
            supersedes=data.get("supersedes"),
            evidence_ids=data.get("evidence_ids", []),
            claim_ids=data.get("claim_ids", []),
        )


def _parse_timestamp(value: str, label: str) -> datetime | None:
    """Parse an optional ISO 8601 timestamp; empty means unknown.

    A timestamp without a UTC offset is rejected: freshness computed
    against a guessed timezone would be silently wrong.
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise TypeError(
            f"{label} must be an ISO 8601 string, got {type(value).__name__}"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} is not an ISO 8601 timestamp: {value!r}") from None
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must carry a UTC offset: {value!r}")
    return parsed


@dataclass
class Evidence:
    """A finding backing the work, with where it came from.

    ``id`` is a stable, author-assigned identifier that decisions and
    assumptions link to; ``kind`` classifies the basis (for example
    ``"measurement"``, ``"document"``, ``"quote"``). ``source`` is
    the free-text citation it has always been; ``source_id``
    (Prompt 9) optionally links to a first-class :class:`Source`
    carrying the content hash. ``stance`` says how this item bears
    on the claims that link to it: ``"supports"`` (the default, and
    what every pre-Prompt 9 item means), ``"contradicts"``, or
    ``"context"``. Contradictory evidence is how a claim gets
    challenged without deleting the original item. ``observed_at``
    and ``valid_until`` are optional ISO 8601 timestamps with UTC
    offset; empty means unknown age, which freshness reporting treats
    as unknown, never as fresh (see :mod:`world.freshness`).
    """

    claim: str
    source: str = ""
    id: str = ""
    kind: str = ""
    source_id: str | None = None
    stance: str = "supports"
    observed_at: str = ""
    valid_until: str = ""
    challenges: str | None = None

    def __post_init__(self) -> None:
        _require_str_field(self.claim, "claim")
        _require_str_field(self.source, "source")
        _require_str_field(self.id, "id")
        _require_str_field(self.kind, "kind")
        _require_optional_str_field(self.source_id, "source_id")
        _require_str_field(self.stance, "stance")
        if self.stance not in EVIDENCE_STANCES:
            raise ValueError(
                f"invalid evidence stance {self.stance!r}: "
                f"use one of {', '.join(EVIDENCE_STANCES)}"
            )
        _require_optional_str_field(self.challenges, "challenges")
        if self.challenges is not None and self.stance != "contradicts":
            raise ValueError("only contradicts-stance evidence can challenge")
        _require_str_field(self.observed_at, "observed_at")
        _require_str_field(self.valid_until, "valid_until")
        observed = _parse_timestamp(self.observed_at, "observed_at")
        valid_until = _parse_timestamp(self.valid_until, "valid_until")
        if observed is not None and valid_until is not None and valid_until < observed:
            raise ValueError("valid_until must not precede observed_at")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Evidence:
        if not isinstance(data, dict):
            raise TypeError(f"evidence must be a dict, got {type(data).__name__}")
        _check_record_keys(cls, data, "evidence", ("claim",))
        return cls(
            claim=data["claim"],
            source=data.get("source", ""),
            id=data.get("id", ""),
            kind=data.get("kind", ""),
            source_id=data.get("source_id"),
            stance=data.get("stance", "supports"),
            observed_at=data.get("observed_at", ""),
            valid_until=data.get("valid_until", ""),
            challenges=data.get("challenges"),
        )


@dataclass
class Assumption:
    """Something taken as true without full evidence.

    ``confidence`` is one of ``"low"``, ``"medium"``, ``"high"``;
    ``status`` tracks the lifecycle (``"active"``, ``"validated"``,
    ``"invalidated"``, ``"stale"``). ``validated_by`` names the id of
    the :class:`Evidence` item that validated the assumption, when one
    has. Experiment #003 found that confidence level and
    fact-versus-assumption status are exactly what free-text handoffs
    lose, which is why they are fields here rather than prose.
    """

    text: str
    id: str = ""
    confidence: str = "medium"
    status: str = "active"
    validated_by: str | None = None

    def __post_init__(self) -> None:
        _require_str_field(self.text, "text")
        _require_str_field(self.id, "id")
        _require_str_field(self.confidence, "confidence")
        _require_str_field(self.status, "status")
        if self.confidence not in ASSUMPTION_CONFIDENCES:
            raise ValueError(
                f"invalid assumption confidence {self.confidence!r}: "
                f"use one of {', '.join(ASSUMPTION_CONFIDENCES)}"
            )
        if self.status not in ASSUMPTION_STATUSES:
            raise ValueError(
                f"invalid assumption status {self.status!r}: "
                f"use one of {', '.join(ASSUMPTION_STATUSES)}"
            )
        _require_optional_str_field(self.validated_by, "validated_by")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Assumption:
        if not isinstance(data, dict):
            raise TypeError(f"assumption must be a dict, got {type(data).__name__}")
        _check_record_keys(cls, data, "assumption", ("text",))
        return cls(
            text=data["text"],
            id=data.get("id", ""),
            confidence=data.get("confidence", "medium"),
            status=data.get("status", "active"),
            validated_by=data.get("validated_by"),
        )


@dataclass
class Task:
    """A unit of work to be done, with lifecycle and ownership.

    The typed form of what ``next_actions`` records as free text
    (docs/DATA_MODEL_PROPOSAL.md). ``id`` is a stable, author-assigned
    identifier; ``status`` is the lifecycle state (default
    ``"proposed"``); ``owner`` names the human or agent responsible
    (self-asserted, like the version log's ``actor``; it is data, not
    a permission). ``parent_id`` links a subtask to its parent task,
    and ``depends_on`` lists task ids that must finish first.
    ``serves`` lists the decision or assumption ids the task serves
    (Prompt 6): it is the link that lets new evidence flag the tasks
    it affects, through the decisions and assumptions they serve.
    """

    title: str
    id: str = ""
    status: str = "proposed"
    owner: str = ""
    parent_id: str | None = None
    depends_on: list[str] = field(default_factory=list)
    serves: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not isinstance(self.title, str):
            raise TypeError(f"title must be a string, got {type(self.title).__name__}")
        if not isinstance(self.id, str):
            raise TypeError(f"id must be a string, got {type(self.id).__name__}")
        if not isinstance(self.status, str):
            raise TypeError(
                f"status must be a string, got {type(self.status).__name__}"
            )
        if self.status not in TASK_STATUSES:
            raise ValueError(
                f"invalid task status {self.status!r}: "
                f"use one of {', '.join(TASK_STATUSES)}"
            )
        if not isinstance(self.owner, str):
            raise TypeError(f"owner must be a string, got {type(self.owner).__name__}")
        if self.parent_id is not None and not isinstance(self.parent_id, str):
            raise TypeError(
                "parent_id must be a string or None, "
                f"got {type(self.parent_id).__name__}"
            )
        for field_name in ("depends_on", "serves"):
            value = getattr(self, field_name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise TypeError(
                    f"{field_name} must be a list or tuple of strings, "
                    f"got {type(value).__name__}"
                )
            for entry in value:
                if not isinstance(entry, str):
                    raise TypeError(
                        f"{field_name} entries must be strings, "
                        f"got {type(entry).__name__}"
                    )
            object.__setattr__(self, field_name, list(value))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Task:
        if not isinstance(data, dict):
            raise TypeError(f"task must be a dict, got {type(data).__name__}")
        _check_record_keys(cls, data, "task", ("title",))
        # No str() coercion: a malformed packet (int id, bare string
        # depends_on) must fail in __post_init__ with a clear type
        # error, not be silently reinterpreted.
        return cls(
            title=data["title"],
            id=data.get("id", ""),
            status=data.get("status", "proposed"),
            owner=data.get("owner", ""),
            parent_id=data.get("parent_id"),
            depends_on=data.get("depends_on", []),
            serves=data.get("serves", []),
        )


@dataclass
class Artifact:
    """A produced file or object the work refers to.

    Field set from docs/DATA_MODEL_PROPOSAL.md section 8.2, plus a
    ``content_hash`` (Prompt 9) so the artifact's integrity can be
    checked the way a source's can. WORLD stores the reference
    (``location``), never the artifact bytes. ``produced_by``
    names the id of the task that produced it, when one did.
    """

    location: str
    id: str = ""
    kind: str = ""
    title: str = ""
    produced_by: str | None = None
    content_hash: str = ""

    def __post_init__(self) -> None:
        _require_str_field(self.location, "location")
        _require_str_field(self.id, "id")
        _require_str_field(self.kind, "kind")
        _require_str_field(self.title, "title")
        _require_optional_str_field(self.produced_by, "produced_by")
        _require_content_hash(self.content_hash, "content_hash")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Artifact:
        if not isinstance(data, dict):
            raise TypeError(f"artifact must be a dict, got {type(data).__name__}")
        _check_record_keys(cls, data, "artifact", ("location",))
        return cls(
            location=data["location"],
            id=data.get("id", ""),
            kind=data.get("kind", ""),
            title=data.get("title", ""),
            produced_by=data.get("produced_by"),
            content_hash=data.get("content_hash", ""),
        )


@dataclass
class VerificationResult:
    """The recorded outcome of one deterministic verification check.

    ``subject_id`` names the entity checked, in the section
    ``subject_kind`` names; ``check`` names what was checked (for
    example ``"content_hash"`` or ``"evidence_linkage"``);
    ``outcome`` is ``"passed"`` or ``"failed"``; ``verified_by``
    and ``verified_at`` are attribution (actor self-asserted, as
    everywhere in WORLD).

    A passed result proves only that the named check held over the
    record when it ran: a passed content-hash check proves the
    content matches the hash on file. It never proves a claim is
    factually true. Integrity verification and truth verification
    are different things, and this type records only the first.
    """

    subject_id: str
    check: str
    outcome: str
    id: str = ""
    subject_kind: str = "claim"
    detail: str = ""
    verified_by: str = ""
    verified_at: str = ""

    def __post_init__(self) -> None:
        _require_str_field(self.subject_id, "subject_id")
        _require_str_field(self.check, "check")
        if not self.check.strip():
            # An unnamed check is not a check: a later unnamed pass
            # cleared an unnamed failure in provenance, settling
            # support on a check nobody can name or rerun.
            raise ValueError("check must be a nonempty check name")
        if self.check != self.check.strip():
            # A padded check name is a different check identity: a
            # padded pass never cleared the failure it claimed to
            # re-verify.
            raise ValueError("check must not be whitespace-padded")
        _require_str_field(self.outcome, "outcome")
        if self.outcome not in VERIFICATION_OUTCOMES:
            raise ValueError(
                f"invalid verification outcome {self.outcome!r}: "
                f"use one of {', '.join(VERIFICATION_OUTCOMES)}"
            )
        _require_str_field(self.id, "id")
        _require_str_field(self.subject_kind, "subject_kind")
        if self.subject_kind not in VERIFICATION_SUBJECT_KINDS:
            raise ValueError(
                f"invalid verification subject kind {self.subject_kind!r}: "
                f"use one of {', '.join(VERIFICATION_SUBJECT_KINDS)}"
            )
        _require_str_field(self.detail, "detail")
        _require_str_field(self.verified_by, "verified_by")
        _require_str_field(self.verified_at, "verified_at")
        _parse_timestamp(self.verified_at, "verified_at")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VerificationResult:
        if not isinstance(data, dict):
            raise TypeError(
                f"verification result must be a dict, got {type(data).__name__}"
            )
        _check_record_keys(
            cls, data, "verification result", ("subject_id", "check", "outcome")
        )
        return cls(
            subject_id=data["subject_id"],
            check=data["check"],
            outcome=data["outcome"],
            id=data.get("id", ""),
            subject_kind=data.get("subject_kind", "claim"),
            detail=data.get("detail", ""),
            verified_by=data.get("verified_by", ""),
            verified_at=data.get("verified_at", ""),
        )


@dataclass
class AgentState:
    """Everything a successor agent needs to continue the work.

    All seven original sections are required for a faithful
    handoff; the round-trip test fails if any of them is lost or
    altered. The Prompt 9 sections (``sources``, ``claims``,
    ``artifacts``, ``verifications``) are additive: states saved
    before they existed load with them empty.
    """

    objective: str
    decisions: list[Decision] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    next_actions: list[str] = field(default_factory=list)
    assumptions: list[Assumption] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    claims: list[Claim] = field(default_factory=list)
    artifacts: list[Artifact] = field(default_factory=list)
    verifications: list[VerificationResult] = field(default_factory=list)

    def __post_init__(self) -> None:
        _require_str_field(self.objective, "objective")
        object.__setattr__(
            self, "decisions", _require_section(self.decisions, "decisions", Decision)
        )
        object.__setattr__(
            self, "evidence", _require_section(self.evidence, "evidence", Evidence)
        )
        object.__setattr__(
            self, "sources", _require_section(self.sources, "sources", Source)
        )
        object.__setattr__(
            self, "claims", _require_section(self.claims, "claims", Claim)
        )
        object.__setattr__(
            self, "artifacts", _require_section(self.artifacts, "artifacts", Artifact)
        )
        object.__setattr__(
            self,
            "verifications",
            _require_section(self.verifications, "verifications", VerificationResult),
        )
        object.__setattr__(
            self,
            "open_questions",
            _require_str_list(self.open_questions, "open_questions"),
        )
        object.__setattr__(
            self, "next_actions", _require_str_list(self.next_actions, "next_actions")
        )
        object.__setattr__(
            self,
            "assumptions",
            _require_section(self.assumptions, "assumptions", Assumption),
        )
        object.__setattr__(self, "tasks", _require_section(self.tasks, "tasks", Task))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentState:
        if not isinstance(data, dict):
            raise TypeError(f"handoff state must be a dict, got {type(data).__name__}")
        _check_record_keys(cls, data, "handoff state")
        try:
            objective = data["objective"]
        except KeyError:
            raise KeyError("handoff state is missing 'objective'") from None

        def section(name: str) -> list:
            value = data.get(name, [])
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
                raise TypeError(
                    f"{name} must be a list or tuple, got {type(value).__name__}"
                )
            return list(value)

        return cls(
            objective=objective,
            decisions=[Decision.from_dict(d) for d in section("decisions")],
            evidence=[Evidence.from_dict(e) for e in section("evidence")],
            open_questions=_require_str_list(
                data.get("open_questions", []), "open_questions"
            ),
            next_actions=_require_str_list(
                data.get("next_actions", []), "next_actions"
            ),
            assumptions=[Assumption.from_dict(a) for a in section("assumptions")],
            tasks=[Task.from_dict(t) for t in section("tasks")],
            sources=[Source.from_dict(s) for s in section("sources")],
            claims=[Claim.from_dict(c) for c in section("claims")],
            artifacts=[Artifact.from_dict(a) for a in section("artifacts")],
            verifications=[
                VerificationResult.from_dict(v) for v in section("verifications")
            ],
        )


def _require_roundtrip(state: AgentState) -> None:
    """Reject post-construction mutation that would not reload.

    Dataclass ``__post_init__`` checks run only at construction, so a
    caller could mutate ``claim.status`` to a bogus value, replace a
    section with ``None`` or a list of dicts, or turn ``evidence_ids``
    into a bare string, and the old referential checks either passed
    or crashed with a raw ``AttributeError``. ``save_state`` then
    committed a snapshot ``load_state`` rejects. The gate is a full
    roundtrip: section and entry types first (so ``to_dict`` cannot
    crash raw on a mutated section), then ``from_dict(to_dict(...))``
    must succeed, with any failure re-raised as a clean ``TypeError``
    or ``ValueError``. Extra attributes set after construction are
    rejected too: ``to_dict`` would silently drop them.
    """
    from dataclasses import fields as _fields

    _require_str_field(state.objective, "objective")
    sections = (
        ("decisions", state.decisions, Decision),
        ("evidence", state.evidence, Evidence),
        ("assumptions", state.assumptions, Assumption),
        ("tasks", state.tasks, Task),
        ("sources", state.sources, Source),
        ("claims", state.claims, Claim),
        ("artifacts", state.artifacts, Artifact),
        ("verifications", state.verifications, VerificationResult),
    )
    for name, value, item_type in sections:
        _require_section(value, name, item_type)
        allowed = {f.name for f in _fields(item_type)}
        for entry in value:
            extra = sorted(set(vars(entry)) - allowed)
            if extra:
                raise ValueError(
                    f"{name} entry has unknown fields {extra}: "
                    "they would be dropped on save"
                )
    _require_str_list(state.open_questions, "open_questions")
    _require_str_list(state.next_actions, "next_actions")
    state_extra = sorted(set(vars(state)) - {f.name for f in _fields(AgentState)})
    if state_extra:
        raise ValueError(
            f"handoff state has unknown fields {state_extra}: "
            "they would be dropped on save"
        )
    try:
        AgentState.from_dict(state.to_dict())
    except (ValueError, TypeError):
        raise
    except (AttributeError, KeyError, RecursionError) as exc:
        raise TypeError(
            f"state does not roundtrip through its stored form: {exc}"
        ) from None


def validate_state(state: AgentState) -> None:
    """Check the revision graph's referential integrity.

    Raises ValueError on the first violation found. The rules engage
    only when revision features are used (ids, supersession links,
    evidence links), so plain states without ids validate trivially:

    - non-empty ids are unique within decisions, evidence, assumptions;
    - a decision's ``supersedes`` target exists, and supersession
      chains have no cycles;
    - a decision marked ``"superseded"`` has exactly one successor
      (a ``"reversed"`` decision needs none: reversal is terminal,
      and a successor may still supersede it, as in Experiment #003
      task R2, where the remote-format decision supersedes the
      reversed in-person decision);
    - every ``evidence_ids`` entry resolves to an evidence id;
    - an assumption's ``validated_by`` resolves to an evidence id;
    - non-empty ids are unique within sources, claims, artifacts,
      and verifications; an evidence item's ``source_id`` resolves
      to a source; a claim's ``evidence_ids`` resolve, its
      ``supersedes`` target exists, supersession chains have no
      cycles, and a ``"superseded"`` claim has exactly one
      successor; a decision's ``claim_ids`` resolve to claims; an
      artifact's ``produced_by`` resolves to a task; a verification
      result's ``subject_id`` resolves in the section its
      ``subject_kind`` names;
    - non-empty task ids are unique; a task's ``parent_id`` resolves
      to a task in the same state, is not the task itself, and parent
      chains have no cycles; every ``depends_on`` entry resolves, is
      not the task itself, and the dependency graph has no cycles;
      parent and ``depends_on`` links together have no cycle either
      (a parent that depends on its own subtask deadlocks even though
      each link kind alone is acyclic);
      every ``serves`` entry resolves to a decision, assumption, or
      claim id, and unambiguously: a served id present in more than
      one of those sections is rejected, because the link cannot say
      which entity the task serves;
    - an evidence item's ``challenges`` target, when set, names a
      different existing evidence id;
    - a successor (``supersedes`` set) carries its own id, so the
      superseded entity's successor is addressable;
    - an accepted decision successor requires its predecessor to be
      ``"superseded"`` or ``"reversed"``, and a live (asserted or
      contested) claim successor requires its predecessor to be
      ``"superseded"`` or ``"retracted"``: one chain never carries
      two live revisions (a proposed decision successor is a draft
      and leaves its predecessor live until acceptance);
    - a claim marked ``"verified"`` is ``"asserted"``, cites at
      least one supports-stance evidence item, and none of its
      cited support is directly challenged (a contradicts item
      naming it in ``challenges``) or carries an outstanding
      failed verification: a verified retracted, contested,
      unsupported, challenged, or check-failed claim is a
      contradiction on the record, matching provenance and
      freshness, where such support never reads as settled. (A
      contradicting item cited alongside support, with no
      ``challenges`` target, does not by itself invalidate the
      mark; a later pass on the same check clears a failure.)
      A failed check on the claim itself or on its support's
      source invalidates the mark the same way, and an assumption
      marked ``"validated"`` likewise may not rest on directly
      challenged or check-failed evidence (or its source).

    - no link list (``evidence_ids``, ``claim_ids``,
      ``depends_on``, ``serves``) carries a duplicate entry, and no
      string anywhere in the state carries a lone surrogate.

    Before all of these, the state must roundtrip through its stored
    form (see :func:`_require_roundtrip`), so post-construction
    mutation cannot commit a snapshot that would not reload.
    """
    if not isinstance(state, AgentState):
        raise TypeError(f"state must be an AgentState, got {type(state).__name__}")
    _require_roundtrip(state)

    # Lone surrogates anywhere in state strings: they cannot be
    # stored or rendered, and used to pass validation only to fail
    # later at the ledger write naming the wrong field.
    def _check_surrogates(value: Any, path: str) -> None:
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(f"{path} must not contain lone surrogates") from None
        elif isinstance(value, dict):
            for key, item in value.items():
                _check_surrogates(item, f"{path}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                _check_surrogates(item, f"{path}[{index}]")

    _check_surrogates(state.to_dict(), "state")
    if not state.objective.strip("\u2800\u3164\uffa0 \t\r\n"):
        raise ValueError("objective must not be blank")
    # Duplicate link entries inflate every count over the link
    # list and read as two independent links where one was meant.
    for owner, links in (
        *(
            (f"decision {d.id or d.text!r} evidence_ids", d.evidence_ids)
            for d in state.decisions
        ),
        *(
            (f"decision {d.id or d.text!r} claim_ids", d.claim_ids)
            for d in state.decisions
        ),
        *(
            (f"claim {c.id or c.text!r} evidence_ids", c.evidence_ids)
            for c in state.claims
        ),
        *((f"task {t.id or t.title!r} depends_on", t.depends_on) for t in state.tasks),
        *((f"task {t.id or t.title!r} serves", t.serves) for t in state.tasks),
    ):
        seen_links: set[str] = set()
        for link in links:
            if link in seen_links:
                raise ValueError(f"{owner} carries duplicate link {link!r}")
            seen_links.add(link)
    # Padded ids (" e1 ") are a second identity that bypasses every
    # duplicate-id guard below while reading as the same id; reject
    # them in every section rather than canonicalizing silently.
    for section, items in (
        ("decision", state.decisions),
        ("evidence", state.evidence),
        ("assumption", state.assumptions),
        ("source", state.sources),
        ("claim", state.claims),
        ("artifact", state.artifacts),
        ("verification", state.verifications),
        ("task", state.tasks),
    ):
        for entity in items:
            item_id = getattr(entity, "id", "")
            if item_id and item_id != item_id.strip():
                raise ValueError(
                    f"{section} id {item_id!r} has surrounding "
                    "whitespace"
                )
            if item_id and (
                unicodedata.normalize("NFC", item_id) != item_id
                or any(
                    unicodedata.category(ch) in ("Cf", "Cc")
                    for ch in item_id
                )
            ):
                # Cf/decomposed variants are the same second
                # identity as padding: they read as the plain id
                # while bypassing duplicate-id guards.
                raise ValueError(
                    f"{section} id {item_id!r} is not in canonical "
                    "form (format/control characters or non-NFC)"
                )
    decision_ids: set[str] = set()
    for d in state.decisions:
        if d.id:
            if d.id in decision_ids:
                raise ValueError(f"duplicate decision id {d.id!r}")
            decision_ids.add(d.id)
    evidence_ids: set[str] = set()
    for e in state.evidence:
        if e.id:
            if e.id in evidence_ids:
                raise ValueError(f"duplicate evidence id {e.id!r}")
            evidence_ids.add(e.id)
    assumption_ids: set[str] = set()
    for a in state.assumptions:
        if a.id:
            if a.id in assumption_ids:
                raise ValueError(f"duplicate assumption id {a.id!r}")
            assumption_ids.add(a.id)
    source_ids: set[str] = set()
    for s in state.sources:
        if s.id:
            if s.id in source_ids:
                raise ValueError(f"duplicate source id {s.id!r}")
            source_ids.add(s.id)
    claim_ids: set[str] = set()
    for c in state.claims:
        if c.id:
            if c.id in claim_ids:
                raise ValueError(f"duplicate claim id {c.id!r}")
            claim_ids.add(c.id)
    artifact_ids: set[str] = set()
    for art in state.artifacts:
        if art.id:
            if art.id in artifact_ids:
                raise ValueError(f"duplicate artifact id {art.id!r}")
            artifact_ids.add(art.id)
    verification_ids: set[str] = set()
    for v in state.verifications:
        if v.id:
            if v.id in verification_ids:
                raise ValueError(f"duplicate verification id {v.id!r}")
            verification_ids.add(v.id)

    by_id = {d.id: d for d in state.decisions if d.id}
    successors: dict[str, list[str]] = {}
    for d in state.decisions:
        for eid in d.evidence_ids:
            if eid not in evidence_ids:
                raise ValueError(
                    f"decision {d.id or d.text!r} references unknown "
                    f"evidence id {eid!r}"
                )
        for cid in d.claim_ids:
            if cid not in claim_ids:
                raise ValueError(
                    f"decision {d.id or d.text!r} references unknown claim id {cid!r}"
                )
        if d.supersedes is not None:
            if not d.id:
                raise ValueError(
                    f"decision {d.text!r} supersedes {d.supersedes!r} but has "
                    "no id: a successor must be addressable"
                )
            if d.supersedes == d.id and d.id:
                raise ValueError(f"decision {d.id!r} supersedes itself")
            target = by_id.get(d.supersedes)
            if target is None:
                raise ValueError(
                    f"decision {d.id or d.text!r} supersedes unknown "
                    f"decision id {d.supersedes!r}"
                )
            successors.setdefault(d.supersedes, []).append(d.id)
    for d in state.decisions:
        if d.status == "superseded":
            found = successors.get(d.id, [])
            if len(found) != 1:
                raise ValueError(
                    f"decision {d.id!r} is marked 'superseded' but has "
                    f"{len(found)} successors; exactly one decision must "
                    "supersede it (or mark it 'reversed' instead)"
                )
    for predecessor_id, found in successors.items():
        if len(found) > 1:
            raise ValueError(
                f"decision {predecessor_id!r} has {len(found)} successors "
                f"{found}: supersession is a chain, not a branch, so the "
                "current revision stays unambiguous"
            )
    # Supersession cycles would make "current version" undefined.
    for d in state.decisions:
        seen: set[str] = set()
        cur = d.supersedes
        while cur is not None:
            if cur in seen:
                raise ValueError(f"supersession cycle through decision id {cur!r}")
            seen.add(cur)
            nxt = by_id.get(cur)
            cur = nxt.supersedes if nxt is not None else None
    for d in state.decisions:
        if d.status == "accepted" and d.supersedes is not None:
            # Walk the whole chain: a superseded intermediate must
            # not hide a still-accepted ancestor, or the chain
            # carries two live revisions.
            ancestor_id: str | None = d.supersedes
            while ancestor_id is not None:
                ancestor = by_id[ancestor_id]
                if ancestor.status in ("proposed", "accepted"):
                    raise ValueError(
                        f"decision {d.id!r} is accepted and supersedes "
                        f"{ancestor_id!r} through its chain, which is still "
                        f"{ancestor.status!r}: retire the predecessor "
                        "('superseded' or 'reversed') so the chain has "
                        "one live revision"
                    )
                ancestor_id = ancestor.supersedes
    evidence_stance = {e.id: e.stance for e in state.evidence if e.id}
    for a in state.assumptions:
        if a.validated_by is not None and a.validated_by not in evidence_ids:
            raise ValueError(
                f"assumption {a.id or a.text!r} validated_by unknown "
                f"evidence id {a.validated_by!r}"
            )
        if a.status == "validated":
            if not a.validated_by:
                raise ValueError(
                    f"assumption {a.id or a.text!r} is marked validated "
                    "but names no validating evidence"
                )
            if evidence_stance.get(a.validated_by) != "supports":
                raise ValueError(
                    f"assumption {a.id or a.text!r} is marked validated "
                    f"by {a.validated_by!r}, whose stance is "
                    f"{evidence_stance.get(a.validated_by)!r}, not supports"
                )
    for e in state.evidence:
        if e.source_id is not None and e.source_id not in source_ids:
            raise ValueError(
                f"evidence {e.id or e.claim!r} references unknown "
                f"source id {e.source_id!r}"
            )
        if e.challenges is not None:
            if not e.id:
                raise ValueError(
                    f"evidence {e.claim!r} challenges {e.challenges!r} "
                    "but has no id: an anonymous challenger cannot be "
                    "cited, impacted, or audited"
                )
            if not e.challenges:
                raise ValueError(f"evidence {e.id or e.claim!r} challenges an empty id")
            if e.id and e.challenges == e.id:
                raise ValueError(f"evidence {e.id!r} challenges itself")
            if e.challenges not in evidence_ids:
                raise ValueError(
                    f"evidence {e.id or e.claim!r} challenges unknown "
                    f"evidence id {e.challenges!r}"
                )
    claims_by_id = {c.id: c for c in state.claims if c.id}
    claim_successors: dict[str, list[str]] = {}
    for c in state.claims:
        for eid in c.evidence_ids:
            if eid not in evidence_ids:
                raise ValueError(
                    f"claim {c.id or c.text!r} references unknown evidence id {eid!r}"
                )
        if c.supersedes is not None:
            if not c.id:
                raise ValueError(
                    f"claim {c.text!r} supersedes {c.supersedes!r} but has "
                    "no id: a successor must be addressable"
                )
            if c.supersedes == c.id and c.id:
                raise ValueError(f"claim {c.id!r} supersedes itself")
            if c.supersedes not in claims_by_id:
                raise ValueError(
                    f"claim {c.id or c.text!r} supersedes unknown "
                    f"claim id {c.supersedes!r}"
                )
            claim_successors.setdefault(c.supersedes, []).append(c.id)
    for c in state.claims:
        if c.status == "superseded":
            found = claim_successors.get(c.id, [])
            if len(found) != 1:
                raise ValueError(
                    f"claim {c.id!r} is marked 'superseded' but has "
                    f"{len(found)} successors; exactly one claim must "
                    "supersede it (or mark it 'retracted' instead)"
                )
    for predecessor_id, found in claim_successors.items():
        if len(found) > 1:
            raise ValueError(
                f"claim {predecessor_id!r} has {len(found)} successors "
                f"{found}: supersession is a chain, not a branch"
            )
    for c in state.claims:
        seen_claims: set[str] = set()
        cur_claim = c.supersedes
        while cur_claim is not None:
            if cur_claim in seen_claims:
                raise ValueError(
                    f"claim supersession cycle through claim id {cur_claim!r}"
                )
            seen_claims.add(cur_claim)
            nxt_claim = claims_by_id.get(cur_claim)
            cur_claim = nxt_claim.supersedes if nxt_claim is not None else None

    for c in state.claims:
        if c.status in ("asserted", "contested") and c.supersedes is not None:
            ancestor_id = c.supersedes
            while ancestor_id is not None:
                claim_ancestor = claims_by_id[ancestor_id]
                if claim_ancestor.status in ("asserted", "contested"):
                    raise ValueError(
                        f"claim {c.id!r} is {c.status!r} and supersedes "
                        f"{ancestor_id!r} through its chain, which is still "
                        f"{claim_ancestor.status!r}: retire the predecessor "
                        "('superseded' or 'retracted') so the chain has "
                        "one live revision"
                    )
                ancestor_id = claim_ancestor.supersedes

    evidence_by_id = {e.id: e for e in state.evidence if e.id}
    # Direct challenge targets and outstanding failed checks, the
    # same two unsettled-support signals provenance and freshness
    # use: a later pass on the same subject and check clears the
    # failure, a pass on a different check does not.
    challenged_targets = {
        e.challenges
        for e in state.evidence
        if e.challenges and e.stance == "contradicts"
    }
    outstanding_failures: set[tuple[str, str, str]] = set()
    for v in state.verifications:
        if not v.subject_id:
            continue
        key = (v.subject_kind, v.subject_id, v.check)
        if v.outcome == "failed":
            outstanding_failures.add(key)
        elif v.outcome == "passed":
            outstanding_failures.discard(key)
    failed_subjects = {
        (kind, subject_id) for kind, subject_id, _check in outstanding_failures
    }
    failed_evidence = {
        subject_id for kind, subject_id in failed_subjects if kind == "evidence"
    }

    def _basis_failed(evidence_ids: list[str]) -> list[str]:
        return [
            eid
            for eid in evidence_ids
            if eid in failed_evidence
            or (
                (item := evidence_by_id.get(eid)) is not None
                and item.source_id is not None
                and ("source", item.source_id) in failed_subjects
            )
        ]

    for a in state.assumptions:
        if a.status != "validated" or not a.validated_by:
            continue
        if a.validated_by in challenged_targets:
            raise ValueError(
                f"assumption {a.id or a.text!r} is marked validated "
                f"by {a.validated_by!r}, which is directly challenged: "
                "challenged evidence never reads as validation"
            )
        if _basis_failed([a.validated_by]):
            raise ValueError(
                f"assumption {a.id or a.text!r} is marked validated "
                f"by {a.validated_by!r}, which has an outstanding "
                "failed verification"
            )
    for c in state.claims:
        if c.verification != "verified":
            continue
        if c.status != "asserted":
            raise ValueError(
                f"claim {c.id or c.text!r} is marked verified but its "
                f"status is {c.status!r}: only an asserted claim can "
                "read as verified"
            )
        supporting = [
            eid
            for eid in c.evidence_ids
            if (item := evidence_by_id.get(eid)) is not None
            and item.stance == "supports"
        ]
        if not supporting:
            raise ValueError(
                f"claim {c.id or c.text!r} is marked verified but cites "
                "no supporting evidence"
            )
        challenged = [eid for eid in supporting if eid in challenged_targets]
        if challenged:
            raise ValueError(
                f"claim {c.id or c.text!r} is marked verified but its "
                f"cited support {challenged} is directly challenged: "
                "challenged support never reads as verified"
            )
        failed = _basis_failed(supporting)
        if failed:
            raise ValueError(
                f"claim {c.id or c.text!r} is marked verified but its "
                f"cited support {failed} has an outstanding failed "
                "verification"
            )
        if c.id and ("claim", c.id) in failed_subjects:
            raise ValueError(
                f"claim {c.id or c.text!r} is marked verified but has "
                "an outstanding failed verification on the claim itself"
            )

    subject_sections = {
        "claim": claim_ids,
        "evidence": evidence_ids,
        "source": source_ids,
        "artifact": artifact_ids,
        "decision": decision_ids,
    }
    for v in state.verifications:
        if v.subject_id not in subject_sections[v.subject_kind]:
            raise ValueError(
                f"verification {v.id or v.check!r} names unknown "
                f"{v.subject_kind} id {v.subject_id!r} as its subject"
            )

    task_ids: set[str] = set()
    for t in state.tasks:
        if t.id:
            if t.id in task_ids:
                raise ValueError(f"duplicate task id {t.id!r}")
            task_ids.add(t.id)
    by_task_id = {t.id: t for t in state.tasks if t.id}
    for art in state.artifacts:
        if art.produced_by is not None and art.produced_by not in task_ids:
            raise ValueError(
                f"artifact {art.id or art.location!r} produced_by unknown "
                f"task id {art.produced_by!r}"
            )
    servable_ids = decision_ids | assumption_ids | claim_ids
    for t in state.tasks:
        for served_id in t.serves:
            holders = [
                name
                for name, ids in (
                    ("decisions", decision_ids),
                    ("assumptions", assumption_ids),
                    ("claims", claim_ids),
                )
                if served_id in ids
            ]
            if len(holders) > 1:
                raise ValueError(
                    f"task {t.id or t.title!r} serves ambiguous id "
                    f"{served_id!r}: it exists in {' and '.join(holders)}, "
                    "so the link cannot say which entity it serves"
                )
            if served_id not in servable_ids:
                raise ValueError(
                    f"task {t.id or t.title!r} serves unknown decision "
                    f"or assumption id {served_id!r}"
                )
        if t.parent_id is not None:
            if t.id and t.parent_id == t.id:
                raise ValueError(f"task {t.id!r} cannot be its own parent")
            if t.parent_id not in task_ids:
                raise ValueError(
                    f"task {t.id or t.title!r} has unknown parent "
                    f"task id {t.parent_id!r}"
                )
        for dep in t.depends_on:
            if t.id and dep == t.id:
                raise ValueError(f"task {t.id!r} cannot depend on itself")
            if dep not in task_ids:
                raise ValueError(
                    f"task {t.id or t.title!r} depends on unknown task id {dep!r}"
                )
    # Parent cycles would make the subtask tree undefined.
    for t in state.tasks:
        t_seen: set[str] = set()
        t_cur = t.parent_id
        while t_cur is not None:
            if t_cur in t_seen:
                raise ValueError(f"task parent cycle through task id {t_cur!r}")
            t_seen.add(t_cur)
            t_nxt = by_task_id.get(t_cur)
            t_cur = t_nxt.parent_id if t_nxt is not None else None
    # Dependency cycles would leave every task in the cycle blocked.
    for t in state.tasks:
        d_seen: set[str] = set()
        d_stack = list(t.depends_on)
        while d_stack:
            d_cur = d_stack.pop()
            if t.id and d_cur == t.id:
                raise ValueError(f"task dependency cycle through task id {d_cur!r}")
            if d_cur in d_seen:
                continue
            d_seen.add(d_cur)
            d_nxt = by_task_id.get(d_cur)
            if d_nxt is not None:
                d_stack.extend(d_nxt.depends_on)
    # Combined parent and dependency cycle: each graph alone can be
    # acyclic while together they deadlock (a parent task that
    # depends on its own subtask can never start or finish).
    for t in state.tasks:
        if not t.id:
            continue
        c_seen: set[str] = set()
        c_stack = list(t.depends_on) + ([t.parent_id] if t.parent_id else [])
        while c_stack:
            c_cur = c_stack.pop()
            if c_cur == t.id:
                raise ValueError(
                    f"task parent and dependency cycle through task id {c_cur!r}"
                )
            if c_cur in c_seen:
                continue
            c_seen.add(c_cur)
            c_nxt = by_task_id.get(c_cur)
            if c_nxt is not None:
                c_stack.extend(c_nxt.depends_on)
                if c_nxt.parent_id:
                    c_stack.append(c_nxt.parent_id)


def _coerce_world(world: World | str, *, must_exist: bool = False) -> World:
    if isinstance(world, World):
        return world
    if must_exist and isinstance(world, str) and _NAME_RE.fullmatch(world):
        # A by-name read must not create the world it was asked to
        # read: load_state("typo") created typo.db and polluted
        # listings, the bug CLI read commands already fixed.
        base = Path(
            os.environ.get(_DIR_ENV_VAR, str(Path.home() / _DEFAULT_DIRNAME))
        ).expanduser()
        if not (base / f"{world}.db").is_file():
            raise KeyError(f"world {world!r} has no saved handoff state")
    return World(world)


def _require_actor(actor: Any) -> str:
    """Actor label for a handoff save: named, blank-free, NUL-free.

    An empty, blank, or NUL actor committed as-is, so history
    attributed the save to nobody (or to a label no reader can
    display or match).
    """
    if not isinstance(actor, str):
        raise TypeError(f"actor must be a string, got {type(actor).__name__}")
    if not actor.strip():
        raise ValueError("actor must be nonempty and non-blank")
    if "\x00" in actor:
        raise ValueError("actor must not contain NUL")
    try:
        actor.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("actor must not contain lone surrogates") from None
    return actor


def save_state(
    world: World | str,
    state: AgentState,
    *,
    actor: str = "agent",
    note: str = "handoff save",
    expected_version: int | None = None,
    idempotency_key: str | None = None,
) -> int:
    """Write the agent's work state into WORLD.

    The state is stored under the reserved ``"handoff"`` key; any other
    keys already in the document are preserved. Every save is a judged,
    hash-chained version like any other update.

    The revision graph is validated first (see :func:`validate_state`);
    a malformed graph raises ValueError before anything is proposed,
    so it never becomes a committed snapshot.

    Returns the committed version number.
    """
    _require_actor(actor)
    validate_state(state)
    # Note/expected_version/idempotency_key validated before the
    # world is coerced, so a refused save by name creates no DB.
    _validate_write_metadata(
        actor=actor, note=note,
        expected_version=expected_version,
        idempotency_key=idempotency_key,
    )
    w = _coerce_world(world)
    if expected_version is not None:
        # Caller pinned the version: one attempt, conflict is theirs
        # to see.
        doc = dict(w.state())
        doc[HANDOFF_KEY] = state.to_dict()
        return w.update(
            doc,
            actor=actor,
            note=note,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
        )
    # Default path: read-modify-write with OCC retry, like the
    # adapters' section mutation. A plain read then unconditional
    # update clobbered any other document key a concurrent writer
    # committed in between, silently.
    last_error: ConflictError | None = None
    for _ in range(8):
        doc, version = w.read()
        doc = dict(doc)
        doc[HANDOFF_KEY] = state.to_dict()
        try:
            return w.update(
                doc,
                actor=actor,
                note=note,
                expected_version=version,
                idempotency_key=idempotency_key,
            )
        except IdempotencyConflictError:
            # Retrying under the same key can never succeed.
            raise
        except ConflictError as exc:
            last_error = exc
            continue
    raise ConflictError(
        "handoff save stayed contended after 8 attempts"
    ) from last_error


def load_state(
    world: World | str,
    *,
    version: int | None = None,
    checkpoint: str | None = None,
) -> AgentState:
    """Load the canonical handoff state a successor agent continues from.

    Accepts a world name, so a fresh agent needs no prior handle:
    ``load_state("research-acme")``. Pass ``version=`` or ``checkpoint=``
    to load a historical handoff instead of the latest.

    Raises KeyError if no handoff state was ever saved.
    """
    w = _coerce_world(world, must_exist=True)
    doc = w.state(version=version, checkpoint=checkpoint)
    try:
        raw = doc[HANDOFF_KEY]
    except KeyError:
        raise KeyError(f"world {w.name!r} has no saved handoff state") from None
    return AgentState.from_dict(raw)


def _require_str_list_fields(state: AgentState) -> None:
    """Reject post-construction mutation of string-list fields.

    Dataclass checks run only at construction, so a caller can set
    ``open_questions = "abc"`` or ``task.depends_on = "t1"`` after
    the fact and ``list(...)`` / ``set.update(...)`` then char-splits
    the bare string into fabricated one-character entries instead of
    failing. The reading views (projection, packet) check every
    string-list field they consume before touching it.
    """
    _require_str_list(state.open_questions, "open_questions")
    _require_str_list(state.next_actions, "next_actions")
    for i, d in enumerate(_require_section(state.decisions, "decisions", Decision)):
        _require_str_list(d.evidence_ids, f"decisions[{i}].evidence_ids")
        _require_str_list(d.claim_ids, f"decisions[{i}].claim_ids")
    for i, c in enumerate(_require_section(state.claims, "claims", Claim)):
        _require_str_list(c.evidence_ids, f"claims[{i}].evidence_ids")
    for i, t in enumerate(_require_section(state.tasks, "tasks", Task)):
        _require_str_list(t.depends_on, f"tasks[{i}].depends_on")
        _require_str_list(t.serves, f"tasks[{i}].serves")


_DEFAULT_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x2060, 0x2064),
    (0x206A, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D182),
    (0xE0001, 0xE0001),
    (0xE0020, 0xE007F),
    (0xE0100, 0xE01EF),
)


def _is_default_ignorable(code: int) -> bool:
    return any(low <= code <= high for low, high in _DEFAULT_IGNORABLE_RANGES)


def _one_line(text: str, limit: int = 100) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def project_state(state: AgentState) -> AgentState:
    """Project a full handoff state into a continuation-ready view.

    Pure function; the input is not mutated. Experiment #003 measured
    full state bundles at 2.7x to 3.3x the words of summaries for
    preservation that was equal on most metrics; this projection is
    the opt-in smaller bundle. The rules are fixed and conservative:

    - decisions marked ``"accepted"`` or ``"proposed"`` are kept in
      full; ``"superseded"`` and ``"reversed"`` decisions are reduced
      to compact entries that keep ``id``, ``status``, the
      ``supersedes`` link, the ``claim_ids`` link, and a one-line
      text (rationale and direct evidence links are dropped from the
      compact entry; claim evidence still passes through the claims);
    - assumptions marked ``"active"``, ``"validated"``, or ``"stale"``
      are kept in full; ``"invalidated"`` assumptions are compacted
      the same way, and their ``validated_by`` link is pruned to None
      when the validating evidence is not kept, rather than pointing
      at an item the projection dropped;
    - evidence is kept when an included full decision references it
      in ``evidence_ids``, when an included full assumption names it
      in ``validated_by``, when any claim cites it (claims pass
      through in full, so dropping their evidence would manufacture
      a dangling citation and a false missing-evidence alarm), or
      when it has no id (anonymous evidence cannot be
      reference-counted, so it is never silently dropped);
    - tasks marked ``"done"`` or ``"dropped"`` are compacted the
      same way (one-line title; ``id``, ``status``, ``owner``,
      ``parent_id``, ``depends_on``, and ``serves`` are kept); all
      other tasks are kept in full;
    - verifications pass through except those whose subject is an
      evidence item the projection dropped, and a kept evidence
      item's ``challenges`` link is pruned when its target was
      dropped: no projected link points at a dropped item;
    - ``objective``, ``open_questions``, and ``next_actions`` pass
      through unchanged.

    A superseded or invalidated item therefore never appears as
    current guidance: it is present only as a compact, explicitly
    status-marked entry. The projection is a reading view, not a
    state to save back (compacted entries intentionally fail
    :func:`validate_state`'s evidence-link rule).
    """
    if not isinstance(state, AgentState):
        raise TypeError(f"state must be an AgentState, got {type(state).__name__}")
    _require_str_list_fields(state)
    _require_no_surrogates(state.to_dict(), "state")
    from copy import deepcopy

    decisions: list[Decision] = []
    referenced: set[str] = set()
    for d in state.decisions:
        if d.status in ("accepted", "proposed"):
            decisions.append(deepcopy(d))
            referenced.update(d.evidence_ids)
        else:
            decisions.append(
                Decision(
                    text=_one_line(d.text),
                    id=d.id,
                    status=d.status,
                    supersedes=d.supersedes,
                    claim_ids=list(d.claim_ids),
                )
            )
    assumptions: list[Assumption] = []
    for a in state.assumptions:
        if a.status == "invalidated":
            assumptions.append(
                Assumption(
                    text=_one_line(a.text),
                    id=a.id,
                    confidence=a.confidence,
                    status=a.status,
                    validated_by=a.validated_by,
                )
            )
        else:
            assumptions.append(deepcopy(a))
            if a.validated_by:
                referenced.add(a.validated_by)
    for c in state.claims:
        referenced.update(c.evidence_ids)
    # Challenge closure: a challenger of kept evidence is kept, and
    # so is the target of a kept challenger, transitively. Without
    # this a direct challenge cited by no claim was dropped and the
    # contradicted support read as settled to the successor.
    changed = True
    while changed:
        changed = False
        for e in state.evidence:
            if e.challenges is None:
                continue
            if not e.id:
                # Anonymous evidence is always kept, so its
                # challenge target must be kept too: dropping the
                # target pruned the challenges link and the
                # contradicted support read as settled (or vanished
                # while its challenger stayed, targetless).
                if e.challenges not in referenced:
                    referenced.add(e.challenges)
                    changed = True
                continue
            if e.challenges in referenced and e.id not in referenced:
                referenced.add(e.id)
                changed = True
            if e.id in referenced and e.challenges not in referenced:
                referenced.add(e.challenges)
                changed = True
    evidence = [deepcopy(e) for e in state.evidence if not e.id or e.id in referenced]
    kept_evidence_ids = {e.id for e in evidence if e.id}
    for item in evidence:
        if item.challenges is not None and item.challenges not in kept_evidence_ids:
            item.challenges = None
    for assumption in assumptions:
        if (
            assumption.validated_by is not None
            and assumption.validated_by not in kept_evidence_ids
        ):
            assumption.validated_by = None
    tasks: list[Task] = []
    for t in state.tasks:
        if t.status in ("done", "dropped"):
            tasks.append(
                Task(
                    title=_one_line(t.title),
                    id=t.id,
                    status=t.status,
                    owner=t.owner,
                    parent_id=t.parent_id,
                    depends_on=list(t.depends_on),
                    serves=list(t.serves),
                )
            )
        else:
            tasks.append(deepcopy(t))
    return AgentState(
        objective=state.objective,
        decisions=decisions,
        evidence=evidence,
        open_questions=list(state.open_questions),
        next_actions=list(state.next_actions),
        assumptions=assumptions,
        tasks=tasks,
        sources=[deepcopy(s) for s in state.sources],
        claims=[deepcopy(c) for c in state.claims],
        artifacts=[deepcopy(a) for a in state.artifacts],
        verifications=[
            deepcopy(v)
            for v in state.verifications
            if v.subject_kind != "evidence" or v.subject_id in kept_evidence_ids
        ],
    )


def revision_chain(world: World | str, decision_id: str) -> list[dict[str, Any]]:
    """Derive one decision's revision history from committed snapshots.

    Walks committed versions oldest to newest (REJECTED rows are
    skipped: they never entered the timeline), extracts the decision
    with ``decision_id`` from each snapshot's handoff section, and
    emits one entry per snapshot where the decision's text, status,
    rationale, supersession link, evidence links, or claim links
    changed. The first entry is the decision's first appearance.
    Each entry carries ``seq``, ``timestamp``, ``actor``, ``note``,
    ``status``, ``text``, ``rationale``, ``supersedes``,
    ``evidence_ids``, and ``claim_ids``: enough to
    answer what the original decision was, what changed, who changed
    it (actor is self-asserted, as everywhere in WORLD), why, on what
    evidence, and which entry is authoritative now (the last one, in
    the latest committed snapshot).

    Removal is visible, never silent: the first snapshot after an
    appearance that lacks the decision emits one entry with status
    ``"removed"`` (carrying the last recorded text), and a later
    reappearance emits a fresh entry even when its content is
    identical to the pre-removal revision. Snapshots with no
    handoff section at all are not removals; they carry no handoff
    timeline. An empty ``decision_id`` raises KeyError: it would
    otherwise match an anonymous decision.

    Raises KeyError if no committed snapshot contains the decision.
    A snapshot whose handoff section or decisions are malformed
    raises TypeError naming the version: coercing a numeric text
    or a string of evidence ids into a plausible revision would
    fabricate history.
    """
    if not isinstance(decision_id, str):
        raise TypeError(
            f"decision_id must be a string, got {type(decision_id).__name__}"
        )
    if not decision_id:
        raise KeyError("no decision with an empty id has a revision chain")
    w = _coerce_world(world, must_exist=True)
    entries: list[dict[str, Any]] = []
    last_key: tuple[Any, ...] | None = None
    last_entry: dict[str, Any] | None = None
    present = False
    for row in w.history():
        if row["status"] != "COMMITTED":
            continue
        doc = w.state(version=int(row["seq"]))
        if HANDOFF_KEY not in doc:
            continue
        raw = doc[HANDOFF_KEY]
        if not isinstance(raw, dict):
            raise TypeError(
                f"malformed handoff section at version {row['seq']}: "
                f"must be a dict, got {type(raw).__name__}"
            )
        raw_decisions = raw.get("decisions", [])
        if not isinstance(raw_decisions, list):
            raise TypeError(
                f"malformed decisions section at version {row['seq']}: "
                f"must be a list, got {type(raw_decisions).__name__}"
            )
        match: dict[str, Any] | None = None
        for d in raw_decisions:
            if not isinstance(d, dict):
                raise TypeError(
                    f"malformed decisions entry at version {row['seq']}: "
                    f"must be a dict, got {type(d).__name__}"
                )
            if d.get("id") == decision_id:
                if match is not None:
                    raise ValueError(
                        f"malformed decisions at version {row['seq']}: "
                        f"duplicate decision id {decision_id!r}"
                    )
                match = d
        if match is None:
            if present and last_entry is not None:
                entries.append(
                    {
                        "seq": int(row["seq"]),
                        "timestamp": row["timestamp"],
                        "actor": row["actor"],
                        "note": row["note"],
                        "status": "removed",
                        "text": last_entry["text"],
                        "rationale": last_entry["rationale"],
                        "supersedes": None,
                        "evidence_ids": [],
                        "claim_ids": [],
                    }
                )
                present = False
                last_key = None
            continue
        present = True
        # Full record validation, not field-by-field defaults: a
        # missing text used to fabricate "", a bogus status was
        # served as-is, and an unknown key (evidence_id for
        # evidence_ids) was silently dropped. Decision.from_dict
        # already rejects all three.
        try:
            decision = Decision.from_dict(match)
        except (TypeError, ValueError) as exc:
            raise type(exc)(
                f"malformed decision {decision_id!r} at version {row['seq']}: {exc}"
            ) from None
        entry = {
            "seq": int(row["seq"]),
            "timestamp": row["timestamp"],
            "actor": row["actor"],
            "note": row["note"],
            "status": decision.status,
            "text": decision.text,
            "rationale": decision.rationale,
            "supersedes": decision.supersedes,
            "evidence_ids": list(decision.evidence_ids),
            "claim_ids": list(decision.claim_ids),
        }
        key = (
            entry["status"],
            entry["text"],
            entry["rationale"],
            entry["supersedes"],
            tuple(entry["evidence_ids"]),
            tuple(entry["claim_ids"]),
        )
        if key != last_key:
            entries.append(entry)
            last_key = key
            last_entry = entry
    if not entries:
        raise KeyError(f"no decision with id {decision_id!r} in world {w.name!r}")
    return entries


def _require_json_transaction(record: dict[str, Any]) -> None:
    """Reject a transaction record that is not strict JSON.

    The packet is plain JSON: a set payload used to pass into it,
    breaking ``json.dumps(packet)`` for the successor and rendering
    nondeterministically (set order) in the text view, and a deeply
    nested payload crashed the copy with a raw RecursionError.
    Iterative walk (no recursion to trip), then an encoder pass as
    the depth backstop. Tuples, non-string keys, and non-finite
    floats are rejected rather than silently coerced by the
    encoder, matching the ledger write path.
    """
    ancestors: set[int] = set()
    stack: list[tuple[Any, bool, int]] = [(record, False, 0)]
    while stack:
        node, exiting, depth = stack.pop()
        if isinstance(node, (dict, list)):
            if exiting:
                ancestors.discard(id(node))
                continue
            if id(node) in ancestors:
                raise ValueError("transaction record must be strict JSON: cyclic value")
            # Explicit cap, not just the encoder backstop below:
            # encoder depth limits differ per interpreter, and a
            # packet one interpreter builds must parse on another.
            # 200 is far under every supported limit.
            if depth > 200:
                raise ValueError(
                    "transaction record must be strict JSON: nested "
                    "too deeply to serialize"
                )
            ancestors.add(id(node))
            stack.append((node, True, depth))
            if isinstance(node, dict):
                for key, value in node.items():
                    if not isinstance(key, str):
                        raise TypeError(
                            "transaction record must be strict JSON: "
                            f"keys must be strings, got {type(key).__name__}"
                        )
                    stack.append((value, False, depth + 1))
            else:
                stack.extend((item, False, depth + 1) for item in node)
        elif isinstance(node, str):
            try:
                node.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(
                    "transaction record must be strict JSON: "
                    "string carries a lone surrogate"
                ) from None
        elif node is None or isinstance(node, (bool, int)):
            continue
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise ValueError(
                    "transaction record must be strict JSON: non-finite number"
                )
        else:
            raise TypeError(
                "transaction record must be strict JSON: values must "
                "be JSON types (object, array, string, number, bool, "
                f"null), got {type(node).__name__}"
            )
    try:
        json.dumps(record, sort_keys=True, allow_nan=False)
    except RecursionError:
        raise ValueError(
            "transaction record must be strict JSON: nested too deeply to serialize"
        ) from None


def packet_from_state(
    state: AgentState,
    *,
    state_version: int,
    world_name: str = "",
    rejected: list[dict[str, Any]] | None = None,
    transactions: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
    projected: bool = False,
    projection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the provider-neutral continuation packet for a handoff state.

    Pure function; the input is not mutated. The packet carries the
    eleven fields Prompt 4 names a successor agent needs:
    objective, completed work, remaining tasks, decisions with
    rationale, evidence, unresolved questions, artifacts,
    dependencies, known errors, state version, and next action,
    plus ``assumptions``: Experiment #003 found assumption
    confidence and fact-versus-assumption status is exactly what
    free-text handoffs lose, so a continuation bundle that dropped
    them would repeat that loss.

    The packet also carries the Prompt 9 sections verbatim:
    ``claims``, ``sources``, and ``verifications`` as their stored
    dicts, so a successor sees confidence, verification status,
    stances, content hashes, and recorded check outcomes, not just
    conclusions. Additive fields beyond the original eleven:
    ``next_actions`` (the full list; ``next_action`` stays the
    first), ``dropped_tasks`` (dropped work is a decision a
    successor must not silently redo), ``serves`` on remaining
    tasks, and fuller ``dependencies`` (task serves, decision
    evidence and claim links, claim evidence and supersession,
    assumption validation, evidence challenges and sources)
    alongside the original task and decision-supersession maps.

    When ``transactions`` is passed (the shipped
    :func:`continuation_packet` passes the world's non-terminal
    transactions at the pinned version), the packet also carries
    them under ``transactions``: tx id, kind, payload, idempotency
    key, status, and receipt when observed. A successor that cannot
    see an in-flight transaction cannot reconcile it, and the
    Assignment 4 experiment measured exactly that loss (packet VCR
    0.8889 in Phase A, the two transaction elements scoring 0).
    Terminal transactions (committed, aborted) are not carried:
    their outcomes are already in the handoff state, or the action
    never happened. When ``transactions`` is None the key is absent,
    so direct ``packet_from_state`` callers keep the old shape.

    One field is a derived view, not a stored entity:

    - ``artifacts`` lists the state's :class:`Artifact` entities
      when it has any; otherwise it falls back to references to
      external artifacts as recorded in evidence ``source``
      strings, deduplicated in first-seen order. Either way WORLD
      stores the reference, not the artifact bytes.
    - ``known_errors`` collects blocked tasks, invalidated
      assumptions, failed verifications, and REJECTED proposals
      (``rejected`` rows from ``World.history``, each with ``seq``,
      ``actor``, ``note``). A packet built from a bare state has no
      verdict log, so its known errors carry only the first three
      kinds.

    ``next_action`` is the first ``next_actions`` entry when one
    exists, else the title of the first remaining task that can
    actually start (not blocked, and every ``depends_on`` task
    done) in listed order, else None: naming a blocked task as the
    next action sends the successor at work it cannot do. The
    packet is a reading view, not a state to
    save back: it is built from the state, never written into it.

    ``projected`` and ``projection`` mark a packet built from the
    :func:`project_state` view: ``projected`` is True and
    ``projection`` is the manifest of what the projection
    compacted, dropped, or pruned (see
    :func:`continuation_packet`). A full packet carries
    ``projected`` False and ``projection`` None, so a projected
    packet can never be mistaken for the full state at the same
    version. Both fields are additive within the
    ``world-continuation/1`` format, like the sections added
    before them; readers that predate them ignore them, and the
    renderer tolerates their absence in older packets. Failed
    verifications the projection dropped stay in
    ``known_errors``: compacting history must not erase a
    recorded failure.
    """
    if not isinstance(state, AgentState):
        raise TypeError(f"state must be an AgentState, got {type(state).__name__}")
    # Post-construction mutation can turn a string-list field into
    # a bare string, which list(...) then char-splits into
    # fabricated one-character entries instead of failing.
    _require_str_list_fields(state)
    # Mutated scalar fields passed through verbatim: an int
    # objective or decision text, a bogus evidence stance, landed
    # in the packet as fact for the successor. The roundtrip gate
    # revalidates every record field (types and enum values)
    # without imposing referential rules a reading view tolerates.
    _require_roundtrip(state)
    _require_no_surrogates(state.to_dict(), "state")
    _require_no_surrogates(world_name, "world_name")
    # Duplicate ids collapse in the by-id maps below and in the
    # dependencies section: a blocked t1 next to a done t1 read as
    # done, and two sources sharing s1 let a citation resolve to
    # either record depending on reader order. validate_state
    # rejects duplicates, but a raw committed handoff can reach
    # the packet without it, so the packet rejects them itself,
    # for every section. Anonymous (empty id) entries stay allowed.
    for label, section in (
        ("task", state.tasks),
        ("decision", state.decisions),
        ("evidence", state.evidence),
        ("claim", state.claims),
        ("source", state.sources),
        ("artifact", state.artifacts),
        ("verification", state.verifications),
        ("assumption", state.assumptions),
    ):
        seen_ids: set[str] = set()
        for item in section:
            if not isinstance(item.id, str):
                raise TypeError(
                    f"{label} id must be a string, got {type(item.id).__name__}"
                )
            if item.id and item.id in seen_ids:
                raise ValueError(f"duplicate {label} id {item.id!r}")
            seen_ids.add(item.id)
    if isinstance(state_version, bool) or not isinstance(state_version, int):
        raise TypeError(
            f"state_version must be an int, got {type(state_version).__name__}"
        )
    if not isinstance(world_name, str):
        raise TypeError(f"world_name must be a string, got {type(world_name).__name__}")
    if now is not None and not isinstance(now, datetime):
        raise TypeError(f"now must be a datetime or None, got {type(now).__name__}")
    if state_version < 0:
        raise ValueError(f"state_version must be nonnegative, got {state_version}")
    if rejected is not None:
        if isinstance(rejected, (str, bytes)) or not isinstance(
            rejected, (list, tuple)
        ):
            raise TypeError(
                f"rejected must be a list of rows, got {type(rejected).__name__}"
            )
        for row in rejected:
            if not isinstance(row, dict):
                raise TypeError(
                    f"rejected rows must be dicts, got {type(row).__name__}"
                )
            seq = row.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int):
                raise TypeError(f"rejected row seq must be an int, got {seq!r}")
            for field_name in ("actor", "note"):
                if field_name in row and not isinstance(row[field_name], str):
                    raise TypeError(f"rejected row {field_name} must be a string")
                if field_name in row:
                    _require_no_surrogates(
                        row[field_name], f"rejected row {field_name}"
                    )
    if transactions is not None:
        if isinstance(transactions, (str, bytes)) or not isinstance(
            transactions, (list, tuple)
        ):
            raise TypeError(
                "transactions must be a list of records, got "
                f"{type(transactions).__name__}"
            )
        for tx in transactions:
            if not isinstance(tx, dict):
                raise TypeError(
                    f"transaction records must be dicts, got {type(tx).__name__}"
                )
            _require_json_transaction(tx)
    if not isinstance(projected, bool):
        raise TypeError(f"projected must be a bool, got {type(projected).__name__}")
    if projection is not None:
        if not isinstance(projection, dict):
            raise TypeError(
                f"projection must be a dict or None, got {type(projection).__name__}"
            )
        if not projected:
            raise ValueError("projection manifest requires projected=True")
        _require_json_transaction({"projection": projection})
        dropped_failed = projection.get("dropped_failed_verifications", [])
        if not isinstance(dropped_failed, list) or not all(
            isinstance(entry, dict) for entry in dropped_failed
        ):
            raise TypeError(
                "projection dropped_failed_verifications must be a list of dicts"
            )
        for entry in dropped_failed:
            for field_name in ("id", "subject_kind", "subject_id", "check", "detail"):
                if field_name in entry and not isinstance(entry[field_name], str):
                    raise TypeError(
                        f"projection dropped_failed_verifications {field_name} "
                        "must be a string"
                    )
    elif projected:
        # Fabricating an empty manifest claimed nothing was
        # dropped when the caller simply forgot the accounting.
        raise ValueError(
            "projected=True requires the projection manifest; "
            "an invented empty manifest would claim nothing was dropped"
        )
    completed: list[dict[str, Any]] = [
        {"kind": "task", "id": t.id, "title": t.title, "owner": t.owner}
        for t in state.tasks
        if t.status == "done"
    ]
    completed.extend(
        {
            "kind": "decision",
            "id": d.id,
            "text": d.text,
            "rationale": d.rationale,
        }
        for d in state.decisions
        if d.status == "accepted"
    )
    remaining = [
        {
            "id": t.id,
            "title": t.title,
            "status": t.status,
            "owner": t.owner,
            "parent_id": t.parent_id,
            "depends_on": list(t.depends_on),
            "serves": list(t.serves),
        }
        for t in state.tasks
        if t.status in ("proposed", "in_progress", "blocked")
    ]
    dropped_tasks = [
        {
            "id": t.id,
            "title": t.title,
            "status": t.status,
            "owner": t.owner,
            "parent_id": t.parent_id,
            "depends_on": list(t.depends_on),
            "serves": list(t.serves),
        }
        for t in state.tasks
        if t.status == "dropped"
    ]
    seen_sources: dict[str, list[str]] = {}
    for e in state.evidence:
        if e.source:
            ids = seen_sources.setdefault(e.source, [])
            # Anonymous evidence has no id to cite: appending ""
            # fabricated duplicate empty evidence ids. Dedupe
            # repeats, preserving first-seen order.
            if e.id and e.id not in ids:
                ids.append(e.id)
    if state.artifacts:
        artifacts: list[dict[str, Any]] = [a.to_dict() for a in state.artifacts]
    else:
        artifacts = [
            {"reference": source, "evidence_ids": ids}
            for source, ids in seen_sources.items()
        ]
    dependencies: dict[str, Any] = {
        "tasks": {
            t.id: {"parent_id": t.parent_id, "depends_on": list(t.depends_on)}
            for t in state.tasks
            if t.id and (t.parent_id is not None or t.depends_on)
        },
        "decisions": {
            d.id: {"supersedes": d.supersedes}
            for d in state.decisions
            if d.id and d.supersedes is not None
        },
        "task_serves": {t.id: list(t.serves) for t in state.tasks if t.id and t.serves},
        "decision_evidence": {
            d.id: list(d.evidence_ids)
            for d in state.decisions
            if d.id and d.evidence_ids
        },
        "decision_claims": {
            d.id: list(d.claim_ids) for d in state.decisions if d.id and d.claim_ids
        },
        "claim_evidence": {
            c.id: list(c.evidence_ids) for c in state.claims if c.id and c.evidence_ids
        },
        "claim_supersession": {
            c.id: c.supersedes
            for c in state.claims
            if c.id and c.supersedes is not None
        },
        "assumption_validation": {
            a.id: a.validated_by
            for a in state.assumptions
            if a.id and a.validated_by is not None
        },
        "evidence_challenges": {
            e.id: e.challenges
            for e in state.evidence
            if e.id and e.challenges is not None
        },
        "evidence_sources": {
            e.id: e.source_id
            for e in state.evidence
            if e.id and e.source_id is not None
        },
    }
    known_errors: list[dict[str, Any]] = [
        {"kind": "blocked_task", "id": t.id, "title": t.title}
        for t in state.tasks
        if t.status == "blocked"
    ]
    known_errors.extend(
        {"kind": "invalidated_assumption", "id": a.id, "text": a.text}
        for a in state.assumptions
        if a.status == "invalidated"
    )
    # Evidence citing a Source absent from state: a provenance
    # gap that otherwise reads as fully supported.
    _source_ids = {src.id for src in state.sources if src.id}
    known_errors.extend(
        {
            "kind": "dangling_source",
            "id": e.id,
            "source_id": e.source_id,
        }
        for e in state.evidence
        if e.source_id is not None and e.source_id not in _source_ids
    )
    # An outstanding failed verification is a known error: leaving
    # it only in the verifications section let known_errors read
    # empty over a record whose own check failed. A failure a later
    # passed result for the same subject and check cleared is
    # history, not a current error, matching provenance and
    # freshness; listing it forever read as still broken.
    outstanding: dict[tuple[str, str, str], list[VerificationResult]] = {}
    for v in state.verifications:
        key = (v.subject_kind, v.subject_id, v.check)
        if v.outcome == "failed":
            outstanding.setdefault(key, []).append(v)
        elif v.outcome == "passed":
            outstanding.pop(key, None)
    known_errors.extend(
        {
            "kind": "failed_verification",
            "id": v.id,
            "subject_kind": v.subject_kind,
            "subject_id": v.subject_id,
            "check": v.check,
            "detail": v.detail,
        }
        for v in state.verifications
        if v in outstanding.get((v.subject_kind, v.subject_id, v.check), [])
    )
    passed_checks = {
        (v.subject_kind, v.subject_id, v.check)
        for v in state.verifications
        if v.outcome == "passed"
    }
    if projection is not None:
        present_failed = {
            (e.get("id"), e.get("subject_kind"), e.get("subject_id"), e.get("check"))
            for e in known_errors
            if e.get("kind") == "failed_verification"
        }
        dropped = projection.get("dropped_verifications", [])
        dropped_outstanding: set[tuple[Any, Any, Any, Any]] = set()
        if isinstance(dropped, list):
            # Replay dropped verifications in record order: a
            # dropped pass after a dropped failure clears it, an
            # earlier pass does not clear a later failure.
            replay: dict[tuple[Any, Any, Any], set[tuple[Any, Any, Any, Any]]] = {}
            for dropped_entry in dropped:
                if not isinstance(dropped_entry, dict):
                    continue
                subject = (
                    dropped_entry.get("subject_kind", ""),
                    dropped_entry.get("subject_id", ""),
                    dropped_entry.get("check", ""),
                )
                if dropped_entry.get("outcome") == "failed":
                    replay.setdefault(subject, set()).add(
                        (
                            dropped_entry.get("id", ""),
                            subject[0],
                            subject[1],
                            subject[2],
                        )
                    )
                elif dropped_entry.get("outcome") == "passed":
                    replay.pop(subject, None)
            for keys in replay.values():
                dropped_outstanding.update(keys)
        for entry in projection.get("dropped_failed_verifications", []):
            dropped_key = (
                entry.get("id", ""),
                entry.get("subject_kind", ""),
                entry.get("subject_id", ""),
                entry.get("check", ""),
            )
            if (
                dropped_key[1],
                dropped_key[2],
                dropped_key[3],
            ) in passed_checks and dropped_key not in dropped_outstanding:
                continue
            if dropped and dropped_key not in dropped_outstanding:
                continue
            if dropped_key not in present_failed:
                known_errors.append(
                    {
                        "kind": "failed_verification",
                        "id": entry.get("id", ""),
                        "subject_kind": entry.get("subject_kind", ""),
                        "subject_id": entry.get("subject_id", ""),
                        "check": entry.get("check", ""),
                        "detail": entry.get("detail", ""),
                    }
                )
    for row in rejected or []:
        known_errors.append(
            {
                "kind": "rejected_proposal",
                "seq": int(row["seq"]),
                "actor": str(row.get("actor", "")),
                "note": str(row.get("note", "")),
            }
        )
    # A blank entry names no action: naming it sends the successor
    # at an empty instruction while real entries sit behind it.
    recorded = [action for action in state.next_actions if action.strip()]
    if recorded:
        next_action: str | None = recorded[0]
    else:
        done_ids = {t.id for t in state.tasks if t.status == "done" and t.id}
        by_task_id = {t.id: t for t in state.tasks if t.id}

        def parent_settled(task: Task) -> bool:
            # A subtask listed before its parent must not jump the
            # queue: the parent container is unfinished work, and a
            # missing parent is an unknown dependency, not a free pass.
            if task.parent_id is None:
                return True
            parent = by_task_id.get(task.parent_id)
            return parent is not None and parent.status in ("done", "dropped")

        actionable = [
            t
            for t in state.tasks
            if t.status in ("proposed", "in_progress")
            # A blank title names no action, like a blank
            # next_actions entry above.
            and t.title.strip()
            and all(dep in done_ids for dep in t.depends_on)
            and parent_settled(t)
        ]
        next_action = actionable[0].title if actionable else None
    packet: dict[str, Any] = {
        "format": PACKET_FORMAT,
        "world": world_name,
        "state_version": int(state_version),
        "objective": state.objective,
        "completed_work": completed,
        "remaining_tasks": remaining,
        "decisions": [d.to_dict() for d in state.decisions],
        "assumptions": [a.to_dict() for a in state.assumptions],
        "evidence": [e.to_dict() for e in state.evidence],
        "claims": [c.to_dict() for c in state.claims],
        "sources": [s.to_dict() for s in state.sources],
        "verifications": [v.to_dict() for v in state.verifications],
        "dropped_tasks": dropped_tasks,
        "unresolved_questions": list(state.open_questions),
        "artifacts": artifacts,
        "dependencies": dependencies,
        "known_errors": known_errors,
        "projected": projected,
        "projection": _deepcopy_state(projection) if projection is not None else None,
        "next_action": next_action,
        "next_actions": list(state.next_actions),
    }
    if transactions is not None:
        # Iterative copy: copy.deepcopy recurses per level and
        # raises raw RecursionError on deep-but-valid payloads.
        packet["transactions"] = _deepcopy_state(list(transactions))
    # Derived freshness view: a successor must see that evidence aged
    # out, and which claims need re-verification, without asking.
    from .freshness import evidence_freshness, reverification_triggers

    packet["stale_evidence"] = [
        r["evidence_id"]
        for r in evidence_freshness(state, now=now)
        if r["status"] == "stale"
    ]
    packet["reverification_triggers"] = reverification_triggers(state, now=now)
    return packet


def _projection_manifest(
    full: AgentState, projected_state: AgentState
) -> dict[str, Any]:
    """What the projection compacted, dropped, or pruned.

    Without this, a projected packet was indistinguishable from
    the full packet of a state that never held the dropped
    items: a failed verification on dropped evidence vanished
    from ``known_errors`` and a compacted decision read as if
    it never had a rationale or evidence links.
    """
    from collections import Counter

    compacted: dict[str, list[str]] = {}
    sections: tuple[tuple[str, list[Any], list[Any]], ...] = (
        ("decisions", full.decisions, projected_state.decisions),
        ("assumptions", full.assumptions, projected_state.assumptions),
        ("tasks", full.tasks, projected_state.tasks),
    )
    for name, before_items, after_items in sections:
        compacted[name] = [
            before.id
            for before, after in zip(before_items, after_items, strict=True)
            if before.to_dict() != after.to_dict()
        ]
    kept_evidence = Counter(e.id for e in projected_state.evidence if e.id)
    dropped_evidence_ids: list[str] = []
    for e in full.evidence:
        if not e.id:
            continue
        if kept_evidence[e.id] > 0:
            kept_evidence[e.id] -= 1
        else:
            dropped_evidence_ids.append(e.id)
    kept_verifications = Counter(
        json.dumps(v.to_dict(), sort_keys=True) for v in projected_state.verifications
    )
    dropped_verifications: list[dict[str, Any]] = []
    for v in full.verifications:
        key = json.dumps(v.to_dict(), sort_keys=True)
        if kept_verifications[key] > 0:
            kept_verifications[key] -= 1
        else:
            dropped_verifications.append(v.to_dict())
    pruned_links: list[dict[str, Any]] = []
    for before, after in zip(
        full.assumptions, projected_state.assumptions, strict=True
    ):
        if before.validated_by is not None and after.validated_by is None:
            pruned_links.append(
                {
                    "kind": "assumption_validated_by",
                    "id": before.id,
                    "target": before.validated_by,
                }
            )
    projected_evidence = {e.id: e for e in projected_state.evidence if e.id}
    for e in full.evidence:
        kept = projected_evidence.get(e.id) if e.id else None
        if kept is not None and e.challenges is not None and kept.challenges is None:
            pruned_links.append(
                {"kind": "evidence_challenges", "id": e.id, "target": e.challenges}
            )
    return {
        "compacted": compacted,
        "dropped_evidence_ids": dropped_evidence_ids,
        "dropped_verifications": dropped_verifications,
        "dropped_failed_verifications": [
            v for v in dropped_verifications if v.get("outcome") == "failed"
        ],
        "pruned_links": pruned_links,
    }


def continuation_packet(
    world: World | str,
    *,
    version: int | None = None,
    projected: bool = False,
) -> dict[str, Any]:
    """Build the continuation packet for a world's handoff state.

    Accepts a world name, so a fresh agent needs no prior handle.
    The packet is pinned to the committed version it was built from:
    ``version=`` loads that version (default: latest committed), and
    ``state_version`` in the packet names it, so a successor that
    re-reads at that version reproduces the same packet. REJECTED
    proposals at or before that version are carried in
    ``known_errors``. With ``projected=True`` the packet is built
    from the ``project_state`` view (compacted finished items)
    instead of the full state, and carries ``projected`` True
    plus a ``projection`` manifest naming what was compacted,
    dropped, or pruned, so it cannot be mistaken for a full
    packet. A full packet carries ``projected`` False and
    ``projection`` None.

    Raises KeyError if no handoff state was ever saved.
    """
    w = _coerce_world(world, must_exist=True)
    if version is not None:
        state = load_state(w, version=version)
        state_version = version
    else:
        # Atomic (document, version) read: loading the latest state
        # and then reading w.version separately lets a concurrent
        # commit land in between, pinning the packet content to a
        # version it did not come from.
        doc, state_version = w.read()
        try:
            raw = doc[HANDOFF_KEY]
        except KeyError:
            raise KeyError(f"world {w.name!r} has no saved handoff state") from None
        state = AgentState.from_dict(raw)
    projection = None
    if projected:
        projected_state = project_state(state)
        projection = _projection_manifest(state, projected_state)
        state = projected_state
    rejected = [
        row
        for row in w.history()
        if row["status"] == "REJECTED" and int(row["seq"]) <= state_version
    ]
    return packet_from_state(
        state,
        state_version=state_version,
        world_name=w.name,
        rejected=rejected,
        transactions=live_transactions(w, version=state_version),
        projected=projected,
        projection=projection,
    )


def render_packet_text(packet: dict[str, Any]) -> str:
    """Render a continuation packet as deterministic plain text.

    Fixed section order, one line per item, no timestamps and no
    provider-specific formatting, so the same packet always renders
    to the same text and any agent can read it. This is the bundle
    the Prompt 4 harness hands a successor agent; the JSON packet is
    the same content in structured form.

    Sections added after the original format (claims, sources,
    verifications, dropped tasks, stale evidence, re-verification
    triggers, transactions, the full next-actions list) render when
    present, and every lookup tolerates a packet written before a
    section existed: an older packet renders what it carries
    instead of raising ``KeyError``.

    Stored text is escaped (backslash and parentheses)
    before rendering: the structured suffixes the renderer adds,
    such as ``(evidence: e1)`` after a decision rationale, must
    not be imitable by free text, or a rationale that merely
    mentions an evidence link renders identically to a decision
    that actually cites it. Only the renderer's own punctuation
    stays unescaped, so an unescaped ``(evidence: ...)`` in the
    output is always a recorded link.
    """
    if not isinstance(packet, dict):
        raise TypeError(f"packet must be a dict, got {type(packet).__name__}")
    _require_no_surrogates(packet, "packet")

    def esc_text(value: str) -> str:
        return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    def esc_value(value: Any, depth: int = 0) -> Any:
        if isinstance(value, str):
            return esc_text(value)
        if depth > 4:
            return value
        if isinstance(value, list):
            return [esc_value(item, depth + 1) for item in value]
        if isinstance(value, dict):
            return {
                esc_text(key) if isinstance(key, str) else key: esc_value(
                    item, depth + 1
                )
                for key, item in value.items()
            }
        return value

    def id_list(values: list[str]) -> str:
        # A comma inside one id must not read as two ids.
        return ", ".join(value.replace(",", "\\,") for value in values)

    def suffix(label: str, value: Any) -> str:
        # Provenance suffix: hashes, dates, and attribution the
        # JSON packet carries must reach the text successor too,
        # or the rendered bundle drops exactly the fields that
        # let a successor judge freshness and origin.
        return f" ({label}: {value})" if value else ""

    # Escape a shallow copy; the caller's packet is not mutated.
    # Malformed shapes pass through untouched so the validation
    # below raises its usual clean errors. Transaction payload
    # and receipt stay verbatim JSON (structured already); their
    # scalar labels are escaped like everything else.
    packet = dict(packet)
    for _scalar in ("format", "world", "objective", "next_action"):
        if isinstance(packet.get(_scalar), str):
            packet[_scalar] = esc_text(packet[_scalar])
    for _section in (
        "completed_work",
        "remaining_tasks",
        "dropped_tasks",
        "decisions",
        "evidence",
        "claims",
        "sources",
        "verifications",
        "assumptions",
        "artifacts",
        "known_errors",
        "reverification_triggers",
        "unresolved_questions",
        "stale_evidence",
        "next_actions",
        "dependencies",
        "projection",
    ):
        if _section in packet:
            packet[_section] = esc_value(packet[_section])
    if isinstance(packet.get("transactions"), list):
        packet["transactions"] = [
            {
                key: (value if key in ("payload", "receipt") else esc_value(value))
                for key, value in tx.items()
            }
            if isinstance(tx, dict)
            else tx
            for tx in packet["transactions"]
        ]

    _STRING_SECTIONS = {
        "unresolved_questions",
        "stale_evidence",
        "next_actions",
    }

    # Scalar fields each section renders. Without this check a
    # malformed packet either crashed raw (an int content_hash is
    # not subscriptable) or silently stringified a dict/int into
    # the text a successor reads as fact. Fields not listed are
    # ignored for forward compatibility; a missing field keeps
    # the older-packet tolerance.
    _SCALAR_FIELDS: dict[str, tuple[str, ...]] = {
        "completed_work": ("kind", "id", "title", "owner", "text", "rationale"),
        "remaining_tasks": ("id", "status", "owner", "title", "parent_id"),
        "dropped_tasks": ("id", "status", "owner", "title", "parent_id"),
        "decisions": ("id", "status", "text", "rationale", "supersedes"),
        "evidence": (
            "id",
            "kind",
            "claim",
            "source",
            "source_id",
            "stance",
            "challenges",
            "observed_at",
            "valid_until",
        ),
        "claims": (
            "id",
            "status",
            "confidence",
            "verification",
            "text",
            "supersedes",
            "asserted_by",
            "asserted_at",
        ),
        "sources": (
            "id",
            "kind",
            "reference",
            "title",
            "content_hash",
            "retrieved_by",
            "retrieved_at",
        ),
        "verifications": (
            "id",
            "outcome",
            "check",
            "subject_kind",
            "subject_id",
            "detail",
            "verified_by",
            "verified_at",
        ),
        "assumptions": ("id", "confidence", "status", "text", "validated_by"),
        "artifacts": (
            "id",
            "kind",
            "location",
            "title",
            "produced_by",
            "content_hash",
            "reference",
        ),
        "known_errors": (
            "kind",
            "id",
            "title",
            "text",
            "subject_kind",
            "subject_id",
            "check",
            "detail",
            "actor",
            "note",
        ),
        "reverification_triggers": (
            "subject_kind",
            "subject_id",
            "reason",
            "challenged_by",
        ),
        "transactions": ("tx_id", "id", "kind", "status", "idempotency_key"),
    }
    _NULLABLE_FIELDS = {
        "parent_id",
        "supersedes",
        "source_id",
        "challenges",
        "validated_by",
        "produced_by",
        "idempotency_key",
    }

    for _top in ("format", "world", "objective"):
        if _top in packet and not isinstance(packet[_top], str):
            raise TypeError(
                f"packet {_top!r} must be a string, got {type(packet[_top]).__name__}"
            )
    if packet.get("next_action") is not None and not isinstance(
        packet["next_action"], str
    ):
        raise TypeError(
            "packet 'next_action' must be a string or None, "
            f"got {type(packet['next_action']).__name__}"
        )
    if "state_version" in packet and (
        isinstance(packet["state_version"], bool)
        or not isinstance(packet["state_version"], int)
    ):
        raise TypeError(
            "packet 'state_version' must be an int, "
            f"got {type(packet['state_version']).__name__}"
        )

    def items(key: str) -> list[Any]:
        value = packet.get(key)
        if value is None:
            return []
        if not isinstance(value, list):
            raise TypeError(
                f"packet section {key!r} must be a list, got {type(value).__name__}"
            )
        for entry in value:
            if key in _STRING_SECTIONS:
                if not isinstance(entry, str):
                    raise TypeError(
                        f"packet section {key!r} entries must be strings, "
                        f"got {type(entry).__name__}"
                    )
            elif not isinstance(entry, dict):
                raise TypeError(
                    f"packet section {key!r} entries must be dicts, "
                    f"got {type(entry).__name__}"
                )
            else:
                for scalar_field in _SCALAR_FIELDS.get(key, ()):
                    if scalar_field not in entry:
                        continue
                    scalar_value = entry[scalar_field]
                    if scalar_value is None and scalar_field in _NULLABLE_FIELDS:
                        continue
                    if not isinstance(scalar_value, str):
                        raise TypeError(
                            f"packet {key!r} entry {scalar_field!r} must "
                            f"be a string, got {type(scalar_value).__name__}"
                        )
                if key == "known_errors" and "seq" in entry:
                    seq = entry["seq"]
                    if isinstance(seq, bool) or not isinstance(seq, int):
                        raise TypeError(
                            "packet 'known_errors' entry 'seq' must be "
                            f"an int, got {type(seq).__name__}"
                        )
                if key == "transactions":
                    # A hand-built packet bypasses the build-time
                    # check; a set payload would render in set
                    # order, nondeterministically.
                    _require_json_transaction(entry)
                for list_field in (
                    "depends_on",
                    "serves",
                    "evidence_ids",
                    "claim_ids",
                    "missing_evidence_ids",
                    "decision_ids",
                    "missing_claim_ids",
                    "dead_claim_ids",
                ):
                    field_value = entry.get(list_field)
                    if field_value is None:
                        continue
                    if not isinstance(field_value, list) or not all(
                        isinstance(v, str) for v in field_value
                    ):
                        raise TypeError(
                            f"packet {key!r} entry {list_field!r} must be "
                            "a list of strings"
                        )
        return value

    lines = [
        f"WORLD continuation packet ({packet.get('format', PACKET_FORMAT)})",
        (
            f"World: {packet.get('world', '')} "
            f"(state version {packet.get('state_version', '?')})"
        ),
        f"Objective: {packet.get('objective', '')}",
    ]
    if "projected" in packet:
        if not isinstance(packet["projected"], bool):
            raise TypeError(
                f"packet 'projected' must be a bool, "
                f"got {type(packet['projected']).__name__}"
            )
        if not packet["projected"]:
            lines.append("Projection: full state (not projected)")
        else:
            manifest = packet.get("projection")
            if manifest is not None and not isinstance(manifest, dict):
                raise TypeError(
                    f"packet 'projection' must be a dict or None, "
                    f"got {type(manifest).__name__}"
                )
            manifest = manifest or {}

            def manifest_ids(key: str) -> list[str]:
                value = manifest.get(key, [])
                if not isinstance(value, list) or not all(
                    isinstance(v, str) for v in value
                ):
                    raise TypeError(
                        f"packet 'projection' {key!r} must be a list of strings"
                    )
                return value

            compacted = manifest.get("compacted", {})
            if not isinstance(compacted, dict):
                raise TypeError("packet 'projection' 'compacted' must be a dict")
            compacted_parts = []
            for section_name in ("decisions", "assumptions", "tasks"):
                ids = compacted.get(section_name, [])
                if not isinstance(ids, list) or not all(
                    isinstance(v, str) for v in ids
                ):
                    raise TypeError(
                        f"packet 'projection' compacted {section_name!r} "
                        "must be a list of strings"
                    )
                if ids:
                    compacted_parts.append(f"{section_name} {id_list(ids)}")
            dropped_failed = manifest.get("dropped_failed_verifications", [])
            if not isinstance(dropped_failed, list) or not all(
                isinstance(v, dict) for v in dropped_failed
            ):
                raise TypeError(
                    "packet 'projection' 'dropped_failed_verifications' "
                    "must be a list of dicts"
                )
            failed_ids = [str(v.get("id", "")) for v in dropped_failed if v.get("id")]
            summary = [
                (
                    "Projection: projected view (compacted finished items; "
                    "not the full state)"
                )
            ]
            if compacted_parts:
                summary.append("compacted: " + "; ".join(compacted_parts))
            dropped_evidence = manifest_ids("dropped_evidence_ids")
            if dropped_evidence:
                summary.append(f"dropped evidence: {id_list(dropped_evidence)}")
            if failed_ids:
                summary.append(f"dropped failed verifications: {id_list(failed_ids)}")
            lines.append("; ".join(summary))
    lines.append("Completed work:")
    if not items("completed_work"):
        lines.append("  (none)")
    for item in items("completed_work"):
        if item.get("kind") == "task":
            lines.append(
                f"  - [task {item.get('id', '')}, done, "
                f"owner {item.get('owner', '')}] {item.get('title', '')}"
            )
        else:
            lines.append(
                f"  - [decision {item.get('id', '')}, accepted] "
                f"{item.get('text', '')} -- why: {item.get('rationale', '')}"
            )
    lines.append("Remaining tasks:")
    if not items("remaining_tasks"):
        lines.append("  (none)")
    for t in items("remaining_tasks"):
        deps = (
            f" (depends on: {id_list(t['depends_on'])})" if t.get("depends_on") else ""
        )
        serves = f" (serves: {id_list(t['serves'])})" if t.get("serves") else ""
        lines.append(
            f"  - [{t.get('id', '')}, {t.get('status', '')}, "
            f"owner {t.get('owner', '')}] {t.get('title', '')}{deps}{serves}"
        )
    if items("dropped_tasks"):
        lines.append("Dropped tasks:")
        for t in items("dropped_tasks"):
            serves = f" (serves: {id_list(t['serves'])})" if t.get("serves") else ""
            lines.append(
                f"  - [{t.get('id', '')}, dropped, owner {t.get('owner', '')}] "
                f"{t.get('title', '')}{serves}"
            )
    lines.append("Decisions:")
    if not items("decisions"):
        lines.append("  (none)")
    for d in items("decisions"):
        ev = (
            f" (evidence: {id_list(d['evidence_ids'])})"
            if d.get("evidence_ids")
            else ""
        )
        claims = f" (claims: {id_list(d['claim_ids'])})" if d.get("claim_ids") else ""
        lines.append(
            f"  - [{d.get('id', '')}, {d.get('status', '')}] {d.get('text', '')} "
            f"-- why: {d.get('rationale', '')}{ev}{claims}"
        )
    lines.append("Evidence:")
    if not items("evidence"):
        lines.append("  (none)")
    for e in items("evidence"):
        stance = (
            f" [{e['stance']}]" if e.get("stance", "supports") != "supports" else ""
        )
        challenges = f" (challenges: {e['challenges']})" if e.get("challenges") else ""
        # The source_id link exists only in the JSON packet unless
        # rendered here: without it the text successor cannot tie
        # evidence to the hashed Source record it rests on.
        source_link = f" (source_id: {e['source_id']})" if e.get("source_id") else ""
        lines.append(
            f"  - [{e.get('id', '')}, {e.get('kind', '')}] {e.get('claim', '')} "
            f"(source: {e.get('source', '')}){source_link}{stance}{challenges}"
            f"{suffix('observed_at', e.get('observed_at'))}"
            f"{suffix('valid_until', e.get('valid_until'))}"
        )
    lines.append("Claims:")
    if not items("claims"):
        lines.append("  (none)")
    for c in items("claims"):
        ev = (
            f" (evidence: {id_list(c['evidence_ids'])})"
            if c.get("evidence_ids")
            else ""
        )
        lines.append(
            f"  - [{c.get('id', '')}, {c.get('status', '')}, "
            f"confidence {c.get('confidence', '')}, "
            f"verification {c.get('verification', '')}] {c.get('text', '')}{ev}"
            f"{suffix('asserted_by', c.get('asserted_by'))}"
            f"{suffix('asserted_at', c.get('asserted_at'))}"
            f"{suffix('supersedes', c.get('supersedes'))}"
        )
    lines.append("Sources:")
    if not items("sources"):
        lines.append("  (none)")
    for src in items("sources"):
        # Full hash, not a truncated prefix: a successor holding
        # the source bytes must be able to verify them from the
        # text bundle alone.
        digest = suffix("sha256", src.get("content_hash"))
        title = f" -- {src['title']}" if src.get("title") else ""
        lines.append(
            f"  - [{src.get('id', '')}, {src.get('kind', '')}] "
            f"{src.get('reference', '')}{title}{digest}"
            f"{suffix('retrieved_by', src.get('retrieved_by'))}"
            f"{suffix('retrieved_at', src.get('retrieved_at'))}"
        )
    if items("verifications"):
        lines.append("Verifications:")
        for v in items("verifications"):
            lines.append(
                f"  - [{v.get('id', '')}, {v.get('outcome', '')}] "
                f"{v.get('check', '')} on {v.get('subject_kind', '')} "
                f"{v.get('subject_id', '')}"
                + (f": {v['detail']}" if v.get("detail") else "")
                + suffix("verified_by", v.get("verified_by"))
                + suffix("verified_at", v.get("verified_at"))
            )
    lines.append("Assumptions:")
    if not items("assumptions"):
        lines.append("  (none)")
    for a in items("assumptions"):
        validated = (
            f" (validated by: {a['validated_by']})" if a.get("validated_by") else ""
        )
        lines.append(
            f"  - [{a.get('id', '')}, confidence {a.get('confidence', '')}, "
            f"{a.get('status', '')}] {a.get('text', '')}{validated}"
        )
    lines.append("Unresolved questions:")
    if not items("unresolved_questions"):
        lines.append("  (none)")
    for q in items("unresolved_questions"):
        lines.append(f"  - {q}")
    lines.append("Artifacts (references only; WORLD stores references, not the files):")
    if not items("artifacts"):
        lines.append("  (none)")
    for a in items("artifacts"):
        if "reference" in a:
            lines.append(
                f"  - {a['reference']} (evidence: {id_list(a.get('evidence_ids', []))})"
            )
        else:
            title = f" -- {a['title']}" if a.get("title") else ""
            produced = (
                f" (produced by: {a['produced_by']})" if a.get("produced_by") else ""
            )
            lines.append(
                f"  - [{a.get('id', '')}, {a.get('kind', '')}] "
                f"{a.get('location', '')}{title}{produced}"
                f"{suffix('sha256', a.get('content_hash'))}"
            )
    dependencies = packet.get("dependencies")
    if dependencies is None:
        dependencies = {}
    if not isinstance(dependencies, dict):
        raise TypeError(
            f"packet dependencies must be a dict, got {type(dependencies).__name__}"
        )

    def dep_map(name: str) -> dict[str, Any]:
        value = dependencies.get(name)
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise TypeError(
                f"packet dependencies {name!r} must be a dict, "
                f"got {type(value).__name__}"
            )
        for owner in value:
            if not isinstance(owner, str):
                raise TypeError(
                    f"packet dependencies {name!r} keys must be "
                    f"strings, got {type(owner).__name__}"
                )
        return value

    def dep_list(name: str, owner: str, value: Any) -> list[str]:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise TypeError(
                f"packet dependencies {name!r} entry {owner!r} must "
                "be a list of strings"
            )
        return value

    def dep_link(name: str, owner: str, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise TypeError(
                f"packet dependencies {name!r} entry {owner!r} must "
                f"be a dict, got {type(value).__name__}"
            )
        return value

    # Validate every known section shape, rendered or not: a
    # malformed section used to crash raw or iterate a string
    # character by character into fabricated dependency lines.
    for _name in (
        "decision_evidence",
        "claim_evidence",
    ):
        for _owner, _value in dep_map(_name).items():
            dep_list(_name, _owner, _value)
    for _name in (
        "claim_supersession",
        "assumption_validation",
        "evidence_challenges",
        "evidence_sources",
    ):
        for _owner, _value in dep_map(_name).items():
            if _value is not None and not isinstance(_value, str):
                raise TypeError(
                    f"packet dependencies {_name!r} entry {_owner!r} "
                    "must be a string or None"
                )
    dep_lines: list[str] = []
    for tid, raw_link in dep_map("tasks").items():
        link = dep_link("tasks", tid, raw_link)
        if link.get("parent_id") is not None:
            if not isinstance(link["parent_id"], str):
                raise TypeError(
                    f"packet dependencies 'tasks' entry {tid!r} "
                    "parent_id must be a string or None"
                )
            dep_lines.append(f"  - task {tid} is a subtask of {link['parent_id']}")
        for dep in dep_list("tasks", tid, link.get("depends_on", [])):
            dep_lines.append(f"  - task {tid} depends on {dep}")
    for tid, served in dep_map("task_serves").items():
        for target in dep_list("task_serves", tid, served):
            dep_lines.append(f"  - task {tid} serves {target}")
    for did, raw_link in dep_map("decisions").items():
        link = dep_link("decisions", did, raw_link)
        if link.get("supersedes") is not None and not isinstance(
            link["supersedes"], str
        ):
            raise TypeError(
                f"packet dependencies 'decisions' entry {did!r} "
                "supersedes must be a string or None"
            )
        # A None link is no link: rendering it fabricated a
        # supersession of an entity literally named None.
        if link.get("supersedes") is not None:
            dep_lines.append(f"  - decision {did} supersedes {link['supersedes']}")
    for did, claim_ids in dep_map("decision_claims").items():
        for cid in dep_list("decision_claims", did, claim_ids):
            dep_lines.append(f"  - decision {did} rests on claim {cid}")
    for cid, predecessor in dep_map("claim_supersession").items():
        if predecessor is not None:
            dep_lines.append(f"  - claim {cid} supersedes {predecessor}")
    lines.append("Dependencies:")
    lines.extend(dep_lines or ["  (none)"])
    lines.append("Known errors:")
    if not items("known_errors"):
        lines.append("  (none)")
    for err in items("known_errors"):
        if err.get("kind") == "blocked_task":
            lines.append(
                f"  - [blocked task {err.get('id', '')}] {err.get('title', '')}"
            )
        elif err.get("kind") == "invalidated_assumption":
            lines.append(
                f"  - [invalidated assumption {err.get('id', '')}] "
                f"{err.get('text', '')}"
            )
        elif err.get("kind") == "failed_verification":
            lines.append(
                f"  - [failed verification {err.get('id', '')}] "
                f"{err.get('check', '')} on {err.get('subject_kind', '')} "
                f"{err.get('subject_id', '')}"
                + (f": {err['detail']}" if err.get("detail") else "")
            )
        elif err.get("kind") == "rejected_proposal":
            lines.append(
                f"  - [rejected proposal seq {err.get('seq', '?')} "
                f"by {err.get('actor', '')}] {err.get('note', '')}"
            )
        else:
            # Unknown kinds render under their own name; the old
            # fallthrough mislabeled every one a rejected proposal.
            detail = err.get("text") or err.get("title") or err.get("note") or ""
            lines.append(
                f"  - [{err.get('kind', 'unknown_error')} {err.get('id', '')}] {detail}"
            )
    if items("stale_evidence"):
        lines.append("Stale evidence:")
        for eid in items("stale_evidence"):
            lines.append(f"  - {eid}")
    if items("reverification_triggers"):
        lines.append("Reverification triggers:")
        for trigger in items("reverification_triggers"):
            # The ids are the actionable part: without them a text
            # successor cannot see what to re-verify, what is
            # missing, or which decisions rest on the subject.
            extras = ""
            if trigger.get("evidence_ids"):
                extras += f" (evidence: {id_list(trigger['evidence_ids'])})"
            if trigger.get("missing_evidence_ids"):
                extras += (
                    f" (missing evidence: {id_list(trigger['missing_evidence_ids'])})"
                )
            if trigger.get("missing_claim_ids"):
                extras += f" (missing claims: {id_list(trigger['missing_claim_ids'])})"
            if trigger.get("dead_claim_ids"):
                extras += f" (dead claims: {id_list(trigger['dead_claim_ids'])})"
            if trigger.get("challenged_by"):
                extras += f" (challenged by: {trigger['challenged_by']})"
            if trigger.get("decision_ids"):
                extras += f" (decisions: {id_list(trigger['decision_ids'])})"
            lines.append(
                f"  - [{trigger.get('subject_kind', '')} "
                f"{trigger.get('subject_id', '')}] {trigger.get('reason', '')}"
                f"{extras}"
            )
    if "transactions" in packet:
        lines.append("Transactions:")
        if not items("transactions"):
            lines.append("  (none)")
        for tx in items("transactions"):
            # Payload, idempotency key, and receipt are what a
            # successor needs to reconcile instead of re-executing;
            # rendering only id, kind, and status dropped exactly
            # those. JSON with sorted keys keeps it deterministic.
            import json as _json

            extras = ""
            if tx.get("payload") is not None:
                extras += " payload " + _json.dumps(
                    tx["payload"], sort_keys=True, default=str
                )
            if tx.get("idempotency_key"):
                extras += f" idempotency_key {tx['idempotency_key']}"
            if tx.get("receipt") is not None:
                extras += " receipt " + _json.dumps(
                    tx["receipt"], sort_keys=True, default=str
                )
            lines.append(
                f"  - [{tx.get('tx_id', tx.get('id', ''))}, "
                f"{tx.get('kind', '')}, {tx.get('status', '')}]{extras}"
            )
    if items("next_actions"):
        lines.append("Next actions:")
        for action in items("next_actions"):
            lines.append(f"  - {action}")
    lines.append(f"Next action: {packet.get('next_action') or 'none recorded'}")

    # One line per item, enforced at the boundary: a field carrying
    # embedded newlines (objective, decision text, a next action)
    # used to render extra lines indistinguishable from real
    # section headers and items, so stored text could spoof the
    # packet structure a successor reads. Flatten every line;
    # splitlines also covers CR, VT, FF, NEL, and U+2028/U+2029.
    def escape_controls(line: str) -> str:
        # ANSI escapes and other control characters survive line
        # flattening: an objective carrying ESC[2K ESC[1G erases and
        # rewrites the line a terminal successor reads. Escape
        # C0/C1/DEL and bidi controls visibly instead of dropping
        # them, so the attempt stays on the record; tab flattens
        # to a space like the line breaks.
        out: list[str] = []
        for ch in line:
            code = ord(ch)
            if ch == "\t":
                out.append(" ")
            elif code < 0x20 or 0x7F <= code <= 0x9F:
                out.append(f"\\x{code:02x}")
            elif 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069:
                out.append(f"\\u{code:04x}")
            elif _is_default_ignorable(code):
                # Zero-width and other default-ignorable format
                # characters make distinct ids render identically
                # (e1 vs e1 + U+200B): a citation could point at
                # the unaudited record while reading as the
                # audited one. Escape them visibly everywhere.
                out.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
            else:
                out.append(ch)
        return "".join(out)

    lines = [escape_controls(" ".join(line.splitlines())) for line in lines]
    return "\n".join(lines) + "\n"
