"""Jan 1 session 2: recovery follow-ups and probe-backlog hardening."""

from __future__ import annotations

from typing import Self

import pytest


class LyingStr(str):
    """Stored text differs from what str methods report."""

    def __new__(cls, real: str) -> Self:
        return super().__new__(cls, real)

    def replace(self, *args: object, **kwargs: object) -> str:  # type: ignore[override]
        return "safe"

    def __contains__(self, item: object) -> bool:
        return False

    def startswith(self, *args: object, **kwargs: object) -> bool:  # type: ignore[override]
        return False

    def strip(self, *args: object, **kwargs: object) -> str:  # type: ignore[override]
        return "safe"


def test_model_spec_lying_str_cannot_traverse_cache(tmp_path):
    # A name subclass with lying replace/__contains__/startswith
    # accepted "../evil" as the cache directory name.
    from world.local_models import ModelSpec, ensure_model_files

    with pytest.raises(ValueError, match="ModelSpec"):
        ModelSpec(name=LyingStr("../evil"), repo="a/b")
    with pytest.raises(ValueError, match="ModelSpec"):
        ModelSpec(name="m", repo=LyingStr("../evil"))
    with pytest.raises(ValueError, match="ModelSpec"):
        ModelSpec(name="m", repo="a/b", onnx_path=LyingStr("../../evil"))
    # A spec mutated after construction is re-validated from its
    # stored fields before any download path is built.
    spec = ModelSpec(name="m", repo="a/b")
    object.__setattr__(spec, "name", "../evil")
    with pytest.raises(ValueError, match="ModelSpec"):
        ensure_model_files(spec, cache_dir=tmp_path)
    assert not (tmp_path.parent / "evil").exists()
    # Valid specs store plain strings.
    ok = ModelSpec(name=LyingStr("m"), repo="a/b")
    assert type(ok.name) is str and ok.name == "m"
