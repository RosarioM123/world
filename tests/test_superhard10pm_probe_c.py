"""Day 31 22:00 adversarial probe, area C fixes.

Handoff, provenance, research, freshness, benchmarks, adapters,
producers. Each test pins a bug confirmed by a runnable repro
before the fix.
"""

import pytest

from world import World
from world.handoff import Artifact, Source, content_hash_for


@pytest.fixture()
def world(tmp_path):
    return World("probe-c", dir=tmp_path)


def test_content_hash_rejects_trailing_newline():
    digest = content_hash_for("abc")
    with pytest.raises(ValueError, match="content_hash"):
        Source(reference="x", content_hash=digest + "\n")
    with pytest.raises(ValueError, match="content_hash"):
        Artifact(reference="x", content_hash=digest + "\n")
    assert Source(reference="x", content_hash=digest).content_hash == digest
