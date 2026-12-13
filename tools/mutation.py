"""Seeded AST mutation testing for WORLD core modules.

Enumerates single-site mutants (comparison, arithmetic, boolean,
negation, and constant perturbations), samples them deterministically
from a recorded seed, and runs a targeted test subset against each
mutant in a copied source overlay. The repository tree is never
modified. A mutant is killed when the targeted tests fail, and
survives when they pass; survivors are reported with file, line,
and source segment so each one can be killed with a test or
documented as equivalent.

Usage:
    python tools/mutation.py --module src/world/invariants.py \
        --tests tests/test_world_invariants.py \
                tests/test_world_invariants_types.py \
        --sample 60 --seed 20261213 --json-out /tmp/mutation.json

This is a deliberately small, dependency-free runner. It does not
claim coverage-guided mutant selection or equivalence detection;
the score is meaningful only with the module, test subset, sample
size, and seed recorded next to it.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

_COMPARE_SWAPS: dict[type, type] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}
_BINOP_SWAPS: dict[type, type] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.Add,
    ast.Div: ast.Mult,
    ast.FloorDiv: ast.Div,
    ast.Mod: ast.Mult,
    ast.Pow: ast.Mult,
    ast.BitOr: ast.BitAnd,
    ast.BitAnd: ast.BitOr,
}


@dataclass(frozen=True)
class Mutant:
    index: int
    kind: str
    lineno: int
    segment: str
    description: str


def _preorder(node: ast.AST):
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _preorder(child)


def _annotation_node_ids(tree: ast.AST) -> set[int]:
    # Mutants inside type annotations are equivalent under
    # `from __future__ import annotations` (never evaluated), so
    # they are excluded rather than counted as survivors.
    skip: set[int] = set()
    for node in _preorder(tree):
        annotation = None
        if isinstance(node, (ast.AnnAssign, ast.arg)):
            annotation = node.annotation
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            annotation = node.returns
        if annotation is not None:
            skip.update(id(child) for child in _preorder(annotation))
    return skip


def _sites(tree: ast.AST, source: str) -> list[Mutant]:
    sites: list[Mutant] = []
    skip = _annotation_node_ids(tree)
    # Preorder, matching _Apply's counting exactly. ast.walk is
    # breadth-first and would label mutants with the wrong site.
    for node in _preorder(tree):
        if id(node) in skip:
            continue
        segment = ast.get_source_segment(source, node) or ""
        segment = " ".join(segment.split())[:100]
        if isinstance(node, ast.Compare):
            for op in node.ops:
                if type(op) in _COMPARE_SWAPS:
                    sites.append(
                        Mutant(
                            len(sites),
                            "compare",
                            node.lineno,
                            segment,
                            f"{type(op).__name__} -> "
                            f"{_COMPARE_SWAPS[type(op)].__name__}",
                        )
                    )
        elif isinstance(node, ast.BinOp) and type(node.op) in _BINOP_SWAPS:
            sites.append(
                Mutant(
                    len(sites),
                    "binop",
                    node.lineno,
                    segment,
                    f"{type(node.op).__name__} -> "
                    f"{_BINOP_SWAPS[type(node.op)].__name__}",
                )
            )
        elif isinstance(node, ast.BoolOp):
            sites.append(
                Mutant(
                    len(sites),
                    "boolop",
                    node.lineno,
                    segment,
                    f"{type(node.op).__name__} -> "
                    f"{'Or' if isinstance(node.op, ast.And) else 'And'}",
                )
            )
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.USub)):
            sites.append(
                Mutant(
                    len(sites),
                    "negation",
                    node.lineno,
                    segment,
                    f"drop {type(node.op).__name__}",
                )
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            sites.append(
                Mutant(
                    len(sites),
                    "constant",
                    node.lineno,
                    segment,
                    f"{node.value} -> {not node.value}",
                )
            )
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, int)
            and not isinstance(node.value, bool)
        ):
            sites.append(
                Mutant(
                    len(sites),
                    "constant",
                    node.lineno,
                    segment,
                    f"{node.value} -> {node.value + 1}",
                )
            )
    return sites


def enumerate_mutants(source: str) -> list[Mutant]:
    """All single-site mutants in ``source``, in walk order."""
    return _sites(ast.parse(source), source)


class _Apply(ast.NodeTransformer):
    """Apply exactly the mutant at ``target_index`` in walk order.

    Counting must mirror ``_sites`` exactly: compare nodes count one
    site per operator, every other node at most one.
    """

    def __init__(self, target_index: int, skip: set[int]) -> None:
        self.target = target_index
        self.counter = 0
        self.skip = skip

    def _hit(self, node: ast.AST) -> bool:
        if id(node) in self.skip:
            return False
        hit = self.counter == self.target
        self.counter += 1
        return hit

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        new_ops = []
        for op in node.ops:
            if type(op) in _COMPARE_SWAPS and self._hit(node):
                new_ops.append(_COMPARE_SWAPS[type(op)]())
            else:
                new_ops.append(op)
        node.ops = new_ops
        self.generic_visit(node)
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        if type(node.op) in _BINOP_SWAPS and self._hit(node):
            node.op = _BINOP_SWAPS[type(node.op)]()
        self.generic_visit(node)
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        if self._hit(node):
            node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        self.generic_visit(node)
        return node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        hit = isinstance(node.op, (ast.Not, ast.USub)) and self._hit(node)
        self.generic_visit(node)
        if hit:
            return node.operand
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        # One _hit per constant site. bool is a subclass of int,
        # so branching on both with separate _hit calls counted
        # every bool literal twice in apply while enumeration
        # counted it once, shifting every later mutant onto the
        # wrong site under the enumerated label.
        if isinstance(node.value, bool):
            if self._hit(node):
                node.value = not node.value
        elif isinstance(node.value, int) and self._hit(node):
            node.value = node.value + 1
        return node


def apply_mutant(source: str, mutant: Mutant) -> str:
    """Return ``source`` with exactly ``mutant`` applied."""
    tree = ast.parse(source)
    mutated = _Apply(mutant.index, _annotation_node_ids(tree)).visit(tree)
    ast.fix_missing_locations(mutated)
    return ast.unparse(mutated) + "\n"


def run_mutants(
    module: Path,
    tests: list[str],
    sample: int,
    seed: int,
    *,
    repo: Path | None = None,
    timeout: int = 120,
) -> dict:
    """Run a seeded sample of mutants; return the score report."""
    repo = repo or Path(__file__).resolve().parent.parent
    source = module.read_text(encoding="utf-8")
    mutants = enumerate_mutants(source)
    rng = random.Random(seed)
    chosen = rng.sample(mutants, min(sample, len(mutants)))
    chosen.sort(key=lambda mutant: mutant.index)

    results = []
    with tempfile.TemporaryDirectory(prefix="world-mutation-") as tmp:
        overlay = Path(tmp) / "overlay"
        shutil.copytree(repo / "src" / "world", overlay / "world")
        target_rel = module.resolve().relative_to((repo / "src").resolve())
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(overlay), str(repo / "src"), env.get("PYTHONPATH", "")]
        )
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for mutant in chosen:
            (overlay / target_rel).write_text(
                apply_mutant(source, mutant), encoding="utf-8"
            )
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        *tests,
                        "-q",
                        "-p",
                        "no:cacheprovider",
                        "-x",
                        "--no-cov",
                    ],
                    cwd=repo,
                    check=False,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                killed = proc.returncode != 0
                detail_lines = (proc.stdout + proc.stderr).strip().splitlines()
                detail = detail_lines[-1][:200] if detail_lines else ""
            except subprocess.TimeoutExpired:
                killed = True
                detail = f"timeout after {timeout}s (counted killed)"
            results.append({**asdict(mutant), "killed": killed, "detail": detail})
    killed_count = sum(1 for result in results if result["killed"])
    return {
        "module": str(module),
        "tests": tests,
        "seed": seed,
        "mutants_total": len(mutants),
        "mutants_sampled": len(results),
        "killed": killed_count,
        "survived": len(results) - killed_count,
        "score": (killed_count / len(results)) if results else None,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", required=True)
    parser.add_argument("--tests", nargs="+", required=True)
    parser.add_argument("--sample", type=int, default=60)
    parser.add_argument("--seed", type=int, default=20261213)
    parser.add_argument("--json-out")
    args = parser.parse_args(argv)

    report = run_mutants(Path(args.module), args.tests, args.sample, args.seed)
    print(
        f"{report['module']}: {report['killed']}/{report['mutants_sampled']} "
        f"killed (score {report['score']:.3f}), "
        f"{report['mutants_total']} mutants total, seed {report['seed']}"
    )
    for result in report["results"]:
        if not result["killed"]:
            print(
                f"  SURVIVED line {result['lineno']} [{result['kind']}] "
                f"{result['description']}: {result['segment']}"
            )
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
