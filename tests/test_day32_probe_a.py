"""Day 32 probe A regressions: confirmed adversarial findings."""

import sqlite3

import pytest

from world.core import World
from world.ed25519 import create_keypair


def _tamper_state(world, seq, state_text):
    cx = sqlite3.connect(world.path)
    try:
        cx.execute("UPDATE versions SET state = ? WHERE seq = ?", (state_text, seq))
        cx.commit()
    finally:
        cx.close()


def test_tip_and_checkpoint_verify_row_content_not_stored_hash(tmp_path):
    w = World("w1", dir=str(tmp_path))
    w.update({"balance": 100}, actor="alice")
    w.checkpoint("cp")
    key = b"k" * 32
    tip = w.sign_tip(key)
    sk, pk = create_keypair()
    tip_ed = w.sign_tip_ed25519(sk)
    sk2, _pk2 = create_keypair()
    cert = w.rotate_ed25519(sk, sk2)
    assert w.verify_tip(key, tip)
    assert w.verify_tip_ed25519(pk, tip_ed)
    assert w.verify_rotation_ed25519(pk, cert)

    # Stored hash column untouched; only the state content changes.
    _tamper_state(w, 1, '{"balance":999999}')
    assert w.verify() is False
    assert w.verify_tip(key, tip) is False
    assert w.verify_tip_ed25519(pk, tip_ed) is False
    assert w.verify_rotation_ed25519(pk, cert) is False
    with pytest.raises(Exception):
        w.state(checkpoint="cp")
    with pytest.raises(Exception):
        w.resume("cp")
    assert w.version == 1
    assert len(w.history()) == 1


def test_tip_verify_catches_earlier_row_tamper(tmp_path):
    w = World("w2", dir=str(tmp_path))
    w.update({"n": 1})
    w.update({"n": 2})
    key = b"k" * 32
    tip = w.sign_tip(key)
    _tamper_state(w, 1, '{"n":999}')
    assert w.verify_tip(key, tip) is False
