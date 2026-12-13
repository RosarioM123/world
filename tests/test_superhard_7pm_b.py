"""Super hard mode 19:00 session, area B regression tests.

Each test pins a confirmed adversarial finding: the repro was
verified against the pre-fix code before the fix landed.
"""

from __future__ import annotations

import pytest

from world import ed25519
from world.actors import Actor, ActorRegistry


def _scalar_point(k: int) -> bytes:
    return ed25519._encodepoint(ed25519._scalarmult(ed25519._BASE_EXT, k))


def _forge(k: int, message: bytes) -> bytes:
    """Signature under A = k*B with public discrete log k."""
    public = _scalar_point(k)
    r = 12345
    big_r = _scalar_point(r)
    h = ed25519._hint(big_r + public + message)
    s = (r + h * k) % ed25519._L
    return big_r + s.to_bytes(32, "little")


# --- 1. Small-scalar public keys are forgeable -------------------------


@pytest.mark.parametrize("k", [1, 2, 3, 8, 100, 16384])
def test_small_scalar_public_key_rejected(k):
    public = _scalar_point(k)
    assert not ed25519.is_valid_public_key(public)
    assert not ed25519.checkvalid(_forge(k, b"hi"), b"hi", public)
    with pytest.raises(ValueError, match="not a valid"):
        Actor("mallory", public_key_hex=public.hex())


@pytest.mark.parametrize("k", [1, 2, 8, 16384])
def test_near_order_scalar_public_key_rejected(k):
    # (L - k) * B has discrete log L - k, equally public.
    public = _scalar_point(ed25519._L - k)
    assert not ed25519.is_valid_public_key(public)
    assert not ed25519.checkvalid(
        _forge(ed25519._L - k, b"hi"), b"hi", public
    )
    with pytest.raises(ValueError, match="not a valid"):
        Actor("mallory", public_key_hex=public.hex())


def test_legit_keypair_unaffected_by_small_scalar_rejection():
    secret, public = ed25519.create_keypair(b"\x07" * 32)
    assert ed25519.is_valid_public_key(public)
    sig = ed25519.signature(b"hi", secret, public)
    assert ed25519.checkvalid(sig, b"hi", public)
    registry = ActorRegistry()
    registry.register(Actor("alice", public_key_hex=public.hex()))
    assert registry.get("alice") is not None
