"""Local ONNX model adapters, tested with fakes (no downloads)."""

from __future__ import annotations

import pytest

np = pytest.importorskip("numpy")

from world.local_models import (
    BGE_QUERY_INSTRUCTION,
    OnnxEmbedder,
    OnnxReranker,
)
from world.memory import Fact, RecallHit


class FakeEncoding:
    def __init__(self, ids):
        self.ids = ids
        self.attention_mask = [1] * len(ids)
        self.type_ids = [0] * len(ids)


class FakeTokenizer:
    def __init__(self):
        self.seen: list[tuple[str, str | None]] = []

    def encode(self, text, pair=None):
        self.seen.append((text, pair))
        length = 4 + (len(pair) % 3 if pair else 0)
        return FakeEncoding(list(range(1, length + 1)))


class FakeInput:
    def __init__(self, name):
        self.name = name


class FakeEmbedSession:
    def get_inputs(self):
        return [FakeInput("input_ids"), FakeInput("attention_mask"),
                FakeInput("token_type_ids")]

    def run(self, _outputs, feeds):
        batch, width = feeds["input_ids"].shape
        hidden = np.zeros((batch, width, 8), dtype=np.float32)
        hidden[:, 0, :] = np.arange(1, 9)  # CLS vector
        hidden[:, 1:, :] = 99.0  # must be ignored by CLS pooling
        return [hidden]


class FakeRerankSession:
    def get_inputs(self):
        return [FakeInput("input_ids"), FakeInput("attention_mask")]

    def run(self, _outputs, feeds):
        batch = feeds["input_ids"].shape[0]
        # Score increases with row index: last passage wins.
        return [np.arange(batch, dtype=np.float32).reshape(batch, 1)]


def test_embedder_cls_pools_and_normalizes():
    embedder = OnnxEmbedder(
        session=FakeEmbedSession(), tokenizer=FakeTokenizer()
    )
    vec = embedder.embed("hello world")
    assert len(vec) == 8
    assert abs(sum(v * v for v in vec) ** 0.5 - 1.0) < 1e-9
    assert vec[-1] > vec[0]  # CLS arange direction, not the 99s


def test_embedder_query_gets_bge_instruction():
    tokenizer = FakeTokenizer()
    embedder = OnnxEmbedder(
        session=FakeEmbedSession(), tokenizer=tokenizer
    )
    embedder.embed_query("how are slugs formatted")
    assert tokenizer.seen[0][0].startswith(BGE_QUERY_INSTRUCTION)


def test_reranker_orders_by_cross_encoder_score():
    reranker = OnnxReranker(
        session=FakeRerankSession(), tokenizer=FakeTokenizer()
    )
    hits = [
        RecallHit(
            fact=Fact(i, "s", "p", "o", f"passage {i}",
                      0.0, None, 0.0, None, None),
            score=0.0, fts_rank=None, vector_rank=None,
        )
        for i in (10, 20, 30)
    ]
    assert reranker("query", hits) == [30, 20, 10]
    assert reranker("query", []) == []


def test_download_failure_cleans_up_part_file(tmp_path, monkeypatch):
    import urllib.error

    from world.local_models import _download

    def boom(request, timeout=None):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(
        "world.local_models.urllib.request.urlopen", boom
    )
    dest = tmp_path / "model_quantized.onnx"
    with pytest.raises(urllib.error.URLError):
        _download("https://example.invalid/model.onnx", dest)
    assert not dest.exists()
    assert not dest.with_suffix(".onnx.part").exists()


def test_download_existing_file_is_noop(tmp_path):
    from world.local_models import _download

    dest = tmp_path / "tokenizer.json"
    dest.write_bytes(b'{"model": {}}')
    assert _download("https://example.invalid/x", dest) == dest
    assert dest.read_bytes() == b'{"model": {}}' 


def test_model_spec_rejects_traversal():
    from world.local_models import ModelSpec

    for kwargs in (
        {"name": "../escape", "repo": "org/model"},
        {"name": "a/b", "repo": "org/model"},
        {"name": "m", "repo": "../model"},
        {"name": "m", "repo": "org/model", "onnx_path": "../../etc/passwd"},
        {"name": " ", "repo": "org/model"},
    ):
        with pytest.raises(ValueError):
            ModelSpec(**kwargs)
    ok = ModelSpec(name="m", repo="org/model")
    assert ok.onnx_url.endswith("/org/model/resolve/main/onnx/model_quantized.onnx")


def test_model_spec_rejects_dot_name_and_url_injection():
    from world.local_models import ModelSpec

    with pytest.raises(ValueError):
        ModelSpec(name=".", repo="a/b")
    with pytest.raises(ValueError):
        ModelSpec(name="m", repo="a/b?x=1#y")
    spec = ModelSpec(name="m", repo="a b/c")
    assert "a%20b/c" in spec.onnx_url


def test_download_rejects_html_and_heals_poisoned_cache(tmp_path, monkeypatch):
    from world.local_models import _download

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=-1):
            return b"<html>captive portal</html>" if size else b""

    # read() called in a loop: first chunk then empty
    chunks = iter([b"<html>captive portal</html>", b""])
    monkeypatch.setattr(
        "world.local_models.urllib.request.urlopen",
        lambda req, timeout=None: type(
            "R", (), {
                "__enter__": lambda s: s,
                "__exit__": lambda s, *e: False,
                "read": lambda s, size=-1: next(chunks, b""),
            },
        )(),
    )
    dest = tmp_path / "tokenizer.json"
    dest.write_text("<html>poisoned</html>")  # pre-seeded garbage
    with pytest.raises(OSError, match="failed validation"):
        _download("https://example.invalid/tokenizer.json", dest)


def test_batch_apis_reject_bare_strings():
    embedder = OnnxEmbedder(session=FakeEmbedSession(),
                            tokenizer=FakeTokenizer())
    with pytest.raises(TypeError):
        embedder.embed_batch("hi")  # type: ignore[arg-type]
    reranker = OnnxReranker(session=FakeRerankSession(),
                            tokenizer=FakeTokenizer())
    with pytest.raises(TypeError):
        reranker.score("q", "passage")  # type: ignore[arg-type]
    # Empty passage is scored as a pair, not dropped to query-only.
    tokenizer = FakeTokenizer()
    reranker2 = OnnxReranker(session=FakeRerankSession(),
                             tokenizer=tokenizer)
    reranker2.score("q", [""])
    assert tokenizer.seen == [("q", "")]


def test_ensure_loaded_probes_eagerly():
    embedder = OnnxEmbedder(session=FakeEmbedSession(),
                            tokenizer=FakeTokenizer())
    embedder.ensure_loaded()  # fakes: no download, no raise
