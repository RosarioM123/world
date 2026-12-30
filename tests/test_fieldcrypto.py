"""Direct tests for the fieldcrypto envelope primitives.

The World-level encryption tests exercise these functions only
through ``update_encrypted`` with well-formed envelopes. The
malformed-envelope and key-validation paths of the module itself
were untested: a hand-built or corrupted envelope must fail with
``DecryptionError``, never with a bare KeyError or a silent
mis-decode.
"""

import pytest

from world import fieldcrypto

MASTER = b"m" * 32
AAD = b"field:secret"


def test_encrypt_decrypt_roundtrip():
    env = fieldcrypto.encrypt(MASTER, b"hello", AAD)
    assert fieldcrypto.is_envelope(env)
    assert fieldcrypto.decrypt(MASTER, env, AAD) == b"hello"


def test_encrypt_rejects_short_master_key():
    with pytest.raises(ValueError, match="at least 16 bytes"):
        fieldcrypto.encrypt(b"short", b"hello", AAD)


def test_decrypt_rejects_wrong_key_and_wrong_aad():
    env = fieldcrypto.encrypt(MASTER, b"hello", AAD)
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(b"x" * 32, env, AAD)
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, env, b"field:other")


def test_decrypt_rejects_non_envelope_and_missing_fields():
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, {"nope": 1}, AAD)
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, {"__enc": "world-enc-v1"}, AAD)
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, "not-a-dict", AAD)


def test_decrypt_rejects_bad_base64_and_short_fields():
    env = fieldcrypto.encrypt(MASTER, b"hello", AAD)
    bad_ct = dict(env, ct="!!!not-base64!!!")
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, bad_ct, AAD)
    short_nonce = dict(env, nonce=fieldcrypto._b64(b"tiny"))
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, short_nonce, AAD)
    short_tag = dict(env, tag=fieldcrypto._b64(b"tiny"))
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, short_tag, AAD)


def test_decrypt_rejects_tampered_ciphertext():
    env = fieldcrypto.encrypt(MASTER, b"hello", AAD)
    raw = bytearray(fieldcrypto._unb64(env["ct"]))
    raw[0] ^= 0xFF
    tampered = dict(env, ct=fieldcrypto._b64(bytes(raw)))
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, tampered, AAD)


def test_is_envelope_rejects_lookalikes():
    assert not fieldcrypto.is_envelope({"__enc": "other"})
    assert not fieldcrypto.is_envelope("world-enc-v1")
    assert not fieldcrypto.is_envelope(None)


def test_value_codec_roundtrip():
    for value in ("text", 42, 1.5, True, None, ["a", 1], {"k": "v"}):
        assert fieldcrypto.decode_value(fieldcrypto.encode_value(value)) == value


def test_key_fingerprint_rejects_short_keys():
    for short in (b"", b"x", b"x" * 15):
        with pytest.raises(ValueError, match="at least 16 bytes"):
            fieldcrypto.key_fingerprint(short)
    assert len(fieldcrypto.key_fingerprint(b"x" * 16)) == 16
