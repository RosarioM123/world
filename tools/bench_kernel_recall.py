"""Recall benchmark: hash embedder vs free local semantic stack.

Labeled paraphrase queries whose wording deliberately avoids the
stored fact's keywords, so lexical matching alone cannot win.
Reports recall@1, recall@3, recall@5, MRR, and mean recall latency
for each stack. Run:

    pip install 'world-engine[local]'
    python tools/bench_kernel_recall.py [--hash-only] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from world.memory import HashEmbedder, MemoryStore

FACTS = [
    ("url_style", "Web addresses use lowercase words joined by hyphens."),
    ("deploy", "Deployments happen on Friday afternoons after review."),
    ("db", "The canonical store is a single SQLite file per project."),
    ("auth", "Sign-in uses emailed one-time codes, never passwords."),
    ("pricing", "The free tier includes three projects and no card."),
    ("backup", "Snapshots are copied to object storage every night."),
    ("oncall", "The pager rotates weekly among the backend engineers."),
    ("search", "Full-text lookup runs on FTS5 with BM25 ranking."),
    ("models", "Cheap tiers run first and escalate only on failure."),
    ("memory", "Old beliefs are superseded, never edited or deleted."),
    ("ci", "Continuous integration runs the full suite on every push."),
    ("secrets", "API keys live in the environment, never in the repo."),
    ("retries", "Transient failures retry twice with exponential backoff."),
    ("cache", "Rendered pages are cached at the edge for an hour."),
    ("migrations", "Schema changes ship as numbered migration files."),
    ("logging", "Structured logs carry a request id on every line."),
    ("feature_flags", "New behavior hides behind a flag until rollout."),
    ("rate_limit", "Clients get sixty requests per minute per address."),
    ("timezone", "All stored timestamps are UTC; display converts locally."),
    ("accessibility", "Every interactive element is keyboard reachable."),
    ("offline", "The mobile app queues writes while disconnected."),
    ("billing_cycle", "Invoices are issued on the first of each month."),
    ("support_hours", "Support answers within one business day."),
    ("data_retention", "Deleted accounts purge personal data after thirty days."),
    ("versioning", "The public API versions in the URL path."),
    ("testing", "Contract tests pin the provider response shapes."),
    ("monitoring", "Dashboards alert on error budget burn rate."),
    ("rollback", "A bad release rolls back by redeploying the prior tag."),
    ("onboarding", "New hires pair with a buddy for the first month."),
    ("docs_style", "Guides open with a runnable example, then explain."),
]

# (query, expected predicate) - paraphrases, minimal keyword overlap.
QUERIES = [
    ("how are titles formatted in links", "url_style"),
    ("when do releases go live", "deploy"),
    ("where does the source of truth live", "db"),
    ("how do users log in", "auth"),
    ("what do I get without paying", "pricing"),
    ("how are copies kept safe overnight", "backup"),
    ("who gets paged for incidents", "oncall"),
    ("how does keyword lookup rank results", "search"),
    ("when does it switch to a stronger model", "models"),
    ("what happens to outdated facts", "memory"),
    ("what runs on each push to verify changes", "ci"),
    ("where do credentials belong", "secrets"),
    ("how are momentary errors handled", "retries"),
    ("why is the page fast on repeat visits", "cache"),
    ("how does the database schema evolve", "migrations"),
    ("how do we trace one request across services", "logging"),
    ("how is unfinished work kept dark", "feature_flags"),
    ("what throttles abusive clients", "rate_limit"),
    ("in what zone are times saved", "timezone"),
    ("can everything be driven without a mouse", "accessibility"),
    ("what happens to edits with no connection", "offline"),
    ("when are bills sent", "billing_cycle"),
    ("how fast does help respond", "support_hours"),
    ("when is personal information erased", "data_retention"),
    ("how are breaking interface changes handled", "versioning"),
    ("what keeps external integrations from drifting", "testing"),
    ("what pages us before users notice", "monitoring"),
    ("how do we undo a broken deploy", "rollback"),
    ("how do new teammates get started", "onboarding"),
    ("what do tutorials start with", "docs_style"),
]


def bench(embedder, reranker=None) -> dict[str, float]:
    """Recall metrics over the labeled paraphrase set.

    Returns recall@1/@3/@5, mean reciprocal rank, and mean recall
    latency in milliseconds (store build excluded).
    """
    with tempfile.TemporaryDirectory() as tmp:
        store = MemoryStore(Path(tmp) / "m.db", embedder=embedder)
        for predicate, text in FACTS:
            store.remember("project", predicate, predicate, text)
        hits_at = {1: 0, 3: 0, 5: 0}
        reciprocal_rank = 0.0
        started = time.perf_counter()
        for query, expected in QUERIES:
            hits = store.recall(query, limit=5, reranker=reranker)
            predicates = [h.fact.predicate for h in hits]
            for k in hits_at:
                hits_at[k] += expected in predicates[:k]
            if expected in predicates:
                reciprocal_rank += 1.0 / (predicates.index(expected) + 1)
        elapsed_ms = (time.perf_counter() - started) * 1000
        store.close()
    n = len(QUERIES)
    return {
        "recall@1": hits_at[1] / n,
        "recall@3": hits_at[3] / n,
        "recall@5": hits_at[5] / n,
        "mrr": reciprocal_rank / n,
        "mean_latency_ms": elapsed_ms / n,
        "queries": float(n),
    }


def _format(label: str, metrics: dict[str, float]) -> str:
    return (
        f"{label:<32} recall@1={metrics['recall@1']:.2f} "
        f"recall@3={metrics['recall@3']:.2f} "
        f"recall@5={metrics['recall@5']:.2f} "
        f"mrr={metrics['mrr']:.2f} "
        f"latency={metrics['mean_latency_ms']:.1f}ms/query"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--hash-only", action="store_true",
        help="skip the local ONNX stack (no downloads)",
    )
    parser.add_argument(
        "--json", action="store_true", help="emit metrics as JSON"
    )
    args = parser.parse_args(argv)

    results: dict[str, dict[str, float]] = {
        "hash+lexical": bench(HashEmbedder()),
    }
    if not args.hash_only:
        try:
            from world.local_models import free_local_stack

            embedder, reranker = free_local_stack()
            embedder.ensure_loaded()
            reranker.ensure_loaded()
        except (ImportError, OSError) as exc:
            print(f"local stack unavailable: {exc}", file=sys.stderr)
        else:
            results["bge+lexical"] = bench(embedder)
            results["bge+minilm"] = bench(embedder, reranker)

    if args.json:
        print(json.dumps(results, indent=2, sort_keys=True))
    else:
        labels = {
            "hash+lexical": "hash embedder + lexical rerank",
            "bge+lexical": "BGE-small, lexical rerank",
            "bge+minilm": "BGE-small + MiniLM reranker",
        }
        for key, metrics in results.items():
            print(_format(labels[key], metrics))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
