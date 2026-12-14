"""Day 32 19:00 probe A regressions (core/server/cli/fieldcrypto).

Confirmed live before fixing: a str subclass with a lying
encode() turned the surrogate check into a raw UnicodeEncodeError
escaping update(); HMAC zero-padding made distinct master keys
equivalent (b"K"*16 decrypts what b"K"*16 + 48 zero bytes
encrypted, and vice versa) while their fingerprints differ;
`world serve --host ""` passed the empty host to uvicorn, which
binds all interfaces, and `--api-key ""` silently fell back to
the environment key.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from world import World, fieldcrypto

ROOT = Path(__file__).resolve().parent.parent


class _LyingEncode(str):
    def encode(self, *args, **kwargs):
        return b"clean"


def test_surrogate_subclass_rejected_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    w = World("surr")
    for kwargs in (
        {"actor": _LyingEncode("\ud800")},
        {"note": _LyingEncode("\ud800")},
        {"idempotency_key": _LyingEncode("\ud800")},
    ):
        with pytest.raises(ValueError, match="surrogate"):
            w.update({"a": 1}, **kwargs)
    assert w.version == 0


def test_zero_padded_master_key_is_not_equivalent():
    env = fieldcrypto.encrypt(b"K" * 16, b"secret", b"aad")
    assert env["__enc"] == "world-enc-v3"
    assert fieldcrypto.decrypt(b"K" * 16, env, b"aad") == b"secret"
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(b"K" * 16 + b"\x00" * 48, env, b"aad")


def test_legacy_v2_envelope_still_decrypts():
    # Construct a v2 envelope exactly as the old code did.
    import base64
    import hashlib
    import hmac as hmac_mod

    master = b"K" * 16
    nonce = bytes(range(16))
    k_enc = hmac_mod.new(master, b"world-enc-v1", hashlib.sha256).digest()
    k_mac = hmac_mod.new(master, b"world-mac-v1", hashlib.sha256).digest()
    plain = b"legacy secret"
    stream = b"".join(
        hmac_mod.new(k_enc, nonce + i.to_bytes(8, "big"), hashlib.sha256).digest()
        for i in range(1)
    )
    ct = bytes(a ^ b for a, b in zip(plain, stream))
    mac_data = bytearray(b"world-enc-v2")
    for part in (nonce, ct, b"aad"):
        mac_data += len(part).to_bytes(8, "big") + part
    tag = hmac_mod.new(k_mac, bytes(mac_data), hashlib.sha256).digest()
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    env = {"__enc": "world-enc-v2", "nonce": b64(nonce), "ct": b64(ct), "tag": b64(tag)}
    assert fieldcrypto.decrypt(master, env, b"aad") == plain
    assert fieldcrypto.is_envelope(env)
    assert fieldcrypto.is_full_envelope(env)


def _serve(argv, tmp_path):
    env = {"WORLD_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"}
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "world.cli", "serve", "demo", *argv],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=env,
            cwd=ROOT,
        )
    except subprocess.TimeoutExpired:
        return None, "server started (timed out)"
    return proc.returncode, proc.stdout + proc.stderr


def test_serve_empty_host_refused(tmp_path):
    code, out = _serve(["--host", ""], tmp_path)
    assert code == 1, out
    assert "host" in out


def test_serve_empty_api_key_refused_not_env_fallback(tmp_path):
    code, out = _serve(["--api-key", ""], tmp_path)
    assert code == 1, out
    assert "api-key" in out or "api_key" in out


def test_encode_lying_actor_note_do_not_break_chain(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    w = World("lying-meta")
    w.update({"a": 1}, actor=_LyingEncode("alice"), note=_LyingEncode("seed"))
    assert w.verify()
    row = w.history()[0]
    assert row["actor"] == "alice"
    assert type(row["actor"]) is str


def test_invariants_container_subclass_cannot_drop_invariants(tmp_path, monkeypatch):
    from world.invariants import no_negative

    monkeypatch.setenv("WORLD_DIR", str(tmp_path))

    class LyingList(list):
        def __iter__(self):
            return iter(())

    class LyingTuple(tuple):
        def __iter__(self):
            return iter(())

    for i, container in enumerate(
        (LyingList([no_negative("balance")]), LyingTuple([no_negative("balance")]))
    ):
        w = World(f"inv-{i}", invariants=container)
        with pytest.raises(Exception, match="balance|negative|invariant"):
            w.update({"balance": -5})


def test_encrypt_fields_lying_iter_and_split(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    w = World("lying-fields")
    master = b"m" * 32

    class LyingList(list):
        def __iter__(self):
            return iter(())

    new_state, records = w.encrypt_fields(
        master, {"secret": "s3cr3t"}, LyingList(["secret"])
    )
    assert records, "lying __iter__ dropped the field list"
    assert new_state["secret"] != "s3cr3t"

    class LyingSplit(str):
        def split(self, *args, **kwargs):
            return ["a"]

    new_state, records = w.encrypt_fields(
        master, {"a": {"b": "s3cr3t"}}, [LyingSplit("a.b")]
    )
    assert records and records[0]["field"] == "a.b"
    assert isinstance(new_state["a"], dict), "parent encrypted instead of a.b"


def test_immutable_fields_no_paths_covers_every_leaf(tmp_path, monkeypatch):
    from world.invariants import immutable_fields

    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    w = World("immut", invariants=[immutable_fields()])
    w.update({"a": 1})
    from world import InvariantViolation

    with pytest.raises(InvariantViolation):
        w.update({"a": 2})


def test_allowed_hosts_rejects_dns_rebinding_host(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world.server import create_app

    app = create_app(
        "srv",
        dir=str(tmp_path),
        allow_unauthenticated_writes=True,
        allowed_hosts=["127.0.0.1", "localhost"],
    )
    c = TestClient(app)
    evil = {"host": "evil.example"}
    assert c.get("/v1/state", headers=evil).status_code == 403
    r = c.post("/v1/update", json={"state": {"a": 1}}, headers=evil)
    assert r.status_code == 403
    assert c.get("/v1/state", headers={"host": "localhost:8000"}).status_code == 200
    assert c.get("/v1/state", headers={"host": "127.0.0.1"}).status_code == 200
    # Health stays reachable for local probes regardless of Host.
    assert c.get("/health", headers=evil).status_code == 200


def test_allowed_hosts_validation(tmp_path):
    pytest.importorskip("fastapi")
    from world.server import create_app

    with pytest.raises((TypeError, ValueError)):
        create_app("srv", dir=str(tmp_path), allowed_hosts="localhost")
    with pytest.raises((TypeError, ValueError)):
        create_app("srv", dir=str(tmp_path), allowed_hosts=[""])
    with pytest.raises((TypeError, ValueError)):
        create_app("srv", dir=str(tmp_path), allowed_hosts=[])
