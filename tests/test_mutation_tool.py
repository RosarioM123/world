"""Unit tests for tools/mutation.py enumeration and application.

The enumeration order must match the apply counting exactly;
a breadth-first enumeration once labeled mutants with the wrong
site, which made survivor reports misleading. These tests pin
preorder labeling on a small source where every mutant is known.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from mutation import apply_mutant, enumerate_mutants

SOURCE = "def f(a, b):\n    if not a and b < 3:\n        return a + 1\n    return -b\n"


def test_enumeration_is_preorder_with_known_sites():
    mutants = enumerate_mutants(SOURCE)
    assert [(m.kind, m.description) for m in mutants] == [
        ("boolop", "And -> Or"),
        ("negation", "drop Not"),
        ("compare", "Lt -> LtE"),
        ("constant", "3 -> 4"),
        ("binop", "Add -> Sub"),
        ("constant", "1 -> 2"),
        ("negation", "drop USub"),
    ]


def test_apply_mutant_changes_exactly_the_labeled_site():
    mutants = enumerate_mutants(SOURCE)
    expected = [
        "if not a or b < 3:",
        "if a and b < 3:",
        "if not a and b <= 3:",
        "if not a and b < 4:",
        "return a - 1",
        "return a + 2",
        "return b",
    ]
    for mutant, fragment in zip(mutants, expected, strict=True):
        assert fragment in apply_mutant(SOURCE, mutant)


def test_every_invariants_mutant_applies_and_parses():
    import ast

    source = (
        Path(__file__).resolve().parent.parent / "src" / "world" / "invariants.py"
    ).read_text(encoding="utf-8")
    mutants = enumerate_mutants(source)
    assert len(mutants) == 129  # +8 invariant-return/require_keys, Jan 2 s1
    baseline = ast.unparse(ast.parse(source)) + "\n"
    for mutant in mutants:
        mutated = apply_mutant(source, mutant)
        ast.parse(mutated)
        assert mutated != baseline, mutant


def test_apply_mutant_nested_unary_counts_preorder():
    # The operand of `not` contains its own sites. Enumeration
    # counts the negation before its children (preorder); apply
    # must count the same way or every later index lands on the
    # wrong site and survivor labels lie.
    source = "def f(a):\n    return not (a < 1) and a + 1\n"
    mutants = enumerate_mutants(source)
    assert [(m.kind, m.description) for m in mutants] == [
        ("boolop", "And -> Or"),
        ("negation", "drop Not"),
        ("compare", "Lt -> LtE"),
        ("constant", "1 -> 2"),
        ("binop", "Add -> Sub"),
        ("constant", "1 -> 2"),
    ]
    expected = [
        "return not a < 1 or a + 1",
        "return a < 1 and a + 1",
        "return not a <= 1 and a + 1",
        "return not a < 2 and a + 1",
        "return not a < 1 and a - 1",
        "return not a < 1 and a + 2",
    ]
    for mutant, fragment in zip(mutants, expected, strict=True):
        assert fragment in apply_mutant(source, mutant), mutant


def test_apply_mutant_bool_constant_counts_once():
    # bool is a subclass of int: visit_Constant must count a bool
    # site once, not once per branch, or every mutant after the
    # first bool literal lands on the wrong site while keeping
    # the enumerated label. Survivor reports then lie.
    source = "def f(a):\n    flag = True\n    return a + 1 if flag else a - 1\n"
    mutants = enumerate_mutants(source)
    assert [(m.kind, m.description) for m in mutants] == [
        ("constant", "True -> False"),
        ("binop", "Add -> Sub"),
        ("constant", "1 -> 2"),
        ("binop", "Sub -> Add"),
        ("constant", "1 -> 2"),
    ]
    expected = [
        "flag = False",
        "return a - 1 if flag else a - 1",
        "return a + 2 if flag else a - 1",
        "return a + 1 if flag else a + 1",
        "return a + 1 if flag else a - 2",
    ]
    for mutant, fragment in zip(mutants, expected, strict=True):
        assert fragment in apply_mutant(source, mutant), mutant
