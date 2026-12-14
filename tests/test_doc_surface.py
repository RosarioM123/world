"""Guard tests for the public documentation surface (T9).

The showcase claim is only as good as its maintenance: every
top-level export and every public module must be named in the API
reference, and the suite count published on the README, STATUS,
and the demo page must be one number with one date, so a stale
count on any surface fails CI instead of misleading a reader.
"""

import pkgutil
import re
from pathlib import Path

import world

ROOT = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_every_top_level_export_is_in_api_reference():
    api = _read("docs/API.md")
    missing = [n for n in dir(world) if not n.startswith("_") and n not in api]
    assert missing == [], f"exports missing from docs/API.md: {missing}"


def test_every_public_module_is_documented():
    api = _read("docs/API.md")
    readme = _read("README.md")
    modules = [m.name for m in pkgutil.iter_modules(world.__path__)]
    missing = [m for m in modules if m not in api and m not in readme]
    assert missing == [], f"modules documented nowhere: {missing}"


def _readme_count() -> int:
    m = re.search(r"(\d+) tests in the suite", _read("README.md"))
    assert m, "README suite count not found"
    return int(m.group(1))


def test_published_suite_counts_agree():
    readme_count = _readme_count()
    status = re.search(r"\*\*Tests:\*\* (\d+) passing", _read("STATUS.md"))
    assert status, "STATUS suite count not found"
    assert int(status.group(1)) == readme_count
    page = re.search(r"with (\d+) tests passing", _read("docs/index.html"))
    assert page, "demo page suite count not found"
    assert int(page.group(1)) == readme_count, (
        "docs/index.html count is stale against README/STATUS"
    )


def test_readme_count_date_matches_status_date():
    readme = re.search(r"\(count as of (\d{4}-\d{2}-\d{2})", _read("README.md"))
    assert readme, "README count date not found"
    status = re.search(r"\*\*Updated (\d{4}-\d{2}-\d{2})\*\*", _read("STATUS.md"))
    assert status, "STATUS updated date not found"
    assert readme.group(1) == status.group(1)


def test_current_surfaces_have_no_em_dashes():
    surfaces = [
        "README.md",
        "STATUS.md",
        "pyproject.toml",
        "docs/API.md",
        "docs/GUARANTEES_AND_LIMITATIONS.md",
        "docs/architecture.md",
        "docs/index.html",
    ]
    surfaces += [
        str(p.relative_to(ROOT)) for p in sorted((ROOT / "src/world").rglob("*.py"))
    ]
    offenders = [rel for rel in surfaces if "\u2014" in _read(rel)]
    assert offenders == [], f"em dashes in current surfaces: {offenders}"
