"""Local pre-publication check. Never print matched values or send files anywhere."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import zipfile


ROOT = Path(__file__).resolve().parents[1]
PRIVATE_PATH = re.compile(
    r"(^|/)(?:\.openclaw|\.hermes|\.claude|\.opencode|\.playwright-mcp|media/inbound|memory|test-results)/"
    r"|(^|/)(?:\.env(?!\.example$)(?:\..*)?|\.mcp\.json|opencode\.jsonc?|config\.toml|"
    r"jwu-local-headers\.json|jwu-installed\.json|jwu-question-format\.md|private-terms\.txt|"
    r".*\.(?:sqlite3?|db|jsonl|pem|key|har|log|heic)(?:[.-].*)?)$", re.I)
MARKERS = {
    "session": re.compile(r"\b(?:ses_|msg_)[A-Za-z0-9_-]{18,}|\boc-[a-f0-9]{24}\b"),
    "chat": re.compile(r"(?i)\b(?:chat_id|telegram_id|chatId)\b[\s\"':=]{1,10}-?\d{7,}\b"),
    "token": re.compile(r"\b(?:gh[pousr]_[\w-]{30,}|github_pat_[\w-]{30,}|glpat-[\w-]{20,}|"
                        r"AKIA[A-Z0-9]{16}|sk-[\w-]{24,}|\d{6,13}:[\w-]{32,})"),
    "private key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----\s+[A-Za-z0-9+/]{32,}"),
}


def load_terms(path):
    if path.resolve().is_relative_to(ROOT):
        raise ValueError("Keep private terms outside the repository")
    values = [v.strip() for v in path.read_text(encoding="utf-8").splitlines() if v.strip()]
    if not values:
        raise ValueError("Private term list is empty")
    return re.compile("|".join(map(re.escape, values)), re.I)


def private_name(name, terms):
    return terms.search(name) or any(pattern.search(name) for pattern in MARKERS.values())


def findings(name, data, terms):
    name = name.replace("\\", "/")
    if PRIVATE_PATH.search(name):
        yield "private path"
    if private_name(name, terms):
        yield "private name"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        yield "binary: inspect separately"
        return
    if "\0" in text or re.search(r"^Binary files .* differ$", text, re.M):
        yield "binary: inspect separately"
        return
    if re.search(r"(?:^|/)jwu/(?:agents/|skill_bundles/opencode(?:_agents|_profile)?/)", name):
        if re.search(r"(?im)^\s*(?:model|opencode/autoinvoke)\s*:|/(?:Users|home)/[^/\s]+/|~/work/", text):
            yield "local profile override"
    for label, pattern in [("private term", terms), *MARKERS.items()]:
        hit = pattern.search(text)
        if hit:
            yield f"{label}, line {text.count(chr(10), 0, hit.start()) + 1}"


def git(*args):
    return subprocess.check_output(["jwu_git", *args], cwd=ROOT, stderr=subprocess.PIPE)


def worktree():
    for raw in git("ls-files", "-c", "-o", "--exclude-standard", "-z").split(b"\0"):
        if not raw:
            continue
        name = os.fsdecode(raw)
        path = ROOT / name
        if path.is_symlink() or not path.resolve().is_relative_to(ROOT):
            raise ValueError("Review links before publishing")
        if path.exists():
            yield name, path.read_bytes()
    yield "current branch", git("rev-parse", "--abbrev-ref", "HEAD")
    staged = git("diff", "--cached", "--no-renames", "-U0")
    yield "staged additions", b"\n".join(line for line in staged.splitlines() if line.startswith((b"+", b"Binary files ")))


def outgoing(base):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", base):
        raise ValueError("Invalid base ref")
    data = git("log", "--format=commit:%H%n%an <%ae>%n%cn <%ce>%n%B", "-p", "--root",
               "--diff-merges=first-parent", "--no-renames", "-U0", f"{base}..HEAD", "--")
    for block in re.split(rb"(?m)^commit:(?=[0-9a-f]{40,64}\n)", data)[1:]:
        sha, _, commit = block.partition(b"\n")
        header, _, diff = commit.partition(b"\ndiff --git ")
        yield "commit " + sha[:10].decode(), header + b"\n" + b"\n".join(
            line for line in diff.splitlines() if line.startswith((b"+", b"Binary files ")))


def archive(path):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            for item in z.infolist():
                if not item.is_dir():
                    yield item.filename, z.read(item)
    else:
        with tarfile.open(path) as tar:
            for item in tar:
                if item.isfile():
                    yield item.name, tar.extractfile(item).read()
                elif not item.isdir():
                    raise ValueError("Unexpected archive entry")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terms", type=Path, default=Path.home() / ".config/jwu/private-terms.txt")
    parser.add_argument("--base", help="Also check identities, messages and additions of outgoing commits")
    parser.add_argument("artifacts", nargs="*", type=Path)
    args = parser.parse_args()
    terms = load_terms(args.terms)
    groups = [("working copy", worktree())]
    if args.base:
        groups.append(("history", outgoing(args.base)))
    groups.extend((f"archive {i}", archive(path)) for i, path in enumerate(args.artifacts, 1))
    failed = False
    for label, items in groups:
        count = 0
        for name, data in items:
            count += 1
            for finding in findings(name, data, terms):
                failed = True
                location = "<hidden>" if private_name(name, terms) or PRIVATE_PATH.search(name) else ascii(name)
                print(f"{label}: {location}: {finding}")
        print(f"{label}: checked {count}")
    return int(failed)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError, zipfile.BadZipFile):
        sys.exit("Public check incomplete. Check local terms, Git access and archive format.")
