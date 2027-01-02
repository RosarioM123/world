"""Free local semantic models: real embeddings + real reranking, $0.

Bao's stack uses EmbeddingGemma-300M embeddings and a Haiku reranker.
EmbeddingGemma is gated on Hugging Face (anonymous download returns
401) and Haiku is a paid API, so neither is free to run. This module
is the best free equivalent that runs on a laptop CPU:

- Embedder: BAAI/bge-small-en-v1.5, int8-quantized ONNX (~34 MB).
  384-dim, CLS pooling, L2-normalized. Queries get the BGE retrieval
  instruction prefix, which measurably improves recall.
- Reranker: cross-encoder/ms-marco-MiniLM-L-6-v2, int8-quantized
  ONNX (~23 MB). Scores (query, passage) pairs directly instead of
  comparing vectors, which is what a small-model reranker does.

Models download once from Hugging Face (no account, no API key) into
``$WORLD_MODEL_CACHE`` or ``~/.cache/world/models`` and then run fully
offline. Requires the optional ``local`` extra::

    pip install 'world-engine[local]'

The core stays dependency-free; nothing here is imported by
``world.core`` or ``world.memory`` unless you ask for it.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .memory import RecallHit

_HF = "https://huggingface.co/{repo}/resolve/main/{path}"

# BGE v1.5 retrieval instruction for queries (not for documents).
BGE_QUERY_INSTRUCTION = (
    "Represent this sentence for searching relevant passages: "
)


def _plain_str(value: str) -> str:
    """Stored text, bypassing subclass overrides.

    A name subclass with lying replace/__contains__/startswith
    accepted "../evil" as the cache directory name.
    """
    return str.__str__(value)


@dataclass(frozen=True)
class ModelSpec:
    """A downloadable ONNX model + tokenizer pair."""

    name: str
    repo: str
    onnx_path: str = "onnx/model_quantized.onnx"
    tokenizer_path: str = "tokenizer.json"

    def __post_init__(self) -> None:
        # Plainify first: every check below must read stored text,
        # not a subclass override, and the stored fields must stay
        # plain for the URL/cache paths built from them later.
        for label in ("name", "repo", "onnx_path", "tokenizer_path"):
            value = getattr(self, label)
            if isinstance(value, str):
                object.__setattr__(self, label, _plain_str(value))
        # name becomes a cache subdirectory; repo/path become URL
        # segments. Reject traversal so a spec cannot write outside
        # the model cache or fetch outside its repo.
        for label, value in (
            ("name", self.name),
            ("repo", self.repo),
            ("onnx_path", self.onnx_path),
            ("tokenizer_path", self.tokenizer_path),
        ):
            if not isinstance(value, str):
                raise ValueError(  # noqa: TRY004 - spec shape
                    f"ModelSpec.{label} must be a string"
                )
            if not value.strip():
                raise ValueError(f"ModelSpec.{label} must not be empty")
            parts = value.replace("\\", "/").split("/")
            if ".." in parts or value.startswith(("/", "\\")):
                raise ValueError(
                    f"ModelSpec.{label} must not contain path traversal"
                )
            # name is a cache directory; repo/path spaces are
            # URL-quoted by the url properties instead.
            if label == "name" and any(
                c.isspace() or ord(c) < 0x20 for c in value
            ):
                raise ValueError(
                    f"ModelSpec.{label} must not contain whitespace"
                )
            if any(c in value for c in "?#"):
                # Would inject a query/fragment into the download URL.
                raise ValueError(
                    f"ModelSpec.{label} must not contain '?' or '#'"
                )
        if "/" in self.name or self.name.strip() in (".", ".."):
            raise ValueError("ModelSpec.name must be a single directory name")

    @property
    def onnx_url(self) -> str:
        return _HF.format(
            repo=urllib.parse.quote(self.repo, safe="/"),
            path=urllib.parse.quote(self.onnx_path, safe="/"),
        )

    @property
    def tokenizer_url(self) -> str:
        return _HF.format(
            repo=urllib.parse.quote(self.repo, safe="/"),
            path=urllib.parse.quote(self.tokenizer_path, safe="/"),
        )


EMBEDDER_SPEC = ModelSpec(
    name="bge-small-en-v1.5",
    repo="Xenova/bge-small-en-v1.5",
)
RERANKER_SPEC = ModelSpec(
    name="ms-marco-MiniLM-L-6-v2",
    repo="Xenova/ms-marco-MiniLM-L-6-v2",
)


def model_cache_dir() -> Path:
    override = os.environ.get("WORLD_MODEL_CACHE")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cache" / "world" / "models"


def _looks_valid(dest: Path, kind: str | None = None) -> bool:
    """Cheap integrity gate so a poisoned cache can heal itself.

    An HTML error/captive-portal page saved as a model must not be
    cached forever: tokenizer files must parse as JSON, ONNX files
    must be plausibly sized (real ones here are tens of MB).
    """
    try:
        size = dest.stat().st_size
    except OSError:
        return False
    if size == 0:
        return False
    if (kind or dest.suffix) == ".json":
        try:
            parsed = json.loads(dest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        # "{}" and "123" parse as JSON but are not tokenizers; a
        # poisoned cache passed this gate and failed load forever.
        return isinstance(parsed, dict) and "model" in parsed
    if (kind or dest.suffix) == ".onnx":
        if size < 1_000_000:
            return False
        try:
            with open(dest, "rb") as fh:
                head = fh.read(1)
        except OSError:
            return False
        # ONNX ModelProto starts with field 1 (ir_version) varint
        # tag 0x08; a zero-filled or HTML file never does.
        return head == b"\x08"
    return True


# Real models here are tens of MB; a runaway or hostile response
# must not fill the disk before validation ever runs.
_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024


def _download(url: str, dest: Path) -> Path:
    """Download ``url`` to ``dest`` atomically; no-op if valid."""
    if dest.exists() and _looks_valid(dest):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Unique temp name per download: a per-process name still let
    # two threads in one process interleave writes into one shared
    # .part file and crash on replace().
    part = dest.with_suffix(
        dest.suffix + f".{os.getpid()}.{uuid.uuid4().hex}.part"
    )
    request = urllib.request.Request(
        url, headers={"User-Agent": "world-kernel/0.1"}
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response, open(
            part, "wb"
        ) as fh:
            written = 0
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                written += len(chunk)
                if written > _MAX_DOWNLOAD_BYTES:
                    raise OSError(
                        f"download from {url} exceeds "
                        f"{_MAX_DOWNLOAD_BYTES} bytes; not caching it"
                    )
                fh.write(chunk)
    except BaseException:
        # A truncated .part must not linger: the next run would
        # otherwise keep appending confusion to a dead download,
        # and disk audits cannot tell it from a real model.
        part.unlink(missing_ok=True)
        raise
    if not _looks_valid(part, kind=dest.suffix):
        size = part.stat().st_size if part.exists() else 0
        part.unlink(missing_ok=True)
        raise OSError(
            f"downloaded file from {url} failed validation "
            f"({size} bytes); not caching it"
        )
    part.replace(dest)
    return dest


def _plain_spec(spec: ModelSpec) -> ModelSpec:
    """Rebuild a plain ModelSpec from stored fields.

    A spec mutated after construction (object.__setattr__ on the
    frozen dataclass) or a subclass overriding field access must
    not smuggle a traversal name into the cache path; rebuilding
    re-runs every __post_init__ check on the stored values.
    """
    fields = vars(spec)
    try:
        return ModelSpec(
            name=fields["name"],
            repo=fields["repo"],
            onnx_path=fields["onnx_path"],
            tokenizer_path=fields["tokenizer_path"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"ModelSpec record is malformed: {exc}") from exc


def _require_cache_dir(cache_dir: Path | str | None) -> None:
    if cache_dir is not None and not isinstance(cache_dir, (str, Path)):
        raise ValueError("cache_dir must be a path or None")
    if cache_dir is not None and not str(cache_dir).strip():
        # "" meant home cache in one entry point and cwd in
        # another; empty is unset configuration, never a place
        # to silently download ~57MB.
        raise ValueError("cache_dir must not be empty")


def ensure_model_files(
    spec: ModelSpec, cache_dir: Path | None = None
) -> tuple[Path, Path]:
    """Return (onnx_path, tokenizer_path), downloading if needed."""
    if not isinstance(spec, ModelSpec):
        raise ValueError("spec must be a ModelSpec")  # noqa: TRY004  # noqa: TRY004
    spec = _plain_spec(spec)
    _require_cache_dir(cache_dir)
    base = (
        Path(cache_dir).expanduser()
        if cache_dir is not None
        else model_cache_dir()
    ) / spec.name
    onnx = _download(spec.onnx_url, base / "model_quantized.onnx")
    tokenizer = _download(spec.tokenizer_url, base / "tokenizer.json")
    return onnx, tokenizer


def _require_local_extra() -> tuple[Any, Any, Any]:
    # Dynamic imports: the local extra is optional, and its stubs
    # must not break type-checking the dependency-free core.
    try:
        numpy = importlib.import_module("numpy")
        onnxruntime = importlib.import_module("onnxruntime")
        Tokenizer = importlib.import_module("tokenizers").Tokenizer
    except ImportError as exc:  # pragma: no cover - exercised by message
        raise ImportError(
            "local models need the optional extra: "
            "pip install 'world-engine[local]'"
        ) from exc
    return numpy, onnxruntime, Tokenizer


class _TokenizerAdapter:
    """One encode() surface across tokenizers 0.x and 1.x.

    0.x: ``tokenizer.enable_truncation(...)`` + ``encode(a, b)``.
    1.x: ``tokenizer.compile()`` + ``encode((a, b), truncation=...)``.
    """

    def __init__(self, tokenizer: Any, max_length: int) -> None:
        self._max_length = max_length
        self._truncation: Any = None
        if hasattr(tokenizer, "compile"):
            try:
                Truncation = importlib.import_module(
                    "tokenizers"
                ).Truncation
                self._truncation = Truncation(max_length=max_length)
            except (ImportError, TypeError, ValueError):
                self._truncation = None
            self._compiled = tokenizer.compile()
            self._legacy = None
        else:
            tokenizer.enable_truncation(max_length=max_length)
            self._compiled = None
            self._legacy = tokenizer

    def encode(self, text: str, pair: str | None = None) -> Any:
        # pair="" is a real (empty) passage, not "no pair": scoring
        # the query alone silently changes the cross-encoder score.
        if self._legacy is not None:
            return (
                self._legacy.encode(text, pair)
                if pair is not None
                else self._legacy.encode(text)
            )
        assert self._compiled is not None
        payload: Any = (text, pair) if pair is not None else text
        if self._truncation is not None:
            return self._compiled.encode(
                payload, truncation=self._truncation
            )
        return self._compiled.encode(payload)


class _OnnxModel:
    """Shared lazy ONNX session + tokenizer handling."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        cache_dir: Path | None = None,
        session: Any = None,
        tokenizer: Any = None,
        max_length: int = 512,
    ) -> None:
        if (
            isinstance(max_length, bool)
            or not isinstance(max_length, int)
            or max_length <= 0
        ):
            raise ValueError("max_length must be a positive int")
        if not isinstance(spec, ModelSpec):
            raise ValueError("spec must be a ModelSpec")  # noqa: TRY004
        _require_cache_dir(cache_dir)
        if (session is None) != (tokenizer is None):
            # Partial injection was silently discarded and a real
            # download attempted instead.
            raise ValueError(
                "session and tokenizer must be injected together"
            )
        self.spec = _plain_spec(spec)
        self._cache_dir = (
            Path(cache_dir).expanduser()
            if cache_dir is not None
            else None
        )
        self._session = session
        self._tokenizer = tokenizer
        self._max_length = max_length
        self._np: Any = None

    def ensure_loaded(self) -> None:
        """Load session+tokenizer now, raising if unavailable.

        Construction is lazy, so callers that want a fallback
        (demo, bench) must probe explicitly; otherwise the
        ImportError/OSError surfaces at first embed(), past
        their fallback handling.
        """
        self._load()

    def _load(self) -> tuple[Any, Any, Any]:
        if self._session is not None and self._tokenizer is not None:
            if self._np is None:
                self._np = importlib.import_module("numpy")
            return self._np, self._session, self._tokenizer
        np, ort, Tokenizer = _require_local_extra()
        onnx_path, tokenizer_path = ensure_model_files(
            self.spec, self._cache_dir
        )
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, (os.cpu_count() or 2) // 2)
        self._session = ort.InferenceSession(
            str(onnx_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self._tokenizer = _TokenizerAdapter(tokenizer, self._max_length)
        self._np = np
        return np, self._session, self._tokenizer

    def _encode(
        self, pairs: list[tuple[str, str | None]]
    ) -> dict[str, Any]:
        np, session, tokenizer = self._load()
        encodings = [
            tokenizer.encode(text, pair)
            if pair is not None
            else tokenizer.encode(text)
            for text, pair in pairs
        ]
        width = max(len(e.ids) for e in encodings)
        input_ids = np.zeros((len(encodings), width), dtype=np.int64)
        attention = np.zeros((len(encodings), width), dtype=np.int64)
        type_ids = np.zeros((len(encodings), width), dtype=np.int64)
        for row, enc in enumerate(encodings):
            n = len(enc.ids)
            input_ids[row, :n] = enc.ids
            attention[row, :n] = enc.attention_mask
            if getattr(enc, "type_ids", None):
                type_ids[row, :n] = enc.type_ids
        feeds: dict[str, Any] = {
            "input_ids": input_ids,
            "attention_mask": attention,
        }
        wanted = {i.name for i in session.get_inputs()}
        if "token_type_ids" in wanted:
            feeds["token_type_ids"] = type_ids
        return feeds

    def _run(self, pairs: list[tuple[str, str | None]]) -> Any:
        _, session, _ = self._load()
        return session.run(None, self._encode(pairs))


class OnnxEmbedder(_OnnxModel):
    """BGE-small semantic embedder. ``embed`` docs, ``embed_query`` queries."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("spec", EMBEDDER_SPEC)
        super().__init__(**kwargs)

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]

    def embed_query(self, text: str) -> list[float]:
        return self.embed(BGE_QUERY_INSTRUCTION + text)

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if isinstance(texts, (str, bytes)):
            raise TypeError("embed_batch takes a list of texts, not one str")
        texts = list(texts)  # materialize generators once
        if any(not isinstance(t, str) for t in texts):
            raise TypeError("every text to embed must be a string")
        if not texts:
            return []
        np, _, _ = self._load()
        outputs = self._run([(text, None) for text in texts])
        hidden = np.asarray(outputs[0], dtype=np.float64)
        if hidden.ndim == 2:  # already pooled: (batch, dim)
            pooled = hidden
        elif hidden.ndim == 3:  # (batch, tokens, dim): CLS pooling
            pooled = hidden[:, 0, :]
        else:
            raise ValueError(
                f"embedder output must be 2-D or 3-D, got "
                f"shape {hidden.shape}"
            )
        if pooled.shape[0] != len(texts) or pooled.shape[1] == 0:
            # A wrong-row-count output silently paired texts with
            # other texts' vectors downstream.
            raise ValueError(
                f"embedder returned {pooled.shape[0]} vectors for "
                f"{len(texts)} texts"
            )
        if not np.isfinite(pooled).all():
            # NaN vectors poison recall ordering silently; the
            # reranker already guards its scores the same way.
            raise ValueError("embedder produced non-finite vectors")
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (pooled / norms).tolist()


class OnnxReranker(_OnnxModel):
    """MiniLM cross-encoder reranker, callable as a memory Reranker."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("spec", RERANKER_SPEC)
        super().__init__(**kwargs)

    def score(self, query: str, passages: list[str]) -> list[float]:
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        if isinstance(passages, (str, bytes)):
            raise TypeError("score takes a list of passages, not one str")
        passages = list(passages)  # materialize generators once
        if any(not isinstance(p, str) for p in passages):
            raise TypeError("every passage to score must be a string")
        if not passages:
            return []
        np, _, _ = self._load()
        outputs = self._run([(query, passage) for passage in passages])
        logits = np.asarray(outputs[0], dtype=np.float64)
        if logits.ndim == 1:
            logits = logits.reshape(-1, 1)
        if (
            logits.ndim != 2
            or logits.shape[0] != len(passages)
            or logits.shape[1] == 0
        ):
            # reshape() invented scores from wrong-shaped logits
            # (4 rows for 2 passages scored rows 0 and 2 silently).
            raise ValueError(
                f"reranker logits shape {logits.shape} does not "
                f"match {len(passages)} passages"
            )
        if logits.shape[1] > 1:
            # Two-label head: score is the positive-class logit gap.
            scores = logits[:, 1] - logits[:, 0]
        else:
            scores = logits[:, 0]
        result = [float(s) for s in scores]
        if any(not math.isfinite(s) for s in result):
            # NaN logits sort arbitrarily; recall would present a
            # random order as reranked relevance.
            raise ValueError("reranker produced non-finite scores")
        return result

    def __call__(self, query: str, hits: list[RecallHit]) -> list[int]:
        hits = list(hits)
        if not hits:
            return []
        scores = self.score(query, [hit.fact.text for hit in hits])
        order = sorted(
            range(len(hits)), key=lambda i: -scores[i]
        )
        return [hits[i].fact.id for i in order]


def free_local_stack(
    cache_dir: Path | None = None,
) -> tuple[OnnxEmbedder, OnnxReranker]:
    """The $0 semantic stack: (embedder, reranker), downloaded once."""
    return (
        OnnxEmbedder(cache_dir=cache_dir),
        OnnxReranker(cache_dir=cache_dir),
    )
