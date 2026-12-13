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
        Artifact(location="x", content_hash=digest + "\n")
    assert Source(reference="x", content_hash=digest).content_hash == digest


def test_validate_state_rejects_two_live_revisions_in_chain():
    from world.handoff import AgentState, Claim, Decision, validate_state

    decisions = AgentState(
        objective="o",
        decisions=[
            Decision(id="d1", text="one", status="accepted"),
            Decision(id="d2", text="two", status="superseded", supersedes="d1"),
            Decision(id="d3", text="three", status="accepted", supersedes="d2"),
        ],
    )
    with pytest.raises(ValueError, match="live revision"):
        validate_state(decisions)
    claims = AgentState(
        objective="o",
        claims=[
            Claim(id="c1", text="one", status="asserted"),
            Claim(id="c2", text="two", status="superseded", supersedes="c1"),
            Claim(id="c3", text="three", status="asserted", supersedes="c2"),
        ],
    )
    with pytest.raises(ValueError, match="live revision"):
        validate_state(claims)
