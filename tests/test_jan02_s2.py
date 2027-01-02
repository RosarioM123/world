"""Jan 2 session 2: probe-driven hardening."""

from __future__ import annotations

import pytest


def test_test_contract_rejects_lone_surrogates():
    # Test name/check surrogates locked "intact" (canonical JSON
    # escapes them) but the spec could not be stored in a World.
    from world.contracts import TestContract

    with pytest.raises(ValueError, match="surrogates"):
        TestContract("a\ud800", "x")
    with pytest.raises(ValueError, match="surrogates"):
        TestContract("a", "x\ud800")
