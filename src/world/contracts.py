"""Locked specs with failing-test contracts (Bao-inspired builder gate).

An agent builder is handed a spec whose content hash is locked before
work starts, plus acceptance tests that must be observed *failing*
(red) before the build and *passing* (green) after it. A builder
cannot quietly edit the spec to match whatever it produced: any edit
changes the hash and the gate rejects it.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass
from typing import Any


def _plain_str(value: str) -> str:
    """Stored text, bypassing subclass overrides.

    A content_hash subclass with lying __eq__ read as locked and
    intact against any computed hash; a requirement subclass with
    lying __eq__/__hash__ defeated the uniqueness check.
    """
    return str.__str__(value)


def _reject_surrogates(label: str, value: str) -> None:
    try:
        str.encode(value, "utf-8")
    except UnicodeEncodeError:
        raise ValueError(
            f"{label} must not contain lone surrogates"
        ) from None


_BLANK_LOOKALIKES = "\u2800\u3164\uffa0"


def _canonical_text(value: str) -> str:
    """NFC with format/control chars dropped, stripped.

    The same visible text must be one identity everywhere in a
    spec, not only in test names: composed vs decomposed "cafe"
    was two requirements, and a braille blank was a title.
    """
    return "".join(
        ch
        for ch in unicodedata.normalize("NFC", _plain_str(value))
        if unicodedata.category(ch) not in ("Cf", "Cc")
    ).strip()


def _is_blank_lookalike(value: str) -> bool:
    return not value.strip(_BLANK_LOOKALIKES)


def _plain_test(test: TestContract) -> TestContract:
    """Rebuild a plain TestContract from stored fields."""
    fields = vars(test)
    try:
        return TestContract(
            _plain_str(fields["name"]), _plain_str(fields["check"])
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("acceptance test record is malformed") from exc


def _materialize(value: object) -> tuple | None:
    if isinstance(value, (str, bytes, dict, set, frozenset)):
        return None
    try:
        return tuple(value)  # type: ignore[arg-type]
    except TypeError:
        return None


@dataclass(frozen=True)
class TestContract:
    __test__ = False  # not a pytest test class

    name: str
    # How the test is run (command, file, or check description). World
    # records the contract; executing it is the builder harness's job.
    check: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("acceptance test name must not be empty")
        if not isinstance(self.check, str) or not self.check.strip():
            raise ValueError("acceptance test check must not be empty")
        _reject_surrogates("acceptance test name", self.name)
        _reject_surrogates("acceptance test check", self.check)
        # " a" and "a " are one test identity, not two tests whose
        # results dict keys differ only by padding.
        # NFC + drop format chars, as tier names do: composed vs
        # decomposed "é" is one visible test, not two.
        canonical = _canonical_text(self.name)
        if _is_blank_lookalike(canonical):
            raise ValueError("acceptance test name must not be empty")
        check = _canonical_text(self.check)
        if _is_blank_lookalike(check):
            raise ValueError("acceptance test check must not be empty")
        object.__setattr__(self, "name", canonical)
        object.__setattr__(self, "check", check)


@dataclass(frozen=True)
class LockedSpec:
    spec_id: str
    title: str
    requirements: tuple[str, ...]
    acceptance_tests: tuple[TestContract, ...]
    content_hash: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.spec_id, str) or not self.spec_id.strip():
            raise ValueError("spec_id must not be empty")
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("spec title must not be empty")
        _reject_surrogates("spec_id", self.spec_id)
        _reject_surrogates("spec title", self.title)
        # Freeze sequence inputs into tuples: a caller-held list
        # mutated after lock() would otherwise change the spec's
        # content under its sealed hash. A bare string is one
        # requirement typed wrong, not an iterable of requirements.
        # Only ordered sequences: a set's iteration order varies per
        # process (hash seed), so a spec locked from a set has a
        # content hash nobody can reproduce; a dict silently drops
        # its values. Generators are materialized, not consumed by
        # the type check and then reported empty.
        requirements = _materialize(self.requirements)
        if requirements is None or not all(
            isinstance(req, str) for req in requirements
        ):
            raise ValueError("requirements must be a sequence of strings")
        tests = _materialize(self.acceptance_tests)
        if tests is None or not all(
            isinstance(test, TestContract) for test in tests
        ):
            raise ValueError(
                "acceptance_tests must be a sequence of TestContract"
            )
        object.__setattr__(self, "requirements", requirements)
        object.__setattr__(self, "acceptance_tests", tests)
        object.__setattr__(self, "spec_id", _canonical_text(self.spec_id))
        object.__setattr__(self, "title", _canonical_text(self.title))
        object.__setattr__(
            self, "requirements",
            tuple(_canonical_text(req) for req in self.requirements),
        )
        object.__setattr__(
            self,
            "acceptance_tests",
            tuple(_plain_test(test) for test in self.acceptance_tests),
        )
        if _is_blank_lookalike(self.spec_id):
            raise ValueError("spec_id must not be empty")
        if _is_blank_lookalike(self.title):
            raise ValueError("spec title must not be empty")
        if any(_is_blank_lookalike(req) for req in self.requirements):
            raise ValueError("requirements must not be blank")
        for req in self.requirements:
            _reject_surrogates("requirement", req)
        if len(set(self.requirements)) != len(self.requirements):
            raise ValueError("requirements must be unique")
        # Non-empty at construction, not only in lock(): a vacuous
        # spec built directly (or via from_dict) with its computed
        # hash supplied passed both gates proving nothing.
        if not self.requirements:
            raise ValueError("a spec needs at least one requirement")
        if not self.acceptance_tests:
            raise ValueError("a spec needs at least one acceptance test")
        names = [t.name for t in self.acceptance_tests]
        if len(set(names)) != len(names):
            raise ValueError("acceptance test names must be unique")
        if not isinstance(self.content_hash, str):
            # Direct construction skipped the check from_dict
            # enforces, producing a spec that cannot round-trip.
            raise ValueError(  # noqa: TRY004 - payload shape
                "content_hash must be a string"
            )
        object.__setattr__(self, "content_hash", _plain_str(self.content_hash))

    def canonical(self) -> str:
        return json.dumps(
            {
                "spec_id": self.spec_id,
                "title": self.title,
                "requirements": list(self.requirements),
                "acceptance_tests": [
                    {"name": t.name, "check": t.check}
                    for t in self.acceptance_tests
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def computed_hash(self) -> str:
        return hashlib.sha256(self.canonical().encode("utf-8")).hexdigest()

    def lock(self) -> LockedSpec:
        """Return a copy sealed with its content hash."""
        if not self.acceptance_tests:
            raise ValueError("a locked spec needs at least one acceptance test")
        names = [t.name for t in self.acceptance_tests]
        if len(set(names)) != len(names):
            raise ValueError("acceptance test names must be unique")
        return LockedSpec(
            self.spec_id,
            self.title,
            self.requirements,
            self.acceptance_tests,
            self.computed_hash(),
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready form, content hash included for verification."""
        return {
            "spec_id": self.spec_id,
            "title": self.title,
            "requirements": list(self.requirements),
            "acceptance_tests": [
                {"name": t.name, "check": t.check}
                for t in self.acceptance_tests
            ],
            "content_hash": self.content_hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LockedSpec:
        """Rebuild a spec from :meth:`to_dict` output.

        The stored hash is carried over, not recomputed, so a spec
        edited in transit still fails ``is_locked_and_intact``.
        Types are checked, not coerced: ``requirements="abc"`` is a
        malformed payload, not three one-letter requirements, and a
        numeric spec_id is not silently stringified into a new spec.
        """
        if not isinstance(data, dict):
            raise ValueError(  # noqa: TRY004 - payload shape
                "spec payload must be a JSON object"
            )
        unknown = set(data) - {
            "spec_id", "title", "requirements",
            "acceptance_tests", "content_hash",
        }
        if unknown:
            # Silently dropping fields lets a payload claim approval
            # or optionality the locked hash never covered.
            raise ValueError(
                f"spec payload has unknown keys {sorted(unknown, key=str)}"
            )
        requirements = data.get("requirements")
        tests = data.get("acceptance_tests")
        if not isinstance(requirements, (list, tuple)):
            raise ValueError(  # noqa: TRY004 - payload shape
                "spec requirements must be a list of strings"
            )
        if not isinstance(tests, (list, tuple)) or not all(
            isinstance(t, dict) for t in tests
        ):
            raise ValueError(
                "spec acceptance_tests must be a list of objects"
            )
        for test in tests:
            extra = set(test) - {"name", "check"}
            if extra:
                raise ValueError(
                    "spec acceptance test has unknown keys "
                    f"{sorted(extra, key=str)}"
                )
        content_hash = data.get("content_hash", "")
        if not isinstance(content_hash, str):
            raise ValueError(  # noqa: TRY004 - payload shape
                "spec content_hash must be a string"
            )
        return cls(
            spec_id=data.get("spec_id"),  # type: ignore[arg-type]
            title=data.get("title"),  # type: ignore[arg-type]
            requirements=tuple(requirements),
            acceptance_tests=tuple(
                TestContract(t.get("name"), t.get("check"))
                for t in tests
            ),
            content_hash=content_hash,
        )

    @property
    def is_locked_and_intact(self) -> bool:
        return bool(self.content_hash) and self.content_hash == self.computed_hash()


@dataclass(frozen=True)
class GateVerdict:
    accepted: bool
    reasons: tuple[str, ...]


def _plain_spec(spec: LockedSpec) -> LockedSpec | None:
    """Rebuild a plain LockedSpec from stored fields, or None.

    A LockedSpec subclass overriding is_locked_and_intact (or a
    spec mutated after locking) must not talk the gate into
    accepting work against a spec that was never sealed.
    """
    if not isinstance(spec, LockedSpec):
        return None
    fields = vars(spec)
    try:
        return LockedSpec(
            spec_id=fields["spec_id"],
            title=fields["title"],
            requirements=fields["requirements"],
            acceptance_tests=fields["acceptance_tests"],
            content_hash=fields["content_hash"],
        )
    except (KeyError, TypeError, ValueError):
        return None


def _snapshot_results(results: dict[str, bool]) -> dict[str, bool] | None:
    """Stored items of a results dict, bypassing subclass overrides.

    A dict subclass with lying __contains__/__getitem__ passed the
    green gate with no test ever run.
    """
    if not isinstance(results, dict):
        return None
    return {
        _plain_str(key) if isinstance(key, str) else key: value
        for key, value in dict.items(results)
    }


class ContractGate:
    """Red-before-build, green-after-build, hash unchanged throughout."""

    @staticmethod
    def _result_shape_reasons(
        results: dict[str, bool], phase: str
    ) -> list[str]:
        # Truthiness is not a verdict: "false" (string), 1, and None
        # from a JSON-decoded harness must never read as a pass.
        if not isinstance(results, dict):
            return [f"{phase} phase: results must be a dict of bool"]
        return [
            f"{phase} phase: result for {name!r} is not a bool"
            for name, value in sorted(results.items(), key=lambda kv: str(kv[0]))
            if not isinstance(value, bool)
        ]

    @staticmethod
    def _unknown_results(
        spec: LockedSpec, results: dict[str, bool], phase: str
    ) -> list[str]:
        if not isinstance(results, dict):
            return []
        known = {test.name for test in spec.acceptance_tests}
        return [
            f"{phase} phase: result for unknown test {name!r}"
            for name in sorted(set(results) - known, key=str)
        ]

    def check_red(self, spec: LockedSpec, results: dict[str, bool]) -> GateVerdict:
        """Before building: every acceptance test must exist and fail.

        A test that already passes proves nothing about the build; a
        missing test means the contract was never actually run.
        """
        plain = _plain_spec(spec)
        if plain is None:
            return GateVerdict(False, ("spec record is malformed",))
        spec = plain
        snapshot = _snapshot_results(results)
        if snapshot is not None:
            results = snapshot
        reasons: list[str] = []
        if not spec.is_locked_and_intact:
            reasons.append("spec is not locked or its hash does not match content")
        reasons.extend(self._result_shape_reasons(results, "red"))
        reasons.extend(self._unknown_results(spec, results, "red"))
        for test in spec.acceptance_tests:
            if not isinstance(results, dict) or test.name not in results:
                reasons.append(f"red phase: {test.name} was not run")
            elif results[test.name] is True:
                reasons.append(
                    f"red phase: {test.name} already passes before the build"
                )
        return GateVerdict(not reasons, tuple(reasons) or ("red phase clean",))

    def check_green(
        self,
        spec: LockedSpec,
        results: dict[str, bool],
        *,
        builder_spec_hash: str,
    ) -> GateVerdict:
        """After building: same locked hash, every test present and passing."""
        plain = _plain_spec(spec)
        if plain is None:
            return GateVerdict(False, ("spec record is malformed",))
        spec = plain
        snapshot = _snapshot_results(results)
        if snapshot is not None:
            results = snapshot
        reasons: list[str] = []
        if not spec.is_locked_and_intact:
            reasons.append("spec is not locked or its hash does not match content")
        reasons.extend(self._result_shape_reasons(results, "green"))
        reasons.extend(self._unknown_results(spec, results, "green"))
        if not isinstance(builder_spec_hash, str) or (
            _plain_str(builder_spec_hash) != spec.content_hash
        ):
            reasons.append("builder worked against a different spec hash")
        for test in spec.acceptance_tests:
            if not isinstance(results, dict) or test.name not in results:
                reasons.append(f"green phase: {test.name} was not run")
            elif results[test.name] is not True:
                reasons.append(f"green phase: {test.name} still fails")
        return GateVerdict(not reasons, tuple(reasons) or ("contract satisfied",))
