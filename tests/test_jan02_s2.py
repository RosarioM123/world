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


def test_spec_text_canonicalized_and_blank_lookalikes_rejected():
    # Requirements were only stripped: composed vs decomposed
    # "cafe" counted as two requirements, and a braille-blank
    # title/requirement/check locked as a visually empty spec.
    from world.contracts import LockedSpec, TestContract

    with pytest.raises(ValueError, match="unique"):
        LockedSpec("s", "t", ("café", "cafe\u0301"),
                   (TestContract("a", "x"),))
    with pytest.raises(ValueError, match="unique"):
        LockedSpec("s", "t", ("ab", "a\u200bb"),
                   (TestContract("a", "x"),))
    with pytest.raises(ValueError):
        LockedSpec("s", "\u2800", ("r",), (TestContract("a", "x"),))
    with pytest.raises(ValueError):
        LockedSpec("s", "t", ("\u2800",), (TestContract("a", "x"),))
    with pytest.raises(ValueError):
        TestContract("a", "\u2800")
    spec = LockedSpec("s", "cafe\u0301 title", ("cafe\u0301 req",),
                      (TestContract("a", "x"),))
    assert spec.title == "café title"
    assert spec.requirements == ("café req",)
