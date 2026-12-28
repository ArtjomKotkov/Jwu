import io
from pathlib import Path
import runpy
import sys
import tarfile
import zipfile

import pytest


@pytest.fixture
def check(tmp_path, monkeypatch):
    public = runpy.run_path(str(Path(__file__).parents[1] / "scripts/check_public.py"))
    terms = tmp_path / "names.txt"
    terms.write_text("Example-Internal\n")
    monkeypatch.setattr(sys, "argv", ["check_public.py", "--terms", str(terms)])
    main = public["main"]
    monkeypatch.setitem(main.__globals__, "worktree", lambda: [("README.md", b"Public documentation")])
    return main


def test_check_archive_names_and_contents_without_disclosure(check, tmp_path, capsys):
    assert check() == 0
    bundle = tmp_path / "client.zip"
    with zipfile.ZipFile(bundle, "w") as z:
        z.writestr("panel.js", b"Title: EXAMPLE-INTERNAL")
        z.writestr("media/inbound/personal.txt", b"example")
        z.writestr("private.bin", b"\x00")
    package = tmp_path / "source.tar.gz"
    with tarfile.open(package, "w:gz") as t:
        data = b"ses_" + b"x" * 24
        info = tarfile.TarInfo("notes.md")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    sys.argv.extend([str(bundle), str(package)])
    assert check() == 1
    output = capsys.readouterr().out
    for reason in ("private term", "private path", "binary", "session"):
        assert reason in output
    assert "EXAMPLE-INTERNAL" not in output and "personal.txt" not in output and "xxxxx" not in output


def test_outgoing_checks_metadata_and_intermediate_additions(check, monkeypatch, capsys):
    log = (b"commit:" + b"a" * 40 + b"\nExample-Internal <a@example.org>\nmessage\n"
           b"diff --git a/file b/file\n+data\ncommit:" + b"b" * 40 +
           b"\nExample <a@example.org>\nmessage\ndiff --git a/file b/file\n+ghp_" + b"x" * 36)
    monkeypatch.setitem(check.__globals__, "git", lambda *args: log)
    sys.argv.extend(["--base", "origin/main"])
    assert check() == 1
    output = capsys.readouterr().out
    assert "aaaaaaaaaa" in output and "bbbbbbbbbb" in output and "Example-Internal" not in output


@pytest.mark.parametrize("name,data", [
    ("jwu/agents/demo.md", b"---\nmodel: personal/local\n---\n"),
    ("src/jwu/skill_bundles/opencode/demo/SKILL.md", b"metadata:\n  opencode/autoinvoke: false"),
    ("jwu/skill_bundles/opencode_agents/demo.md", b"read: /home/demo/secrets/"),
    ("jwu-local-headers.json", b"{}"), ("backup/jwu-installed.json", b"{}"),
    ("jwu-question-format.md", b"settings"), ("private-terms.txt", b"terms"),
])
def test_private_profile_cannot_ship_in_sources_or_wheel(check, monkeypatch, name, data):
    monkeypatch.setitem(check.__globals__, "worktree", lambda: [(name, data)])
    assert check() == 1


def test_sensitive_filename_is_hidden(check, monkeypatch, capsys):
    name = "docs/ghp_" + "x" * 36 + ".md"
    monkeypatch.setitem(check.__globals__, "worktree", lambda: [(name, b"public")])
    assert check() == 1
    output = capsys.readouterr().out
    assert "<hidden>: private name" in output and "xxxxx" not in output
