"""docs/API.md claims to be the typed reference for every public
name. Pin that claim: every name in world.__all__ must appear in
the document, so adding a public export without documenting it
fails here instead of stranding a new developer.
"""

from pathlib import Path

import world

ROOT = Path(__file__).resolve().parent.parent


def test_every_public_name_is_in_api_doc():
    api_doc = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
    missing = [name for name in world.__all__ if name not in api_doc]
    assert missing == [], f"public names missing from docs/API.md: {missing}"
