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
