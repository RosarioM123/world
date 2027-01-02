"""Cost/latency model routing spec (Bao-inspired kernel layer).

World does not call any model provider. This module is the decision
layer a kernel sits on: given a task profile and a table of model
tiers, pick the cheapest/fastest tier that clears the capability bar,
and produce an escalation ladder when confidence is low.

Prices and latencies in :data:`DEFAULT_TIERS` are *relative,
illustrative placeholders*, not provider quotes. Callers must supply
current pricing/latency for their own accounts; routing quality is
only as honest as the table fed in.
"""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass, field


def _is_finite_number(value: object) -> bool:
    """Finite int/float, bool excluded, huge ints rejected cleanly.

    math.isfinite(10**400) raises OverflowError converting to
    float, so a huge int crashed validation instead of failing it.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(_plain_number(value))
    except OverflowError:
        return False


def _plain_number(value: float) -> int | float:
    """Stored numeric value, bypassing subclass overrides.

    A float subclass with lying __mul__ validated at its real cost
    and then estimated at the lie, routing on prices nobody set.
    """
    if isinstance(value, float):
        return float.__float__(value)
    return int.__int__(value)

@dataclass(frozen=True)
class ModelTier:
    """One routable model. Capability is a 0-100 caller-scored scale."""

    name: str
    cost_per_1k_input: float
    cost_per_1k_output: float
    p50_latency_ms: float
    capability: float
    max_context_tokens: int = 200_000

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("tier name must not be empty")
        # Canonicalize identity: " a" and "a " are one tier, not two
        # tiers that shadow each other in name-keyed executor maps.
        # NFC + drop format chars: "é" composed vs decomposed and
        # "a" vs "a\u200b" are one visible identity, not two tiers.
        canonical = "".join(
            ch
            for ch in unicodedata.normalize("NFC", self.name)
            if unicodedata.category(ch) not in ("Cf", "Cc")
        ).strip()
        if not canonical.strip("\u2800\u3164\uffa0"):
            raise ValueError("tier name must not be empty")
        object.__setattr__(self, "name", canonical)
        for label, value in (
            ("cost_per_1k_input", self.cost_per_1k_input),
            ("cost_per_1k_output", self.cost_per_1k_output),
            ("p50_latency_ms", self.p50_latency_ms),
        ):
            if not _is_finite_number(value) or _plain_number(value) < 0:
                raise ValueError(f"{label} must be finite and >= 0")
        if not _is_finite_number(self.capability) or not (
            0 <= _plain_number(self.capability) <= 100
        ):
            raise ValueError("capability must be in [0, 100]")
        if isinstance(self.max_context_tokens, bool) or (
            not isinstance(self.max_context_tokens, int)
            or int.__int__(self.max_context_tokens) <= 0
        ):
            raise ValueError("max_context_tokens must be a positive int")
        for label in (
            "cost_per_1k_input",
            "cost_per_1k_output",
            "p50_latency_ms",
            "capability",
        ):
            object.__setattr__(
                self, label, float(_plain_number(getattr(self, label)))
            )
        object.__setattr__(
            self, "max_context_tokens", int.__int__(self.max_context_tokens)
        )

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        for label, value in (
            ("input_tokens", input_tokens),
            ("output_tokens", output_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(  # noqa: TRY004 - layer validation
                    f"{label} must be an int >= 0"
                )
            if int.__int__(value) < 0:
                raise ValueError("token counts must be >= 0")
            if int.__int__(value) > 10**15:
                # Beyond any real context window; also keeps the
                # float cost math from OverflowError on huge ints.
                raise ValueError(f"{label} is implausibly large")
        input_tokens = int.__int__(input_tokens)
        output_tokens = int.__int__(output_tokens)
        return (
            input_tokens / 1000 * self.cost_per_1k_input
            + output_tokens / 1000 * self.cost_per_1k_output
        )


@dataclass(frozen=True)
class TaskProfile:
    """What a unit of work needs. Hard constraints filter tiers out."""

    min_capability: float = 0.0
    est_input_tokens: int = 2_000
    est_output_tokens: int = 500
    max_latency_ms: float | None = None
    max_cost: float | None = None
    # 0 = cheapest wins, 1 = fastest wins.
    latency_weight: float = 0.35

    def __post_init__(self) -> None:
        if not _is_finite_number(self.min_capability) or not (
            0 <= _plain_number(self.min_capability) <= 100
        ):
            raise ValueError("min_capability must be in [0, 100]")
        for label, value in (
            ("est_input_tokens", self.est_input_tokens),
            ("est_output_tokens", self.est_output_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or int.__int__(value) < 0:
                raise ValueError(f"{label} must be an int >= 0")
            if int.__int__(value) > 10**15:
                # Same cap estimate_cost enforces: a profile that
                # constructs must not crash every Router call.
                raise ValueError(f"{label} is implausibly large")
        for label, cap in (
            ("max_latency_ms", self.max_latency_ms),
            ("max_cost", self.max_cost),
        ):
            if cap is not None and (
                not _is_finite_number(cap) or _plain_number(cap) < 0
            ):
                raise ValueError(f"{label} must be finite and >= 0")
        if not _is_finite_number(self.latency_weight) or not (
            0.0 <= _plain_number(self.latency_weight) <= 1.0
        ):
            raise ValueError("latency_weight must be in [0, 1]")
        object.__setattr__(
            self, "min_capability", float(_plain_number(self.min_capability))
        )
        object.__setattr__(
            self, "est_input_tokens", int.__int__(self.est_input_tokens)
        )
        object.__setattr__(
            self, "est_output_tokens", int.__int__(self.est_output_tokens)
        )
        for label in ("max_latency_ms", "max_cost"):
            cap = getattr(self, label)
            if cap is not None:
                object.__setattr__(self, label, float(_plain_number(cap)))
        object.__setattr__(
            self, "latency_weight", float(_plain_number(self.latency_weight))
        )


@dataclass(frozen=True)
class RouteDecision:
    tier: ModelTier
    est_cost: float
    est_latency_ms: float
    score: float
    reasons: tuple[str, ...]
    rejected: dict[str, str] = field(default_factory=dict)


# Relative placeholders only (see module docstring): a small/fast tier,
# a mid tier, and a frontier tier, in the shape of Haiku/Sonnet/Opus.
DEFAULT_TIERS: tuple[ModelTier, ...] = (
    ModelTier("small-fast", 0.25, 1.25, 600, 55),
    ModelTier("mid", 3.0, 15.0, 1_800, 80),
    ModelTier("frontier", 15.0, 75.0, 4_500, 95),
)


class NoRouteError(RuntimeError):
    """No tier satisfies the task's hard constraints."""


class Router:
    def __init__(self, tiers: tuple[ModelTier, ...] = DEFAULT_TIERS) -> None:
        # Freeze caller sequences: mutating the list after Router()
        # must not silently change routing, and non-tier elements
        # fail here instead of mid-route with AttributeError.
        if isinstance(tiers, (str, bytes, dict, set, frozenset)):
            raise ValueError(  # noqa: TRY004 - layer validation
                "Router tiers must be ModelTier values"
            )
        try:
            tiers = tuple(tiers)
        except TypeError:
            raise ValueError(
                "Router tiers must be ModelTier values"
            ) from None
        if not all(isinstance(tier, ModelTier) for tier in tiers):
            raise ValueError("Router tiers must be ModelTier values")
        if not tiers:
            raise ValueError("Router needs at least one tier")
        names = [tier.name for tier in tiers]
        if len(set(names)) != len(names):
            # Rejection reasons and executor maps are keyed by tier
            # name; duplicates would silently shadow each other.
            raise ValueError(f"tier names must be unique, got {names}")
        self.tiers = tiers

    def _eligible(
        self, task: TaskProfile
    ) -> tuple[list[tuple[ModelTier, float]], dict[str, str]]:
        if not isinstance(task, TaskProfile):
            raise ValueError(  # noqa: TRY004 - layer validation
                "task must be a TaskProfile"
            )
        ok: list[tuple[ModelTier, float]] = []
        rejected: dict[str, str] = {}
        for tier in self.tiers:
            cost = tier.estimate_cost(task.est_input_tokens, task.est_output_tokens)
            if not _is_finite_number(tier.capability) or not _is_finite_number(
                tier.p50_latency_ms
            ):
                # A tier mutated after construction to NaN passed
                # every comparison (all False) and routed past
                # the capability bar.
                rejected[tier.name] = "capability/latency is not finite"
            elif not _is_finite_number(cost):
                # Finite per-1k prices can still overflow to inf at
                # huge token counts; inf/inf made the normalized
                # score NaN and sort order picked the inf tier.
                rejected[tier.name] = "est cost overflowed to infinity"
            elif cost < 0:
                # A subclass overriding estimate_cost to a negative
                # number routed straight through max_cost caps.
                rejected[tier.name] = "est cost is negative"
            elif tier.capability < task.min_capability:
                rejected[tier.name] = (
                    f"capability {tier.capability} < {task.min_capability}"
                )
            elif (
                task.est_input_tokens + task.est_output_tokens
                > tier.max_context_tokens
            ):
                # The window must hold prompt plus completion; checking
                # input alone routes tasks that overflow mid-generation.
                rejected[tier.name] = (
                    f"input+output {task.est_input_tokens + task.est_output_tokens}"
                    f" exceeds context window {tier.max_context_tokens}"
                )
            elif task.max_latency_ms is not None and (
                tier.p50_latency_ms > task.max_latency_ms
            ):
                rejected[tier.name] = (
                    f"p50 {tier.p50_latency_ms}ms > {task.max_latency_ms}ms"
                )
            elif task.max_cost is not None and cost > task.max_cost:
                rejected[tier.name] = f"est cost {cost:.4f} > {task.max_cost}"
            else:
                ok.append((tier, cost))
        return ok, rejected

    def route(self, task: TaskProfile) -> RouteDecision:
        """Pick the eligible tier minimizing weighted cost+latency.

        Cost and latency are normalized against the most expensive /
        slowest *eligible* tier, so the score is comparable within a
        single decision, not across decisions.
        """
        eligible, rejected = self._eligible(task)
        if not eligible:
            raise NoRouteError(f"no tier satisfies task; rejected={rejected}")
        max_cost = max(cost for _, cost in eligible) or 1.0
        max_lat = max(t.p50_latency_ms for t, _ in eligible) or 1.0
        scored = []
        for tier, cost in eligible:
            score = (1 - task.latency_weight) * (cost / max_cost) + (
                task.latency_weight * (tier.p50_latency_ms / max_lat)
            )
            scored.append((score, tier, cost))
        # Tie-break like escalation_ladder: equal scores (every free
        # tier at latency_weight=0 scores 0) must pick the cheapest,
        # least-capable, fastest tier, not the alphabetically first
        # name, which routed free work to free-frontier.
        scored.sort(
            key=lambda item: (
                item[0],
                item[2],
                item[1].capability,
                item[1].p50_latency_ms,
                item[1].name,
            )
        )
        score, tier, cost = scored[0]
        reasons = (
            f"capability {tier.capability} >= {task.min_capability}",
            f"est cost {cost:.4f}, p50 {tier.p50_latency_ms:.0f}ms",
            (
                f"lowest weighted score {score:.3f} "
                f"(latency_weight={task.latency_weight})"
            ),
        )
        return RouteDecision(
            tier=tier,
            est_cost=cost,
            est_latency_ms=tier.p50_latency_ms,
            score=score,
            reasons=reasons,
            rejected=rejected,
        )

    def explain(self, task: TaskProfile) -> list[dict[str, object]]:
        """Every tier scored or rejected, in table order.

        route() names only the winner; operators debugging a route
        need the full table (what each tier would cost, why it was
        filtered out) without re-deriving the normalization.
        """
        eligible, rejected = self._eligible(task)
        costs = {tier.name: cost for tier, cost in eligible}
        max_cost = max(costs.values(), default=0.0) or 1.0
        max_lat = max(
            (t.p50_latency_ms for t, _ in eligible), default=0.0
        ) or 1.0
        rows: list[dict[str, object]] = []
        for tier in self.tiers:
            if tier.name in rejected:
                raw_cost = tier.estimate_cost(
                    task.est_input_tokens, task.est_output_tokens
                )
                rows.append({
                    "tier": tier.name,
                    "eligible": False,
                    # An overflowed tier's cost is inf; emitting it
                    # makes the row non-JSON (bare Infinity).
                    "est_cost": (
                        raw_cost if math.isfinite(raw_cost) else None
                    ),
                    "est_latency_ms": tier.p50_latency_ms,
                    "capability": tier.capability,
                    "score": None,
                    "rejection": rejected[tier.name],
                })
            else:
                cost = costs[tier.name]
                score = (1 - task.latency_weight) * (cost / max_cost) + (
                    task.latency_weight
                    * (tier.p50_latency_ms / max_lat)
                )
                rows.append({
                    "tier": tier.name,
                    "eligible": True,
                    "est_cost": cost,
                    "est_latency_ms": tier.p50_latency_ms,
                    "capability": tier.capability,
                    "score": score,
                    "rejection": None,
                })
        return rows

    def escalation_ladder(self, task: TaskProfile) -> tuple[ModelTier, ...]:
        """Eligible tiers cheapest-first: try, verify, escalate on failure.

        This is the locked-spec builder loop: run the cheapest tier
        that clears the bar, check the contract tests, and only pay
        for the next tier when the cheaper one actually fails.
        """
        eligible, rejected = self._eligible(task)
        if not eligible:
            raise NoRouteError(f"no tier satisfies task; rejected={rejected}")
        # Equal-cost tiers (every free tier costs 0) escalate by
        # capability, then latency, then name: cheapest-first alone
        # would try a frontier free model before a small one whenever
        # the caller listed them in that order.
        return tuple(
            tier
            for tier, _ in sorted(
                eligible,
                key=lambda item: (
                    item[1],
                    item[0].capability,
                    item[0].p50_latency_ms,
                    item[0].name,
                ),
            )
        )
