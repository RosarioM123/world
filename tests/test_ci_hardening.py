"""T7 supply-chain guard: workflows stay least-privilege.

pages.yml already declares top-level permissions; ci.yml did
not, so its jobs ran with the repository default GITHUB_TOKEN
scope. These tests pin: every workflow declares top-level
permissions, no workflow grants write-all, write scopes appear
only in pages.yml where deployment needs them, and every action
is pinned to a version tag or full SHA, never a floating branch.
"""

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def _workflow_texts() -> dict[str, str]:
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(WORKFLOWS.glob("*.yml"))
    }


def test_every_workflow_declares_top_level_permissions():
    for name, text in _workflow_texts().items():
        assert re.search(r"^permissions:", text, re.MULTILINE), (
            f"{name} has no top-level permissions block; jobs would "
            "run with the default GITHUB_TOKEN scope"
        )


def test_no_workflow_grants_write_all():
    for name, text in _workflow_texts().items():
        assert "write-all" not in text, name


def test_write_scopes_only_where_deployment_needs_them():
    for name, text in _workflow_texts().items():
        writes = re.findall(r"^\s+([\w-]+):\s*write\s*$", text, re.MULTILINE)
        if name == "pages.yml":
            assert set(writes) <= {"pages", "id-token"}, writes
        else:
            assert writes == [], f"{name} grants write scopes {writes}"


def test_actions_pinned_to_tag_or_sha_not_branch():
    for name, text in _workflow_texts().items():
        for ref in re.findall(r"uses:\s*([\w./-]+@[\w.-]+)", text):
            pin = ref.rsplit("@", 1)[1]
            assert re.fullmatch(r"v\d+(\.\d+)*|[0-9a-f]{40}", pin), (
                f"{name}: {ref} is not pinned to a version tag or SHA"
            )
