"""Preview a checked source snapshot, or save the exact preview outside the repository."""
import argparse
import gzip
import json
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import tempfile

import check_public as check


BASE = "refs/remotes/origin/main"
PREFIX = "jwu/"
# Only source locations and file types used by the public project. Keep optional
# add-ons out, even if someone has staged or committed them locally.
SOURCE = re.compile("|".join((
    r"\.gitignore|CHANGELOG\.md|README\.md|config\.example\.toml|poetry\.lock|pyproject\.toml",
    r"addons/graphify/(?:\.gitignore|pyproject\.toml|[\w-]+\.(?:md|py)|jwu_graphify/\w+\.py)",
    r"addons/graphify/opencode/(?:package(?:-lock)?\.json|[\w-]+\.m?js)",
    r"dashboard/(?:\.gitignore|README\.md|package\.json|opencode/(?:package\.json|plugin\.toml))",
    r"dashboard/(?:opencode|src(?:/live)?|tests|scripts)/[\w-]+(?:\.test)?\.(?:[cm]?js|css|html|py|md)",
    r"docs/(?:(?:proposals/)?[\w-]+\.md|img/[\w-]+\.svg)",
    r"scripts/[\w-]+\.py|tests/(?:test_\w+|__init__|conftest|fixtures)\.py",
    r"src/jwu/(?:(?:cli|core|web|builtin(?:/telegram|/claude_workers)?)/)?\w+\.py",
    r"src/jwu/skill_bundles/(?:public\.json|jwu-workflow\.md)",
    r"src/jwu/skill_bundles/opencode_profile/(?:jwu-rules\.md|cleanup\.md|session-goal\.ts)",
    r"src/jwu/skill_bundles/(?:claude|codex|cursor|opencode)/jwu-session-init/references/clarify-menu-russian\.md",
    r"src/jwu/skill_bundles/opencode/jwu-prompt-refine/references/prompt-template\.md",
    r"src/jwu/skill_bundles/opencode/jwu-orchestrator/sessions\.py",
)), re.ASCII)


class Refused(Exception):
    """A safe diagnostic without paths or file contents."""


def verify_checkout(expected):
    top, common = check.git("rev-parse", "--show-toplevel", "--path-format=absolute",
                            "--git-common-dir").decode().splitlines()
    if Path(top).resolve() != check.ROOT or Path(common).name != ".git":
        raise Refused("Expected a standard checkout of the project.")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", expected) or (
        check.git("rev-parse", "--verify", BASE + "^{commit}").decode().strip() != expected
        or check.git("merge-base", "HEAD", BASE).decode().strip() != expected
    ):
        raise Refused("Check the pinned origin/main and its ancestry.")
    if check.git("ls-files", "--unmerged", "-z"):
        raise Refused("Resolve conflicts before exporting.")
    return check.ROOT, Path(common).resolve().parent


def outside(path, roots):
    resolved = path.resolve(strict=True)
    # samefile also covers different case spellings on macOS.
    if any(path.absolute().is_relative_to(root) or any(
        ancestor.samefile(root) for ancestor in (resolved, *resolved.parents)
    ) for root in roots):
        raise Refused("Keep terms and output outside both checkouts.")


def read_source(name):
    # Follow neither symlinked directories nor links to files outside the tree.
    parts = name.split("/")
    directory = os.open(check.ROOT, os.O_DIRECTORY | os.O_RDONLY)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Refused("Review non-regular or linked sources.")
        return source.read(), 0o755 if info.st_mode & stat.S_IXUSR else 0o644


def public_profiles():
    doc = json.loads(read_source("src/jwu/skill_bundles/public.json")[0])
    if not isinstance(doc, dict) or set(doc) != {"skills", "agents", "opencode_skills", "opencode_agents"} or any(
            not isinstance(group, list) or not all(isinstance(n, str) and re.fullmatch("[a-z][a-z0-9-]*", n)
                                                   for n in group) for group in doc.values()):
        raise Refused("Invalid public profile inventory.")
    names = {f"src/jwu/agents/{name}.md" for name in doc["agents"]}
    names.update(f"src/jwu/skill_bundles/opencode_agents/{name}.md" for name in doc["opencode_agents"])
    for client in ("claude", "cursor", "codex", "opencode"):
        skills = doc["skills"] + (doc["opencode_skills"] if client == "opencode" else [])
        names.update(f"src/jwu/skill_bundles/{client}/{name}/SKILL.md" for name in skills)
    return names


def snapshot():
    raw = check.git("ls-files", "-c", "-o", "--exclude-standard", "-z")
    profiles = public_profiles()
    files = {}
    skipped = 0
    for name in sorted(os.fsdecode(item) for item in raw.split(b"\0") if item):
        if name not in profiles and not SOURCE.fullmatch(name):
            skipped += 1
            continue
        try:
            files[name] = read_source(name)
        except FileNotFoundError:
            # ls-files still reports unstaged deletions.
            continue
    if not (profiles | {"README.md", "pyproject.toml", "src/jwu/__init__.py",
                        "src/jwu/skill_bundles/public.json"}) <= files.keys():
        raise Refused("Incomplete source tree.")
    return files, skipped


def checked_archive(files, terms):
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=buf, mode="wb", mtime=0, compresslevel=9) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for name, (data, mode) in files.items():
                entry = tarfile.TarInfo(PREFIX + name)
                entry.mode, entry.size = mode, len(data)
                tar.addfile(entry, io.BytesIO(data))

    # Read the actual members back, including their final names, before any disk write.
    archive = buf.getvalue()
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(archive)), mode="r:") as tar:
        for entry, (name, (data, mode)) in zip(tar, files.items(), strict=True):
            if (not entry.isfile() or entry.name != PREFIX + name or entry.mode != mode
                    or tar.extractfile(entry).read() != data):
                raise Refused("Archive verification failed.")
            finding = next(check.findings(entry.name, data, terms), None)
            if finding:
                raise Refused("Source check failed: " + finding)
    return archive


def save(archive, output):
    # Atomic local save without replacing an existing file or dangling symlink.
    with tempfile.NamedTemporaryFile(dir=output.parent) as tmp:
        tmp.write(archive)
        tmp.flush()
        tmp.seek(0)
        if tmp.read() != archive:
            raise Refused("Output verification failed.")
        os.link(tmp.name, output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-sha", required=True, help="Reviewed full local origin/main SHA")
    parser.add_argument("--terms", type=Path, default=Path.home() / ".config/jwu/private-terms.txt")
    parser.add_argument("--list", action="store_true", help="List checked paths (+ = new since base)")
    parser.add_argument("--output", type=Path, help="New .tar.gz file, requires --sha256")
    parser.add_argument("--sha256", help="Expected archive SHA-256 from preview")
    args = parser.parse_args(argv)
    if (args.output is None) != (args.sha256 is None):
        parser.error("Supply --output and --sha256 together")
    roots = verify_checkout(args.base_sha)
    outside(args.terms, roots)
    terms = check.load_terms(args.terms)
    files, skipped = snapshot()
    archive = checked_archive(files, terms)
    digest = hashlib.sha256(archive).hexdigest()
    if args.list:
        base = set(check.git("ls-tree", "-r", "--name-only", "-z", args.base_sha).split(b"\0"))
        for name in files:
            print(" " if os.fsencode(name) in base else "+", name)
    if args.output:
        outside(args.output.parent, roots)
        if not args.output.name.endswith(".tar.gz") or check.private_name(args.output.name, terms):
            raise Refused("Choose a public .tar.gz filename.")
        if args.sha256 != digest:
            raise Refused("Snapshot changed. Review a fresh preview.")
        save(archive, args.output)
    print(f"{'Saved' if args.output else 'Preview'}: {len(files)} checked, {skipped} excluded")
    print(f"SHA-256: {digest}")


if __name__ == "__main__":
    try:
        main()
    except Refused as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError):
        sys.exit("Export incomplete. Check terms, Git access, source links and destination.")
