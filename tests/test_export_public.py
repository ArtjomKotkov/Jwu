import hashlib
import json
import os
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest


BASE = "a" * 40


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import export_public as export

    root = tmp_path / "checkout"
    main = tmp_path / "main"
    main.mkdir()
    terms = tmp_path / "terms"
    terms.write_text("Example-Internal\n")
    names = ["README.md", "pyproject.toml", "src/jwu/__init__.py", "docs/deleted.md"]
    for name in names[:-1]:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("current")
    inventory = "src/jwu/skill_bundles/public.json"
    names.append(inventory)
    (root / inventory).parent.mkdir(parents=True)
    (root / inventory).write_text(json.dumps(dict(skills=[], agents=[], opencode_agents=[], opencode_skills=[])))
    state = SimpleNamespace(root=root, main=main, terms=terms, names=names, export=export,
                            ancestor=BASE, unmerged=b"", output=tmp_path / "sources.tar.gz",
                            args=["--terms", str(terms), "--base-sha", BASE])

    def git(argv, cwd, stderr):
        assert cwd == root and argv[0] == "jwu_git"
        return {
            ("rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"):
                f"{root}\n{main}/.git\n".encode(),
            ("rev-parse", "--verify", "refs/remotes/origin/main^{commit}"): BASE.encode(),
            ("merge-base", "HEAD", "refs/remotes/origin/main"): state.ancestor.encode(),
            ("ls-files", "--unmerged", "-z"): state.unmerged,
            ("ls-files", "-c", "-o", "--exclude-standard", "-z"): ("\0".join(names) + "\0").encode(),
            ("ls-tree", "-r", "--name-only", "-z", BASE): b"README.md\0",
        }[tuple(argv[1:])]

    monkeypatch.setattr(export.check, "ROOT", root)
    monkeypatch.setattr(export.check.subprocess, "check_output", git)
    return state


def preview(project, capsys):
    project.export.main([*project.args, "--list"])
    log = capsys.readouterr().out
    assert not project.output.exists()
    assert "  README.md" in log and "+ src/jwu/__init__.py" in log
    return log.split("SHA-256: ")[1].strip()


def save(project, digest):
    project.export.main([*project.args, "--output", str(project.output), "--sha256", digest])


def test_exact_sources_and_reproducible_archive(project, capsys):
    p = project
    (p.root / "src/jwu/skill_bundles/public.json").write_text(json.dumps(
        dict(skills=[], agents=[], opencode_agents=[], opencode_skills=["feature"])))
    additions = ["dashboard/src/live/new.js", "scripts/new.py", "tests/conftest.py",
                 "addons/graphify/jwu_graphify/index.py", "docs/publication.md",
                 "src/jwu/skill_bundles/opencode/feature/SKILL.md",
                 "src/jwu/skill_bundles/opencode_profile/session-goal.ts",
                 "src/jwu/skill_bundles/opencode_profile/jwu-rules.md"]
    for name in additions:
        (p.root / name).parent.mkdir(parents=True, exist_ok=True)
        (p.root / name).write_text("new")
    (p.root / "scripts/new.py").chmod(0o700)
    p.names.extend(additions)
    for name in [".git/HEAD", ".env", "addons/other/private.py", "docs/tmp/scratch.md",
                 "dashboard/node_modules/dependency.js", "dashboard/dist/app.js", "config.toml",
                 "src/jwu/agents/local-agent.md", "src/jwu/skill_bundles/opencode/extra/SKILL.md",
                 "src/jwu/skill_bundles/opencode_agents/custom.md",
                 "src/jwu/skill_bundles/opencode/feature/references/personal.md",
                 "src/jwu/skill_bundles/opencode_profile/local.md",
                 "docs/report.md.bak", "tests/test_dump.pyc", "docs/../README.md", "out.tar.gz"]:
        if ".." not in name:
            (p.root / name).parent.mkdir(parents=True, exist_ok=True)
            (p.root / name).write_text("Example-Internal")
        p.names.append(name)
    digest = preview(p, capsys)
    p.names.reverse()
    os.utime(p.root / "README.md", (123, 123))
    save(p, digest)
    assert hashlib.sha256(p.output.read_bytes()).hexdigest() == digest
    with tarfile.open(p.output) as tar:
        expected = ["README.md", "pyproject.toml", "src/jwu/__init__.py", "src/jwu/skill_bundles/public.json", *additions]
        assert tar.getnames() == sorted("jwu/" + name for name in expected)
        for entry in tar:
            assert entry.isfile() and not entry.uid and not entry.gid and not entry.mtime
            assert not entry.uname and not entry.gname and not entry.pax_headers
            assert entry.mode == (0o755 if entry.name.endswith("new.py") else 0o644)
            assert tar.extractfile(entry).read() == (p.root / entry.name[4:]).read_bytes()
    assert len(list(p.export.check.archive(p.output))) == len(expected)


def test_refuse_stale_preview_and_existing_file(project, capsys):
    p = project
    digest = preview(p, capsys)
    (p.root / "README.md").write_text("changed")
    with pytest.raises(p.export.Refused, match="changed"):
        save(p, digest)
    assert not p.output.exists()
    digest = preview(p, capsys)
    p.output.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        save(p, digest)
    assert p.output.read_bytes() == b"keep"


@pytest.mark.parametrize("content", [b"EXAMPLE-INTERNAL", b"\x00", b"ghp_" + b"x" * 36])
def test_fail_closed_without_leaking(project, capsys, content):
    p = project
    (p.root / "README.md").write_bytes(content)
    with pytest.raises(p.export.Refused, match="Source check failed") as error:
        save(p, "0" * 64)
    assert not p.output.exists() and not capsys.readouterr().out
    assert content not in str(error.value).encode()


@pytest.mark.parametrize("case", ["base", "history", "conflict", "empty", "terms", "output", "main"])
def test_boundaries(project, capsys, case):
    p = project
    digest = preview(p, capsys)
    if case == "base":
        p.args[-1] = "b" * 40
    elif case == "history":
        p.ancestor = "b" * 40
    elif case == "conflict":
        p.unmerged = b"conflict\0"
    elif case == "empty":
        p.terms.write_text("  \n")
    elif case == "terms":
        p.args[1] = str(p.root / "README.md")
    else:
        p.output = (p.main if case == "main" else p.root) / p.output.name
    with pytest.raises((p.export.Refused, ValueError)):
        save(p, digest)
    assert not p.output.exists()


@pytest.mark.parametrize("kind", ["parent", "file", "hardlink"])
def test_links_not_followed(project, kind):
    p = project
    if kind == "parent":
        (p.root / "src").rename(p.root / "elsewhere")
        (p.root / "src").symlink_to(p.root / "elsewhere")
    else:
        path = p.root / "README.md"
        path.unlink()
        if kind == "file":
            path.symlink_to(p.terms)
        else:
            os.link(p.terms, path)
    with pytest.raises((OSError, p.export.Refused)):
        save(p, "0" * 64)
    assert not p.output.exists()
