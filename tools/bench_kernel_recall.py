"""Recall benchmark: hash embedder vs free local semantic stack.

Labeled paraphrase queries whose wording deliberately avoids the
stored fact's keywords, so lexical matching alone cannot win.
Reports recall@1 and recall@3 for each stack. Run:

    pip install 'world-engine[local]'
    python tools/bench_kernel_recall.py
"""

from __future__ import annotations

import sys
import tempfile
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
]


def bench(embedder, reranker=None) -> tuple[float, float]:
    with tempfile.TemporaryDirectory() as tmp:
        store = MemoryStore(Path(tmp) / "m.db", embedder=embedder)
        for predicate, text in FACTS:
            store.remember("project", predicate, predicate, text)
        hit1 = hit3 = 0
        for query, expected in QUERIES:
            hits = store.recall(query, limit=3, reranker=reranker)
            predicates = [h.fact.predicate for h in hits]
            hit1 += bool(predicates and predicates[0] == expected)
            hit3 += expected in predicates
        store.close()
    return hit1 / len(QUERIES), hit3 / len(QUERIES)


def main() -> None:
    r1, r3 = bench(HashEmbedder())
    print(f"hash embedder + lexical rerank : recall@1={r1:.2f} recall@3={r3:.2f}")
    try:
        from world.local_models import free_local_stack

        embedder, reranker = free_local_stack()
    except (ImportError, OSError) as exc:
        print(f"local stack unavailable: {exc}")
        return
    r1, r3 = bench(embedder)
    print(f"BGE-small, lexical rerank      : recall@1={r1:.2f} recall@3={r3:.2f}")
    r1, r3 = bench(embedder, reranker)
    print(f"BGE-small + MiniLM reranker    : recall@1={r1:.2f} recall@3={r3:.2f}")


if __name__ == "__main__":
    main()
