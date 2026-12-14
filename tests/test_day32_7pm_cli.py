"""Day 32 19:00 probe A CLI regressions."""

import sys

from world.cli import main


def test_import_accepts_u2028_inside_string(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path / "worlds"))
    row = {
        "seq": 1,
        "timestamp": "2026-12-13T00:00:00+00:00",
        "actor": "alice",
        "note": "",
        "status": "COMMITTED",
        "state": {"x": "a\u2028b"},
        "hash": "0" * 64,
    }
    # Headerless row: hash will not verify as a chain, so instead
    # assert the parse error is not the splitlines breakage. Use a
    # real export with the separator planted in state text.
    from world import World

    src = World("src", dir=tmp_path / "worlds")
    src.update({"x": "a\u2028b"}, actor="alice")
    export = tmp_path / "export.jsonl"
    assert (
        main(
            ["--dir", str(tmp_path / "worlds"), "export", "src", "--file", str(export)]
        )
        == 0
    )
    text = export.read_text(encoding="utf-8")
    # Rewrite the state string unescaped, as an external producer
    # with ensure_ascii=False would emit it.
    text = text.replace("a\\u2028b", "a\u2028b")
    export.write_text(text, encoding="utf-8")
    assert (
        main(
            ["--dir", str(tmp_path / "worlds"), "import", "dst", "--file", str(export)]
        )
        == 0
    )
    assert World("dst", dir=tmp_path / "worlds").state() == {"x": "a\u2028b"}
    assert row["state"]["x"] == "a\u2028b"


def test_closed_stdin_is_clean_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", None)
    code = main(["--dir", str(tmp_path), "update", "demo", "--file", "-"])
    assert code == 1
    assert "stdin" in capsys.readouterr().err


def test_invariants_module_raising_is_clean_error(tmp_path, monkeypatch, capsys):
    mod = tmp_path / "bad_invariants.py"
    mod.write_text("raise RuntimeError('boom at import')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    code = main(
        [
            "--dir",
            str(tmp_path),
            "serve",
            "demo",
            "--invariants",
            "bad_invariants:INVS",
        ]
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "bad_invariants" in err
    assert "Traceback" not in err


def test_invariants_module_syntax_error_is_clean(tmp_path, monkeypatch, capsys):
    mod = tmp_path / "syntax_invariants.py"
    mod.write_text("def broken(:\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    code = main(
        [
            "--dir",
            str(tmp_path),
            "serve",
            "demo",
            "--invariants",
            "syntax_invariants:INVS",
        ]
    )
    assert code == 1
    assert "Traceback" not in capsys.readouterr().err
