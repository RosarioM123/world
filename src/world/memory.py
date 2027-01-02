"""Bitemporal memory with hybrid retrieval (Bao-inspired kernel layer).

Facts carry two time axes:

- **Valid time** (``valid_from``/``valid_to``): when the fact was true
  in the world.
- **Recorded time** (``recorded_at``/``superseded_at``): when this
  store believed it. Writing a new fact for the same
  ``(subject, predicate)`` supersedes the old one *at write time* by
  stamping ``superseded_at``; the old row is never edited or deleted,
  so "what did we believe last Tuesday about March?" stays answerable.

Every write is appended to a SHA-256 hash-chained ledger in the same
SQLite file (same tamper-evidence pattern as ``world.core``), so
silent edits to history break :meth:`MemoryStore.verify_ledger`.

Retrieval is hybrid: SQLite FTS5 (BM25) plus vector cosine over
int8-quantized embeddings, fused with reciprocal rank fusion (RRF),
then passed through a reranker hook. World ships no embedding or
rerank model: callers inject an embedder (e.g. EmbeddingGemma-300M
truncated to 256 dims) and optionally a small-model reranker (e.g.
Haiku). The built-in :class:`HashEmbedder` is a deterministic
stand-in for tests and offline use, not a semantic model.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import struct
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self

EMBEDDING_DIM = 256
RRF_K = 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    text TEXT NOT NULL,
    valid_from REAL NOT NULL,
    valid_to REAL,
    recorded_at REAL NOT NULL,
    superseded_at REAL,
    supersedes_id INTEGER REFERENCES facts(id),
    embedding BLOB,
    embedding_scale REAL
);
CREATE INDEX IF NOT EXISTS facts_subject_predicate
    ON facts(subject, predicate);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(text, subject, predicate);
CREATE TABLE IF NOT EXISTS memory_ledger (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    event TEXT NOT NULL,
    payload TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
"""

_GENESIS = hashlib.sha256(b"world-memory-genesis").hexdigest()


def _tokens(text: str) -> list[str]:
    """Unicode word tokens: accented and CJK text must tokenize too.

    An ASCII-only pattern silently dropped every non-ASCII word, so
    non-English facts were invisible to FTS and the hash embedder
    and could only surface through a semantic embedder.
    """
    return re.findall(r"[^\W_]+", text.lower())


def _require_text(label: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must not be empty")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        # Raw codec errors named no field and escaped callers
        # catching ValueError like every other invalid field.
        raise ValueError(
            f"{label} must not contain lone surrogates"
        ) from None


def _canonical_id(label: str, value: str) -> str:
    """Subject/predicate identity: padding is not a new belief key.

    " alice " written and "alice" read were different subjects, so
    the supersede chain split across spellings and current()
    missed the fact. Canonicalize on every write and read.
    """
    _require_text(label, value)
    # NFC plus dropping format/control characters, mirroring
    # routing's tier-name canonicalization: composed/decomposed
    # accents and zero-width spellings are the same subject, not
    # a split belief chain.
    canonical = "".join(
        ch
        for ch in unicodedata.normalize("NFC", value.strip())
        if unicodedata.category(ch) not in ("Cf", "Cc")
    ).strip()
    _require_text(label, canonical)
    return canonical


def _require_finite_time(label: str, value: float) -> None:
    # math.isfinite on a huge int raises OverflowError instead of
    # returning False; bound ints before the float check.
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or (isinstance(value, int) and abs(value) > 10**15)
        or not math.isfinite(value)
    ):
        raise ValueError(f"{label} must be finite")


def _is_finite_number(value: object) -> bool:
    """Finite int/float, bool excluded, huge ints rejected cleanly.

    math.isfinite(10**400) raises OverflowError converting to
    float, so embedding validation crashed instead of failing.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int) and abs(value) > 10**15:
        return False
    return math.isfinite(value)


class Embedder(Protocol):
    def embed(self, text: str) -> Sequence[float]: ...


class HashEmbedder:
    """Deterministic signed token-hashing embedder (test/offline stand-in)."""

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        if (
            isinstance(dim, bool)
            or not isinstance(dim, int)
            or not 0 < dim <= 65_536
        ):
            # An uncapped dim allocates that many floats per embed.
            raise ValueError("dim must be a positive int <= 65536")
        self.dim = dim

    def embed(self, text: str) -> list[float]:
        if not isinstance(text, str):
            raise ValueError("text must be a string")  # noqa: TRY004
        vec = [0.0] * self.dim
        for token in _tokens(text):
            digest = hashlib.sha256(token.encode()).digest()
            idx = int.from_bytes(digest[:4], "big") % self.dim
            vec[idx] += 1.0 if digest[4] % 2 == 0 else -1.0
        return vec


def quantize_embedding(
    vec: Sequence[float], dim: int = EMBEDDING_DIM
) -> tuple[bytes, float]:
    """L2-normalize, truncate/pad to ``dim``, quantize to int8.

    Returns ``(packed_int8_bytes, scale)``; dequantize with
    ``value * scale``. Truncation is how Matryoshka-style embeddings
    (e.g. EmbeddingGemma) are shortened, hence truncate, not project.
    """
    if (
        isinstance(dim, bool)
        or not isinstance(dim, int)
        or not 0 < dim <= 65_536
    ):
        raise ValueError("dim must be a positive int <= 65536")
    if isinstance(vec, (str, bytes, dict)):
        # A dict iterates its keys: quantizing {1: "a", 2: "b"}
        # silently built a vector from the keys.
        raise ValueError(  # noqa: TRY004 - layer validation
            "cannot quantize an empty embedding"
        )
    vec = list(vec)  # generators from embedders are valid vectors
    if not vec:
        raise ValueError("cannot quantize an empty embedding")
    if any(not _is_finite_number(v) for v in vec):
        raise ValueError("embedding values must be finite numbers")
    values = [float(v) for v in vec[:dim]] + [0.0] * max(
        0, dim - len(vec)
    )
    # Scale by the peak before squaring: finite-but-huge values
    # (1e308) square to inf, the norm becomes inf, and every
    # component silently quantizes to zero.
    peak0 = max((abs(v) for v in values), default=0.0)
    if peak0 > 0:
        values = [v / peak0 for v in values]
    norm = math.sqrt(sum(v * v for v in values)) or 1.0
    values = [v / norm for v in values]
    peak = max((abs(v) for v in values), default=0.0) or 1.0
    scale = peak / 127.0
    packed = struct.pack(
        f"{dim}b", *[max(-127, min(127, round(v / scale))) for v in values]
    )
    return packed, scale


def _dequantize(packed: bytes, scale: float) -> list[float]:
    if not isinstance(packed, (bytes, bytearray)) or not _is_finite_number(
        scale
    ):
        # A corrupt stored row (text embedding, NULL scale) crashed
        # recall/export with TypeError; name the corruption.
        raise ValueError(
            "stored embedding is corrupt: expected bytes and a "
            "finite embedding_scale"
        )
    return [v * scale for v in struct.unpack(f"{len(packed)}b", packed)]


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    # Scale by each vector's peak first: finite-but-huge components
    # (1e308) square to inf and inf/inf is NaN, which recall read
    # as "not relevant"; tiny components underflow to a 0 norm.
    peak_a = max((abs(x) for x in a), default=0.0)
    peak_b = max((abs(y) for y in b), default=0.0)
    if peak_a == 0.0 or peak_b == 0.0:
        return 0.0
    sa = [x / peak_a for x in a]
    sb = [y / peak_b for y in b]
    dot = sum(x * y for x, y in zip(sa, sb, strict=False))
    na = math.sqrt(sum(x * x for x in sa)) or 1.0
    nb = math.sqrt(sum(y * y for y in sb)) or 1.0
    return dot / (na * nb)


@dataclass(frozen=True)
class Fact:
    id: int
    subject: str
    predicate: str
    object: str
    text: str
    valid_from: float
    valid_to: float | None
    recorded_at: float
    superseded_at: float | None
    supersedes_id: int | None


@dataclass(frozen=True)
class RecallHit:
    fact: Fact
    score: float  # RRF score (pre-rerank)
    fts_rank: int | None
    vector_rank: int | None


# Reranker hook: given the query and fused hits, return fact ids in
# preferred order. A small-model reranker (e.g. Haiku) plugs in here.
Reranker = Callable[[str, list[RecallHit]], list[int]]


def _lexical_rerank(query: str, hits: list[RecallHit]) -> list[int]:
    terms = set(_tokens(query))

    def overlap(hit: RecallHit) -> int:
        return len(terms & set(_tokens(hit.fact.text)))

    return [h.fact.id for h in sorted(hits, key=lambda h: (-overlap(h), -h.score))]


class MemoryStore:
    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        embedder: Embedder | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(path, (str, Path)) or not str(path).strip():
            # MemoryStore(123) used to create a file named "123"
            # in the cwd instead of naming the type error.
            raise ValueError(
                "path must be a non-empty string or Path"
            )
        if embedder is not None and not callable(
            getattr(embedder, "embed", None)
        ):
            raise ValueError("embedder must provide embed(text)")
        if not callable(now_fn):
            raise ValueError("now_fn must be callable")  # noqa: TRY004
        self._conn = sqlite3.connect(str(path), timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        # Kernel runs resume across processes on the same file:
        # WAL lets readers proceed during a write, busy_timeout
        # waits out a competing writer instead of erroring, and
        # foreign_keys makes the supersedes reference real.
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        if str(path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._embedder = embedder or HashEmbedder()
        self._now = now_fn
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # -- ledger ------------------------------------------------------
    def _append_ledger(self, event: str, payload: dict) -> None:
        row = self._conn.execute(
            "SELECT hash FROM memory_ledger ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev = row["hash"] if row else _GENESIS
        ts = self._now()
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(
            f"{prev}|{ts}|{event}|{body}".encode()
        ).hexdigest()
        self._conn.execute(
            "INSERT INTO memory_ledger(ts, event, payload, prev_hash, hash)"
            " VALUES (?, ?, ?, ?, ?)",
            (ts, event, body, prev, digest),
        )

    def verify_ledger(self) -> bool:
        prev = _GENESIS
        remembered_ids: set[int] = set()
        # (subject, predicate, stamp, fact_id) events that can
        # explain a superseded_at stamp on a fact row.
        supersede_events: list[tuple[object, ...]] = []
        legacy_payload = False
        for row in self._conn.execute(
            "SELECT * FROM memory_ledger ORDER BY seq"
        ):
            if row["prev_hash"] != prev:
                return False
            digest = hashlib.sha256(
                f"{prev}|{row['ts']}|{row['event']}|{row['payload']}".encode()
            ).hexdigest()
            if digest != row["hash"]:
                return False
            prev = row["hash"]
            try:
                _parsed = json.loads(row["payload"])
            except ValueError:
                return False
            if not isinstance(_parsed, dict):
                return False
            if row["event"] not in ("remember", "retract"):
                # A correctly hash-chained row of an unknown type is
                # still not a write this store ever made.
                return False
            if row["event"] == "retract":
                payload = json.loads(row["payload"])
                superseded_at = payload.get("superseded_at")
                if superseded_at is None:
                    continue
                fact_id = payload.get("fact_id")
                if not isinstance(fact_id, int) or isinstance(
                    fact_id, bool
                ):
                    # Hash-valid but shape-invalid is still not a
                    # write this store made; answer False, not crash.
                    return False
                fact = self._conn.execute(
                    "SELECT * FROM facts WHERE id=?",
                    (fact_id,),
                ).fetchone()
                if fact is None or fact["superseded_at"] != superseded_at:
                    return False
                supersede_events.append(
                    ("retract", payload.get("subject"),
                     payload.get("predicate"), superseded_at, fact_id)
                )
            if row["event"] == "remember":
                if not isinstance(_parsed.get("fact_id"), int) or isinstance(
                    _parsed.get("fact_id"), bool
                ):
                    return False
                remembered_ids.add(_parsed["fact_id"])
                if "recorded_at" in _parsed:
                    supersede_events.append(
                        ("remember", _parsed.get("subject"),
                         _parsed.get("predicate"),
                         _parsed.get("recorded_at"),
                         _parsed["fact_id"])
                    )
                else:
                    legacy_payload = True
                # Cross-check the fact row itself: editing facts.text
                # directly must break verification, not just editing
                # the ledger. Legacy payloads without a text hash
                # predate this check and are skipped.
                payload = json.loads(row["payload"])
                text_hash = payload.get("text_hash")
                if text_hash is None:
                    continue
                fact = self._conn.execute(
                    "SELECT * FROM facts WHERE id=?",
                    (payload["fact_id"],),
                ).fetchone()
                if fact is None:
                    return False
                if not isinstance(fact["text"], str) or (
                    fact["embedding"] is not None
                    and not isinstance(
                        fact["embedding"], (bytes, bytearray)
                    )
                ) or (
                    fact["embedding"] is not None
                    and not _is_finite_number(fact["embedding_scale"])
                ):
                    # Type-corrupt rows are tampering to report,
                    # not a crash in the verifier itself.
                    return False
                if hashlib.sha256(
                    fact["text"].encode("utf-8")
                ).hexdigest() != text_hash:
                    return False
                embedding_hash = payload.get("embedding_hash")
                if embedding_hash is not None and (
                    fact["embedding"] is None
                    or hashlib.sha256(
                        bytes(fact["embedding"])
                    ).hexdigest() != embedding_hash
                ):
                    return False
                if "embedding_scale" in payload and (
                    fact["embedding_scale"] != payload["embedding_scale"]
                ):
                    return False
                # The FTS row decides what text search surfaces;
                # poisoning it made a fact match an attacker's term
                # while verification stayed green.
                fts = self._conn.execute(
                    "SELECT text, subject, predicate FROM facts_fts"
                    " WHERE rowid=?",
                    (payload["fact_id"],),
                ).fetchone()
                if (
                    fts is None
                    or fts["text"] != fact["text"]
                    or fts["subject"] != fact["subject"]
                    or fts["predicate"] != fact["predicate"]
                ):
                    return False
                if (
                    fact["subject"] != payload.get("subject")
                    or fact["predicate"] != payload.get("predicate")
                    or fact["object"] != payload.get("object")
                    or fact["valid_from"] != payload.get("valid_from")
                    or fact["valid_to"] != payload.get("valid_to")
                ):
                    return False
                # When the belief was recorded and what it replaced
                # are part of the belief's history; rewriting them
                # must break verification too. Legacy payloads
                # without recorded_at predate this check.
                if "recorded_at" in payload and (
                    fact["recorded_at"] != payload["recorded_at"]
                    or fact["supersedes_id"] != payload.get("supersedes_id")
                ):
                    return False
                supersedes_id = payload.get("supersedes_id")
                if supersedes_id is not None and "recorded_at" in payload:
                    prior = self._conn.execute(
                        "SELECT superseded_at FROM facts WHERE id=?",
                        (supersedes_id,),
                    ).fetchone()
                    if (
                        prior is None
                        or prior["superseded_at"] != payload["recorded_at"]
                    ):
                        return False
        # Every fact row must trace to a remember entry: a planted
        # row inserted directly into facts surfaces in recall while
        # the chain itself stays intact.
        fact_rows = self._conn.execute("SELECT * FROM facts").fetchall()
        if {r["id"] for r in fact_rows} != remembered_ids:
            return False
        if legacy_payload:
            return True
        # Every superseded_at stamp must be explained by a ledger
        # event for the same belief key at the same time (a
        # successor remember, or a retract). Stamping it directly
        # hid a current belief while verification stayed green.
        # remember()/retract() stamp every current row for the key,
        # not only the named fact, so the explaining event need
        # not name this row.
        for r in fact_rows:
            stamp = r["superseded_at"]
            if stamp is None:
                continue
            if not any(
                subj == r["subject"] and pred == r["predicate"]
                and at == stamp
                # A fact's own remember entry cannot explain its
                # supersession; a successor's can. A retract names
                # one row but stamps every current row for the key.
                and (kind == "retract" or fid != r["id"])
                for kind, subj, pred, at, fid in supersede_events
            ):
                return False
        return True

    def _write_now(self) -> float:
        """Write timestamp, monotonic against the stored ledger.

        A wall clock stepping backwards (NTP correction, VM
        restore) otherwise stamps a successor recorded before its
        predecessor, with superseded_at before recorded_at; the
        export then fails to re-import. Clamp to the latest stamp
        already stored so recorded order never inverts.
        """
        now = self._now()
        _require_finite_time("now", now)
        row = self._conn.execute(
            "SELECT MAX(MAX(recorded_at),"
            " COALESCE(MAX(superseded_at), 0)) AS latest FROM facts"
        ).fetchone()
        latest = row["latest"] if row else None
        if latest is not None and now < latest:
            return float(latest)
        return float(now)

    # -- writes ------------------------------------------------------
    def remember(
        self,
        subject: str,
        predicate: str,
        object_: str,
        text: str,
        *,
        valid_from: float | None = None,
        valid_to: float | None = None,
        embedding: Sequence[float] | None = None,
    ) -> Fact:
        """Write a fact, superseding the current belief at write time.

        Only a fact valid *now* supersedes: recording a scheduled
        (future-valid) or historical (expired) fact must not erase
        the present belief into a gap until its window opens.
        Non-current writes are recorded alongside; ``current()``
        picks by valid window, latest recorded first.
        """
        subject = _canonical_id("subject", subject)
        predicate = _canonical_id("predicate", predicate)
        for label, value in (("object", object_), ("text", text)):
            _require_text(label, value)
        if valid_from is not None:
            _require_finite_time("valid_from", valid_from)
        if valid_to is not None:
            _require_finite_time("valid_to", valid_to)
            if valid_from is not None and valid_to <= valid_from:
                raise ValueError(
                    "valid_to must be finite and after valid_from"
                )
        # Embed before taking the write lock or the timestamp: a
        # slow embedder backdated the write, stamping a concurrent
        # fact superseded before it was recorded.
        packed, scale = quantize_embedding(
            embedding if embedding is not None else self._embedder.embed(text)
        )
        with self._conn:  # one transaction: supersede + insert + ledger
            self._conn.execute("BEGIN IMMEDIATE")
            now = self._write_now()
            valid_from = now if valid_from is None else valid_from
            if valid_to is not None and valid_to <= valid_from:
                raise ValueError(
                    "valid_to must be finite and after valid_from"
                )
            valid_now = valid_from <= now and (
                valid_to is None or valid_to > now
            )
            # The named predecessor must be a row this write
            # actually supersedes; naming a scheduled fact left
            # supersedes_id pointing at a row that was never
            # stamped, breaking verify_ledger.
            # A bounded write supersedes only rows already valid
            # at write time: a scheduled row starting inside the
            # bound but extending past it must resume afterwards,
            # not be stamped away. An open-ended write replaces
            # scheduled rows too.
            prior = self._conn.execute(
                "SELECT id FROM facts WHERE subject=? AND predicate=?"
                " AND superseded_at IS NULL"
                " AND (valid_from <= ? OR ? IS NULL)"
                " ORDER BY recorded_at DESC, id DESC LIMIT 1",
                (subject, predicate, now, valid_to),
            ).fetchone()
            supersedes_id = (
                prior["id"] if prior and valid_now else None
            )
            if valid_now:
                # Supersede every current row (bounded writes:
                # only rows already valid, per above). Historical and
                # predecessor rows still supersede (succession:
                # analyst-from-500 replaces intern-until-500), and
                # superseding every such row, not just the latest,
                # keeps a second current row (concurrent writers,
                # restored backup) from resurfacing in recall.
                self._conn.execute(
                    "UPDATE facts SET superseded_at=?"
                    " WHERE subject=? AND predicate=?"
                    " AND superseded_at IS NULL"
                    " AND (valid_from <= ? OR ? IS NULL)",
                    (now, subject, predicate, now, valid_to),
                )
            cur = self._conn.execute(
                "INSERT INTO facts(subject, predicate, object, text,"
                " valid_from, valid_to, recorded_at, superseded_at,"
                " supersedes_id, embedding, embedding_scale)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                (
                    subject, predicate, object_, text, valid_from, valid_to,
                    now, supersedes_id, packed, scale,
                ),
            )
            fact_id = int(cur.lastrowid or 0)
            self._conn.execute(
                "INSERT INTO facts_fts(rowid, text, subject, predicate)"
                " VALUES (?, ?, ?, ?)",
                (fact_id, text, subject, predicate),
            )
            self._append_ledger(
                "remember",
                {
                    "fact_id": fact_id,
                    "subject": subject,
                    "predicate": predicate,
                    "object": object_,
                    "text_hash": hashlib.sha256(
                        text.encode("utf-8")
                    ).hexdigest(),
                    # The embedding decides what recall surfaces;
                    # swapping it must break verification just like
                    # editing the text does.
                    "embedding_hash": hashlib.sha256(packed).hexdigest(),
                    # Scale sign flips the dequantized vector; the
                    # packed-bytes hash alone cannot see it.
                    "embedding_scale": scale,
                    "valid_from": valid_from,
                    "valid_to": valid_to,
                    "recorded_at": now,
                    "supersedes_id": supersedes_id,
                },
            )
        return self._get(fact_id)

    def retract(self, subject: str, predicate: str) -> Fact | None:
        """Withdraw the current belief without replacing it.

        The fact row stays (history and past-belief queries still see
        it); it is stamped superseded at write time and the ledger
        records the retraction. Returns the retracted fact, or None
        when there was no current belief to withdraw.
        """
        subject = _canonical_id("subject", subject)
        predicate = _canonical_id("predicate", predicate)
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = self._write_now()
            # Only rows valid now are the current belief. A
            # scheduled or historical row recorded beside it is
            # not withdrawn, and must not be reported as the
            # retracted fact just because it has the latest id.
            row = self._conn.execute(
                "SELECT id FROM facts WHERE subject=? AND predicate=?"
                " AND superseded_at IS NULL"
                " AND valid_from <= ?"
                " AND (valid_to IS NULL OR valid_to > ?)"
                " ORDER BY recorded_at DESC, id DESC LIMIT 1",
                (subject, predicate, now, now),
            ).fetchone()
            if row is None:
                return None
            fact_id = int(row["id"])
            # Withdraw every currently-valid row, mirroring
            # remember(): a second current row (concurrent writer,
            # restored backup) otherwise resurrects as the belief
            # the moment the latest row is retracted.
            self._conn.execute(
                "UPDATE facts SET superseded_at=?"
                " WHERE subject=? AND predicate=?"
                " AND superseded_at IS NULL"
                " AND valid_from <= ?"
                " AND (valid_to IS NULL OR valid_to > ?)",
                (now, subject, predicate, now, now),
            )
            self._append_ledger(
                "retract",
                {"fact_id": fact_id, "subject": subject,
                 "predicate": predicate, "superseded_at": now},
            )
        return self._get(fact_id)

    def stats(self) -> dict[str, int]:
        """Store shape at a glance: facts, beliefs, ledger size."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS facts,"
            " SUM(superseded_at IS NULL) AS current,"
            " COUNT(DISTINCT subject) AS subjects FROM facts"
        ).fetchone()
        ledger = self._conn.execute(
            "SELECT COUNT(*) AS n FROM memory_ledger"
        ).fetchone()["n"]
        facts = int(row["facts"] or 0)
        current = int(row["current"] or 0)
        return {
            "facts": facts,
            "current": current,
            "superseded": facts - current,
            "subjects": int(row["subjects"] or 0),
            "ledger_entries": int(ledger),
        }

    def subjects(self) -> list[dict[str, object]]:
        """Every subject with fact/current counts, name-sorted.

        The operator's map of the store: stats() gives totals, this
        says what the memory is actually about before recall or
        export. ``predicates`` lists the belief keys per subject.
        """
        rows = self._conn.execute(
            "SELECT subject, COUNT(*) AS facts,"
            " SUM(superseded_at IS NULL) AS current"
            " FROM facts GROUP BY subject ORDER BY subject"
        ).fetchall()
        predicates: dict[str, list[str]] = {}
        for row in self._conn.execute(
            "SELECT DISTINCT subject, predicate FROM facts"
            " ORDER BY subject, predicate"
        ):
            predicates.setdefault(row["subject"], []).append(
                row["predicate"]
            )
        return [
            {
                "subject": row["subject"],
                "facts": int(row["facts"]),
                "current": int(row["current"] or 0),
                "predicates": predicates.get(row["subject"], []),
            }
            for row in rows
        ]

    def export_facts(
        self, *, subject: str | None = None
    ) -> list[dict[str, object]]:
        """Every fact (superseded included) as JSON-ready dicts.

        The audit/backup view: history() is per-belief, this is the
        whole store in recorded order, optionally one subject.
        The stored embedding rides along (dequantized): a
        caller-supplied vector is not derivable from text, and
        dropping it silently broke semantic recall after a
        restore.
        """
        if subject is not None:
            subject = _canonical_id("subject", subject)
            rows = self._conn.execute(
                "SELECT * FROM facts WHERE subject=?"
                " ORDER BY recorded_at, id",
                (subject,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM facts ORDER BY recorded_at, id"
            ).fetchall()
        return [
            {
                "id": r["id"],
                "subject": r["subject"],
                "predicate": r["predicate"],
                "object": r["object"],
                "text": r["text"],
                "valid_from": r["valid_from"],
                "valid_to": r["valid_to"],
                "recorded_at": r["recorded_at"],
                "superseded_at": r["superseded_at"],
                "supersedes_id": r["supersedes_id"],
                "embedding": (
                    _dequantize(r["embedding"], r["embedding_scale"])
                    if r["embedding"] is not None
                    else None
                ),
            }
            for r in rows
        ]

    def import_facts(
        self, records: Sequence[dict[str, object]]
    ) -> int:
        """Restore an :meth:`export_facts` dump into an empty store.

        Backup was one-way until now: export existed, restore did
        not. Both time axes and the supersedes chain are preserved
        (ids remapped), embeddings restore from the export when
        present (older exports without them recompute from
        text), and a
        ledger ``remember`` entry is written per fact so the
        restored store passes :meth:`verify_ledger`. Restore
        semantics: the target must be empty, so a merge can never
        create two current beliefs for one (subject, predicate).
        Validation is all-or-nothing: one malformed record imports
        nothing. Returns the number of facts imported.
        """
        if isinstance(records, (str, bytes)) or not isinstance(
            records, Sequence
        ):
            raise ValueError(  # noqa: TRY004 - payload shape
                "records must be a list of fact objects"
            )
        existing = self._conn.execute(
            "SELECT COUNT(*) AS n FROM facts"
        ).fetchone()["n"]
        if existing:
            raise ValueError(
                "import_facts restores into an empty store; "
                f"this store already holds {existing} facts"
            )
        allowed = {
            "id", "subject", "predicate", "object", "text",
            "valid_from", "valid_to", "recorded_at",
            "superseded_at", "supersedes_id", "embedding",
        }
        cleaned: list[dict[str, object]] = []
        seen_ids: set[int] = set()
        by_old_id: dict[int, dict[str, object]] = {}
        superseded_by: set[int] = set()
        current_windows: dict[tuple[str, str], set[object]] = {}
        for i, record in enumerate(records):
            where = f"records[{i}]"
            if not isinstance(record, dict):
                raise ValueError(  # noqa: TRY004 - payload shape
                    f"{where} must be a JSON object"
                )
            unknown = set(record) - allowed
            if unknown:
                raise ValueError(
                    f"{where} has unknown keys "
                    f"{sorted(unknown, key=str)}"
                )
            for label in ("subject", "predicate", "object", "text"):
                _require_text(f"{where}.{label}", record.get(label))  # type: ignore[arg-type]
            for label in ("valid_from", "recorded_at"):
                _require_finite_time(
                    f"{where}.{label}", record.get(label)  # type: ignore[arg-type]
                )
            for label in ("valid_to", "superseded_at"):
                if record.get(label) is not None:
                    _require_finite_time(
                        f"{where}.{label}", record[label]  # type: ignore[arg-type]
                    )
            if (
                record.get("valid_to") is not None
                and record["valid_to"] <= record["valid_from"]  # type: ignore[operator]
            ):
                raise ValueError(
                    f"{where}.valid_to must be after valid_from"
                )
            if (
                record.get("superseded_at") is not None
                and record["superseded_at"] < record["recorded_at"]  # type: ignore[operator]
            ):
                raise ValueError(
                    f"{where}.superseded_at is before recorded_at"
                )
            old_id = record.get("id")
            if old_id is not None:
                if isinstance(old_id, bool) or not isinstance(
                    old_id, int
                ):
                    raise ValueError(f"{where}.id must be an int")
                if old_id in seen_ids:
                    raise ValueError(f"duplicate fact id {old_id}")
                seen_ids.add(old_id)
            supersedes = record.get("supersedes_id")
            if supersedes is not None and (
                isinstance(supersedes, bool)
                or not isinstance(supersedes, int)
                or supersedes not in seen_ids
                or supersedes == old_id
            ):
                # Export order is recorded order, so a superseded
                # fact always precedes its successor; anything else
                # is a dangling or forward reference.
                raise ValueError(
                    f"{where}.supersedes_id {supersedes!r} does not "
                    "reference an earlier record"
                )
            emb = record.get("embedding")
            if emb is not None:
                if isinstance(emb, (str, bytes, dict)) or not isinstance(
                    emb, Sequence
                ):
                    raise ValueError(
                        f"{where}.embedding must be a list of numbers"
                    )
                # Quantize now so a malformed vector fails during
                # validation, not mid-transaction.
                quantize_embedding(emb)
            record = {
                **record,
                "subject": _canonical_id(
                    f"{where}.subject", record["subject"]  # type: ignore[arg-type]
                ),
                "predicate": _canonical_id(
                    f"{where}.predicate", record["predicate"]  # type: ignore[arg-type]
                ),
            }
            if supersedes is not None:
                prior = by_old_id[supersedes]
                if (
                    prior["subject"] != record["subject"]
                    or prior["predicate"] != record["predicate"]
                ):
                    raise ValueError(
                        f"{where}.supersedes_id crosses a belief key"
                    )
                if prior.get("superseded_at") != record["recorded_at"]:
                    # remember() stamps the predecessor superseded
                    # at the successor's recorded_at; anything else
                    # restores into a store verify_ledger rejects.
                    raise ValueError(
                        f"{where} supersedes a fact not superseded "
                        "at its recorded_at"
                    )
                if supersedes in superseded_by:
                    raise ValueError(
                        f"{where}.supersedes_id already has a successor"
                    )
                superseded_by.add(supersedes)
            # Multiple unsuperseded rows per key are legitimate
            # only across distinct valid windows: a current belief
            # plus a scheduled/historical fact recorded beside it
            # (remember() only supersedes on a currently-valid
            # write). Two unsuperseded rows starting at the same
            # valid_from are duplicate current beliefs.
            if record.get("superseded_at") is None:
                key = (str(record["subject"]), str(record["predicate"]))
                windows = current_windows.setdefault(key, set())
                if record["valid_from"] in windows:
                    raise ValueError(
                        f"{where} is a second current belief for "
                        f"{key[0]}/{key[1]}"
                    )
                windows.add(record["valid_from"])
            if old_id is not None:
                by_old_id[old_id] = record
            cleaned.append(record)
        id_map: dict[int, int] = {}
        inserted: list[tuple[dict[str, object], int]] = []
        with self._conn:  # one transaction: all facts or none
            for record in cleaned:
                packed, scale = quantize_embedding(
                    record["embedding"]  # type: ignore[arg-type]
                    if record.get("embedding") is not None
                    else self._embedder.embed(record["text"])  # type: ignore[arg-type]
                )
                supersedes = record.get("supersedes_id")
                new_supersedes = (
                    id_map[supersedes]  # type: ignore[index]
                    if supersedes is not None
                    else None
                )
                cur = self._conn.execute(
                    "INSERT INTO facts(subject, predicate, object,"
                    " text, valid_from, valid_to, recorded_at,"
                    " superseded_at, supersedes_id, embedding,"
                    " embedding_scale)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record["subject"], record["predicate"],
                        record["object"], record["text"],
                        record["valid_from"], record.get("valid_to"),
                        record["recorded_at"],
                        record.get("superseded_at"), new_supersedes,
                        packed, scale,
                    ),
                )
                fact_id = int(cur.lastrowid or 0)
                inserted.append((record, fact_id))
                if record.get("id") is not None:
                    id_map[record["id"]] = fact_id  # type: ignore[index]
                self._conn.execute(
                    "INSERT INTO facts_fts(rowid, text, subject,"
                    " predicate) VALUES (?, ?, ?, ?)",
                    (
                        fact_id, record["text"], record["subject"],
                        record["predicate"],
                    ),
                )
                self._append_ledger(
                    "remember",
                    {
                        "fact_id": fact_id,
                        "subject": record["subject"],
                        "predicate": record["predicate"],
                        "object": record["object"],
                        "text_hash": hashlib.sha256(
                            record["text"].encode("utf-8")  # type: ignore[attr-defined]
                        ).hexdigest(),
                        "embedding_hash": hashlib.sha256(
                            packed
                        ).hexdigest(),
                        "embedding_scale": scale,
                        "valid_from": record["valid_from"],
                        "valid_to": record.get("valid_to"),
                        "recorded_at": record["recorded_at"],
                        "supersedes_id": new_supersedes,
                    },
                )
            # A fact superseded by retract (no successor) needs a
            # retract ledger entry in the restored store, or
            # verify_ledger sees an unexplained superseded_at.
            for record, fact_id in inserted:
                stamp = record.get("superseded_at")
                if stamp is None:
                    continue
                explained = any(
                    other is not record
                    and other["subject"] == record["subject"]
                    and other["predicate"] == record["predicate"]
                    and other["recorded_at"] == stamp
                    for other in cleaned
                )
                if not explained:
                    self._append_ledger(
                        "retract",
                        {
                            "fact_id": fact_id,
                            "subject": record["subject"],
                            "predicate": record["predicate"],
                            "superseded_at": stamp,
                        },
                    )
        return len(cleaned)

    def _get(self, fact_id: int) -> Fact:
        row = self._conn.execute(
            "SELECT * FROM facts WHERE id=?", (fact_id,)
        ).fetchone()
        return _row_to_fact(row)

    # -- reads -------------------------------------------------------
    def _visible(
        self, as_of_valid: float, as_of_recorded: float
    ) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM facts"
            " WHERE valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)"
            " AND recorded_at <= ?"
            " AND (superseded_at IS NULL OR superseded_at > ?)",
            (as_of_valid, as_of_valid, as_of_recorded, as_of_recorded),
        ).fetchall()

    def current(self, subject: str, predicate: str) -> Fact | None:
        """The belief held now and true now, or None.

        Matches belief_at() defaults: an expired or future-valid
        fact is history/scheduled, not the current belief, even
        though nothing superseded it.
        """
        subject = _canonical_id("subject", subject)
        predicate = _canonical_id("predicate", predicate)
        now = self._now()
        _require_finite_time("now", now)
        # Same visibility and ordering as belief_at(): recorded
        # in the future (clock stepped back after the write) is
        # not yet believed, and latest recorded wins, not
        # latest id -- imported rows can disagree on the two.
        row = self._conn.execute(
            "SELECT * FROM facts WHERE subject=? AND predicate=?"
            " AND superseded_at IS NULL"
            " AND valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)"
            " AND recorded_at <= ?"
            " ORDER BY recorded_at DESC, id DESC LIMIT 1",
            (subject, predicate, now, now, now),
        ).fetchone()
        return _row_to_fact(row) if row else None

    def current_beliefs(
        self, subject: str | None = None
    ) -> list[Fact]:
        """Every belief held now and true now, optionally one subject.

        The read side of subjects(): what the store currently
        believes, without superseded history or future-valid facts
        (same visibility rule as current()). Sorted by belief key.
        """
        now = self._now()
        _require_finite_time("now", now)
        sql = (
            "SELECT * FROM facts WHERE superseded_at IS NULL"
            " AND valid_from <= ?"
            " AND (valid_to IS NULL OR valid_to > ?)"
            " AND recorded_at <= ?"
        )
        params: list[object] = [now, now, now]
        if subject is not None:
            sql += " AND subject=?"
            params.append(_canonical_id("subject", subject))
        sql += " ORDER BY subject, predicate, recorded_at, id"
        rows = self._conn.execute(sql, params).fetchall()
        # One belief per key: overlapping unsuperseded rows (an
        # import with distinct valid_from) collapse to the latest
        # recorded, matching current().
        by_key: dict[tuple[str, str], sqlite3.Row] = {}
        for row in rows:
            by_key[(row["subject"], row["predicate"])] = row
        return [
            _row_to_fact(by_key[key]) for key in sorted(by_key)
        ]

    def history(self, subject: str, predicate: str) -> list[Fact]:
        """Every version of a belief, oldest first, superseded included."""
        subject = _canonical_id("subject", subject)
        predicate = _canonical_id("predicate", predicate)
        rows = self._conn.execute(
            "SELECT * FROM facts WHERE subject=? AND predicate=?"
            " ORDER BY recorded_at, id",
            (subject, predicate),
        ).fetchall()
        return [_row_to_fact(row) for row in rows]

    def belief_at(
        self,
        subject: str,
        predicate: str,
        *,
        as_of_valid: float | None = None,
        as_of_recorded: float | None = None,
    ) -> Fact | None:
        """The fact believed at a point on both time axes, if any.

        Answers "what did we believe last Tuesday about March?"
        directly, without going through ranked recall.
        """
        subject = _canonical_id("subject", subject)
        predicate = _canonical_id("predicate", predicate)
        now = self._now()
        valid = now if as_of_valid is None else as_of_valid
        recorded = now if as_of_recorded is None else as_of_recorded
        for label, value in (("as_of_valid", valid),
                             ("as_of_recorded", recorded)):
            _require_finite_time(label, value)
        row = self._conn.execute(
            "SELECT * FROM facts WHERE subject=? AND predicate=?"
            " AND valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)"
            " AND recorded_at <= ?"
            " AND (superseded_at IS NULL OR superseded_at > ?)"
            " ORDER BY recorded_at DESC, id DESC LIMIT 1",
            (subject, predicate, valid, valid, recorded, recorded),
        ).fetchone()
        return _row_to_fact(row) if row else None

    def recall(
        self,
        query: str,
        *,
        limit: int = 5,
        as_of_valid: float | None = None,
        as_of_recorded: float | None = None,
        embedding: Sequence[float] | None = None,
        reranker: Reranker | None = None,
        candidate_pool: int = 50,
        subject: str | None = None,
        predicate: str | None = None,
    ) -> list[RecallHit]:
        """FTS5 + vector candidates, RRF fusion, then rerank."""
        if not isinstance(query, str):
            raise ValueError("query must be a string")  # noqa: TRY004
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 0 < limit <= 10_000
        ):
            # The cap also keeps a huge int from overflowing
            # SQLite's INTEGER binding as an OverflowError crash.
            raise ValueError("limit must be a positive int <= 10000")
        if (
            isinstance(candidate_pool, bool)
            or not isinstance(candidate_pool, int)
            or not 0 < candidate_pool <= 100_000
        ):
            raise ValueError(
                "candidate_pool must be a positive int <= 100000"
            )
        for label, as_of in (
            ("as_of_valid", as_of_valid),
            ("as_of_recorded", as_of_recorded),
        ):
            if as_of is not None:
                _require_finite_time(label, as_of)
        if embedding is not None:
            # Materialize once: a generator embedding was consumed
            # by the validation check and then read as empty.
            if isinstance(embedding, (str, bytes)):
                raise ValueError(
                    "query embedding must be non-empty and finite"
                )
            embedding = list(embedding)
            if not embedding or any(
                not _is_finite_number(v) for v in embedding
            ):
                raise ValueError(
                    "query embedding must be non-empty and finite"
                )
            if len(embedding) < EMBEDDING_DIM:
                # Cosine over a truncated prefix gave a
                # near-orthogonal fact vector rank 1. Longer
                # queries truncate (Matryoshka); shorter ones are
                # a caller bug, as in the embedding sidecar.
                raise ValueError(
                    "query embedding must have at least "
                    f"{EMBEDDING_DIM} dimensions"
                )
        # A pool smaller than the requested limit can never fill
        # it; raise the effective pool instead of silently
        # returning fewer hits than asked for.
        candidate_pool = max(candidate_pool, limit)
        now = self._now()
        _require_finite_time("now", now)
        as_of_valid = now if as_of_valid is None else as_of_valid
        as_of_recorded = now if as_of_recorded is None else as_of_recorded
        if subject is not None:
            subject = _canonical_id("subject", subject)
        if predicate is not None:
            predicate = _canonical_id("predicate", predicate)
        visible = {
            row["id"]: row
            for row in self._visible(as_of_valid, as_of_recorded)
            if (subject is None or row["subject"] == subject)
            and (predicate is None or row["predicate"] == predicate)
        }
        if not visible:
            return []

        terms = list(dict.fromkeys(_tokens(query)))
        fts_rank: dict[int, int] = {}
        if terms:
            match = " OR ".join(f'"{t}"' for t in terms)
            # Visibility predicates in SQL, before LIMIT: invisible
            # matches (future-valid, superseded, not yet recorded)
            # must not eat the candidate pool and starve the one
            # visible fact of its lexical rank.
            # Subject/predicate scope in SQL too, before LIMIT:
            # filtering after would let other entities' matches
            # fill the pool and starve the scoped fact's rank.
            scope_sql = ""
            scope_params: list[object] = []
            if subject is not None:
                scope_sql += " AND facts.subject=?"
                scope_params.append(subject)
            if predicate is not None:
                scope_sql += " AND facts.predicate=?"
                scope_params.append(predicate)
            rows = self._conn.execute(
                "SELECT facts_fts.rowid AS rowid FROM facts_fts"
                " JOIN facts ON facts.id = facts_fts.rowid"
                " WHERE facts_fts MATCH ?"
                " AND facts.valid_from <= ?"
                " AND (facts.valid_to IS NULL OR facts.valid_to > ?)"
                " AND facts.recorded_at <= ?"
                " AND (facts.superseded_at IS NULL"
                "      OR facts.superseded_at > ?)"
                + scope_sql
                + " ORDER BY bm25(facts_fts) LIMIT ?",
                (
                    match, as_of_valid, as_of_valid, as_of_recorded,
                    as_of_recorded, *scope_params, candidate_pool,
                ),
            ).fetchall()
            rank = 0
            for row in rows:
                if row["rowid"] in visible:
                    rank += 1
                    fts_rank[row["rowid"]] = rank

        if embedding is not None:
            raw_query_vec = list(embedding)
        else:
            # Asymmetric embedders (e.g. BGE) encode queries with an
            # instruction prefix; use it when the embedder offers one.
            embed_query = getattr(self._embedder, "embed_query", None)
            raw_query_vec = list(
                embed_query(query)
                if callable(embed_query)
                else self._embedder.embed(query)
            )
        # An embedder returning NaN/empty/garbage must fail loudly:
        # cosine against NaN silently produces arbitrary ranks.
        if isinstance(raw_query_vec, (str, bytes)) or not raw_query_vec or any(
            not _is_finite_number(v) for v in raw_query_vec
        ):
            raise ValueError(
                "query embedding must be non-empty and finite"
            )
        # Stored vectors are truncated to EMBEDDING_DIM at write time;
        # truncate the query the same way so cosine compares like
        # with like when the embedder is wider (BGE-small is 384).
        query_vec = raw_query_vec[:EMBEDDING_DIM] + [0.0] * max(
            0, EMBEDDING_DIM - len(raw_query_vec)
        )
        scored = []
        for fact_id, row in visible.items():
            if row["embedding"] is None:
                continue
            vec = _dequantize(row["embedding"], row["embedding_scale"])
            sim = _cosine(query_vec, vec)
            # Relevance floor: a zero-token query ("!!!") has a
            # zero hash vector and an opposite vector has cosine
            # -1; both used to earn vector ranks and surface
            # arbitrary facts as "relevant memory" in prompts.
            if sim > 0:
                scored.append((sim, fact_id))
        scored.sort(reverse=True)
        vector_rank = {
            fact_id: rank
            for rank, (_, fact_id) in enumerate(scored[:candidate_pool], 1)
        }

        hits = []
        for fact_id in set(fts_rank) | set(vector_rank):
            score = sum(
                1.0 / (RRF_K + rank)
                for rank in (fts_rank.get(fact_id), vector_rank.get(fact_id))
                if rank is not None
            )
            hits.append(
                RecallHit(
                    fact=_row_to_fact(visible[fact_id]),
                    score=score,
                    fts_rank=fts_rank.get(fact_id),
                    vector_rank=vector_rank.get(fact_id),
                )
            )
        hits.sort(key=lambda h: -h.score)
        # The reranker sees the whole candidate pool: truncating
        # to half meant a cross-encoder could never rescue a hit
        # fused at rank 26-50 into the top limit.
        pool = hits[:candidate_pool]
        raw_order = (reranker or _lexical_rerank)(query, pool)
        # A model reranker returning a string/None/garbage must not
        # crash recall or iterate characters as ids; fall back to
        # fused-score order (the append-missing step below).
        order = (
            list(raw_order)
            if isinstance(raw_order, (list, tuple))
            else []
        )
        by_id = {h.fact.id: h for h in pool}
        # A reranker (especially a model-backed one) may repeat or
        # invent ids; keep the first mention of each real hit, then
        # append whatever it forgot in fused-score order.
        seen: set[int] = set()
        reranked: list[RecallHit] = []
        for fact_id in order:
            # Only real int ids count: unhashable garbage crashed
            # the membership test, and True/1.0 alias fact id 1.
            if (
                type(fact_id) is int
                and fact_id in by_id
                and fact_id not in seen
            ):
                seen.add(fact_id)
                reranked.append(by_id[fact_id])
        reranked += [h for h in pool if h.fact.id not in seen]
        return reranked[:limit]


def _row_to_fact(row: sqlite3.Row) -> Fact:
    return Fact(
        id=row["id"],
        subject=row["subject"],
        predicate=row["predicate"],
        object=row["object"],
        text=row["text"],
        valid_from=row["valid_from"],
        valid_to=row["valid_to"],
        recorded_at=row["recorded_at"],
        superseded_at=row["superseded_at"],
        supersedes_id=row["supersedes_id"],
    )
