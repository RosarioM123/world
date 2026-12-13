"""Day 31 22:00 adversarial probe, area A fixes.

Each test pins a bug confirmed by a runnable repro before the fix:
core/cli/server/invariants/fieldcrypto.
"""

import sqlite3

import pytest

from world import World

MASTER = b"m" * 32


@pytest.fixture()
def world(tmp_path):
    return World("probe-a", dir=tmp_path)


def test_redact_field_shreds_despite_malformed_json_row(world):
    world.update_encrypted(MASTER, {"s": "secret"}, ["s"])
    world.update({"x": 1})
    cx = sqlite3.connect(world.path)
    cx.execute("UPDATE versions SET state='not json' WHERE seq=2")
    cx.commit()
    cx.close()
    result = world.redact_field("s", MASTER)
    # The well-formed envelope is shredded; the corrupt row is
    # reported, not allowed to block the privacy operation.
    assert any("key_id" in entry for entry in result)
    assert {"seq": 2, "field": "s", "malformed_state": True} in result
    assert world.field_keys() == []
    with pytest.raises(Exception):
        world.decrypt_fields(MASTER, world.proposal(1)["state"])


def test_import_invalid_checkpoint_name_refused_before_anything_lands(tmp_path):
    import json

    from world.cli import main

    export = tmp_path / "exp.jsonl"
    lines = [
        {"type": "world", "name": "src"},
        {
            "seq": 1,
            "status": "COMMITTED",
            "state": {"a": 1},
            "actor": None,
            "note": "",
            "timestamp": "t",
            "hash": "0" * 64,
        },
        {
            "type": "checkpoint",
            "name": "bad name",
            "seq": 1,
            "pinned_hash": "0" * 64,
        },
    ]
    export.write_text("\n".join(json.dumps(line) for line in lines))
    assert main(["--dir", str(tmp_path), "import", "dst", "--file", str(export)]) == 1
    imported = World("dst", dir=tmp_path)
    assert imported.version == 0
    assert imported.history() == []
    # A retry of the refused import must not duplicate history.
    assert main(["--dir", str(tmp_path), "import", "dst", "--file", str(export)]) == 1
    assert World("dst", dir=tmp_path).version == 0
