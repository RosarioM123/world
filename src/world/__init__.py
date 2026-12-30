"""WORLD v0.1: a minimal, verifiable work-state primitive.

A :class:`~world.core.World` is a named, durable unit of work: an opaque JSON
document whose every change is judged by optional invariants, with every
verdict (COMMITTED or REJECTED) appended to a hash-chained log.
"""

from . import (
    actors,
    adapters,
    benchmarks,
    contracts,
    ed25519,
    kernel,
    fieldcrypto,
    memory,
    routing,
    signed_events,
)
from .core import (
    RESERVED_TRUST_KEYS,
    ConflictError,
    IdempotencyConflictError,
    InvariantViolation,
    RedactedError,
    ReservedKeyError,
    World,
)
from .handoff import (
    AgentState,
    Artifact,
    Claim,
    Decision,
    Evidence,
    Source,
    Task,
    VerificationResult,
    content_hash_for,
    continuation_packet,
    load_state,
    packet_from_state,
    render_packet_text,
    save_state,
)
from .impact import (
    challenge_evidence,
    dependency_graph,
    impact_of_claim,
    impact_of_evidence,
    impact_of_source,
)
from .provenance import (
    classify_evidence,
    decisions_for_evidence,
    decisions_for_source,
    evidence_for_assumption,
    explain_decision,
    reconstruct_provenance,
    state_diff,
    unsupported_conclusions,
)
from .research import (
    HUMAN_REVIEWER_ACTOR,
    affected_by_evidence,
    approve_decision,
    new_research_project,
    thesis_challenge_report,
)

__version__ = "0.1.0"

__all__ = [
    "HUMAN_REVIEWER_ACTOR",
    "RESERVED_TRUST_KEYS",
    "AgentState",
    "Artifact",
    "Claim",
    "ConflictError",
    "Decision",
    "Evidence",
    "IdempotencyConflictError",
    "InvariantViolation",
    "RedactedError",
    "ReservedKeyError",
    "Source",
    "Task",
    "VerificationResult",
    "World",
    "__version__",
    "actors",
    "adapters",
    "affected_by_evidence",
    "approve_decision",
    "benchmarks",
    "challenge_evidence",
    "classify_evidence",
    "content_hash_for",
    "continuation_packet",
    "contracts",
    "kernel",
    "decisions_for_evidence",
    "decisions_for_source",
    "dependency_graph",
    "ed25519",
    "evidence_for_assumption",
    "explain_decision",
    "fieldcrypto",
    "impact_of_claim",
    "impact_of_evidence",
    "impact_of_source",
    "load_state",
    "memory",
    "new_research_project",
    "packet_from_state",
    "reconstruct_provenance",
    "render_packet_text",
    "routing",
    "save_state",
    "signed_events",
    "state_diff",
    "thesis_challenge_report",
    "unsupported_conclusions",
]
