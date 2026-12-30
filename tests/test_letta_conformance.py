"""Letta block conformance against the real client shape.

letta 0.34.12 on PyPI is the Letta Code CLI, not the server
(checked 2026-12-13); letta-client 1.12.1 BlockResponse is the
real block shape. Its model_dump carries id, description,
read_only, tags, metadata and more, and import_blocks used to
reject every one of those fields, so a real Letta block could
not enter WORLD at all. These tests pin round-trip preservation
of the real fields, with unknown fields still refused.
"""

import pytest

from world import World
from world.adapters import LettaMemoryAdapter

REAL_BLOCK = {
    "id": "block-123",
    "value": "Name: Rosario",
    "label": "human",
    "limit": 2000,
    "description": "Human block",
    "read_only": False,
    "tags": ["core"],
    "metadata": {"source": "letta"},
    "hidden": False,
    "is_template": False,
    "template_name": None,
}


@pytest.fixture()
def memory(tmp_path):
    return LettaMemoryAdapter(World("letta", dir=tmp_path))


def test_import_real_block_response_shape_round_trips(memory):
    memory.import_blocks([dict(REAL_BLOCK)])
    exported = memory.export_blocks()
    assert exported == [REAL_BLOCK]
    assert memory.get_block("human") == REAL_BLOCK


def test_import_unknown_field_still_refused(memory):
    with pytest.raises(ValueError, match="unknown keys"):
        memory.import_blocks([{"label": "x", "value": "y", "bogus": 1}])


def test_import_mistyped_letta_fields_refused(memory):
    for bad in (
        {"label": "x", "value": "y", "read_only": "yes"},
        {"label": "x", "value": "y", "tags": "core"},
        {"label": "x", "value": "y", "tags": [1]},
        {"label": "x", "value": "y", "metadata": [1, 2]},
        {"label": "x", "value": "y", "id": 7},
        {"label": "x", "value": "y", "description": 7},
    ):
        with pytest.raises((TypeError, ValueError)):
            memory.import_blocks([bad])


def test_plain_blocks_unchanged_shape(memory):
    memory.put_block("persona", "p", limit=100)
    assert memory.export_blocks() == [
        {"label": "persona", "value": "p", "limit": 100}
    ]


def test_put_block_preserves_extra_fields(memory):
    memory.put_block(
        "human",
        "Name: Rosario",
        limit=2000,
        extra={"id": "block-9", "read_only": True, "tags": ["core"]},
    )
    block = memory.get_block("human")
    assert block["id"] == "block-9"
    assert block["read_only"] is True
    assert block["tags"] == ["core"]


def test_reimport_without_extra_preserves_stored_extra(memory):
    # A plain label/value/limit import must not silently strip
    # the Letta identity fields already stored, the same rule
    # missing-limit imports already follow.
    memory.import_blocks([dict(REAL_BLOCK)])
    memory.import_blocks([{"label": "human", "value": "Name: R.", "limit": 2000}])
    block = memory.get_block("human")
    assert block["value"] == "Name: R."
    assert block["id"] == "block-123"
    assert block["tags"] == ["core"]


def test_planted_mistyped_extra_rejected_on_read(memory, tmp_path):
    world = World("letta", dir=tmp_path)
    doc, version = world.read()
    doc["letta_memory_blocks"] = {
        "human": {
            "label": "human",
            "value": "x",
            "limit": None,
            "extra": {"read_only": "yes"},
        }
    }
    world.update(doc, actor="planter", note="plant", expected_version=version)
    with pytest.raises((TypeError, ValueError), match="malformed"):
        memory.list_blocks()


def test_real_letta_client_block_response_imports(memory):
    letta_client = pytest.importorskip("letta_client")
    block = letta_client.types.BlockResponse(
        id="block-real",
        label="human",
        value="Name: Rosario",
        limit=2000,
        description="Human block",
        read_only=False,
        tags=["core"],
    )
    dumped = block.model_dump(exclude_none=True)
    memory.import_blocks([dumped])
    assert memory.export_blocks() == [dumped]


def test_put_block_explicit_none_clears_limit_and_extra(memory):
    # Omitted preserves; explicit None clears. Before, None was
    # both, so a limit could never be cleared through put_block.
    memory.put_block("persona", "p", limit=100, extra={"id": "block-1"})
    memory.put_block("persona", "p2")
    assert memory.get_block("persona")["limit"] == 100
    assert memory.get_block("persona")["id"] == "block-1"
    memory.put_block("persona", "p3", limit=None, extra=None)
    block = memory.get_block("persona")
    assert block["limit"] is None
    assert "id" not in block
