"""Local code-only Graphify adapter. Never invoke Git outside Jwu."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

VERSION = "0.9.131"
FORMAT = 3
TEST_FILE = re.compile(r"(?i)(^|[/_.-])(tests?|spec)([/_.-]|$)")
EXTENSIONS = {
    ".py",
    ".pyi",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".swift",
    ".rb",
    ".php",
    ".cs",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".sh",
    ".vue",
    ".svelte",
    ".scala",
    ".lua",
}
SKIP = re.compile(
    r"(?i)(^\.|node_modules$|vendor$|build$|dist$|venv$|__pycache__$|coverage$|target$|.*(?:secret|credential|password|private.key|settings.local|\.min\.))"
)
SENSITIVE = re.compile(
    rb"(?i)(?:-----BEGIN .{0,40}PRIVATE KEY"
    rb"|(?:api[_-]?key|password|passwd|passphrase|secret|authorization|token|session[_-]?id|cookie)"
    rb"['\"]?[ \t]*(?::[ \t]*[\w.]{1,48}[ \t]*)?[:=][ \t]*[rubf]{0,2}['\"`][^'\"`\r\n]+"
    rb"|[?&](?:access_token|token|api[_-]?key|signature|password)=[^&\s]+"
    rb"|\b(?:bearer|basic)[ \t]+[a-z0-9._~+/=-]{8,}"
    rb"|(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|AKIA)[\w-]{12}"
    rb"|://[^\s/:]+:[^\s/]+@"
    rb"|[\w.+%-]{1,64}@[\w.-]{1,190}\.[a-z]{2,24}\b"
    rb"|(?<![0-9])\d{12,19}(?![0-9]))"
)
NAME = re.compile(r"^[\w.$:/@+-]+(?:\(\))?$")
EMAIL_LITERAL = re.compile(rb"""(['"])[\w.+%-]{1,64}@[\w.-]{1,190}\.[a-zA-Z]{2,24}\1""")
OPAQUE = re.compile(
    r"(?:[A-Fa-f0-9]{32,}|[A-Za-z0-9_-]{45,}\d[A-Za-z0-9_-]{8,}|\d{12,})"
)


def home():
    return (
        Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        / "jwu"
        / "graphify"
    )


def python():
    return home() / VERSION / "bin/python"


def digest(value):
    return hashlib.sha256(value).hexdigest()


def snapshot(ctx, dest=None):
    """Use the Jwu Git context and the actual working files, including untracked changes."""
    root = Path(ctx.root).resolve()
    names = ctx.files()
    manifest = {}
    skipped = size = 0
    for rel in sorted(set(names.split("\0")) - {""}):
        path = root / rel
        if path.suffix.lower() not in EXTENSIONS:
            continue
        if (
            not NAME.fullmatch(rel)
            or OPAQUE.search(rel)
            or SENSITIVE.search(rel.encode())
            or len(rel) > 320
            or any(SKIP.match(p) for p in Path(rel).parts)
            or not path.is_file()
            or path.resolve() != path
            or not path.is_relative_to(root)
            or path.stat().st_nlink != 1
            or path.stat().st_size > 1_000_000
        ):
            skipped += 1
            continue
        with open(
            path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)
        ) as stream:
            if path.resolve() != path:
                raise ValueError("path changed")
            data = stream.read(1_000_001)
            if len(data) > 1_000_000:
                raise ValueError("file changed")
        # Redact isolated email literals without losing the entire module's call graph.
        data = EMAIL_LITERAL.sub(rb"\1REDACTED\1", data)
        if b"\x00" in data or SENSITIVE.search(data) or b"jwu:no-index" in data:
            skipped += 1
            continue
        size += len(data)
        if size > 150_000_000 or len(manifest) >= 20000:
            raise ValueError("snapshot limit")
        manifest[rel] = digest(data)
        if dest:
            target = dest / rel
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(data)
    state = [FORMAT, VERSION, str(root), ctx.branch, ctx.head, manifest, skipped]
    return digest(json.dumps(state).encode()), manifest, skipped


# Keep the CLI in its own interpreter. Reject network, hooks and direct Git even
# on systems without sandbox-exec. This is defense in depth for trusted wheels.
RUN = """
import sys, runpy, importlib.metadata as meta
def offline(event, args):
    if event.startswith(('socket.connect', 'socket.getaddrinfo', 'socket.sendto')) or event in (
        'subprocess.Popen','os.system','os.exec','os.posix_spawn'):
        raise PermissionError('offline')
sys.addaudithook(offline)
if meta.version('graphifyy') != sys.argv.pop(1): sys.exit(42)
runpy.run_module('graphify',run_name='__main__')
"""


def extract(tmp, manifest):
    cmd = [
        str(python()),
        "-IB",
        "-c",
        RUN,
        VERSION,
        "extract",
        "src",
        "--out",
        str(tmp / "out"),
        "--code-only",
        "--no-cluster",
    ]
    if sys.platform == "darwin":
        profile = f"(version 1)(allow default)(deny network*)(deny file-write* (require-not (subpath {json.dumps(str(tmp))})))"
        cmd = ["/usr/bin/sandbox-exec", "-p", profile, *cmd]
    env = {
        "HOME": str(tmp),
        "TMPDIR": str(tmp),
        "PATH": str(python().parent),
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "LANG": "en_US.UTF-8",
    }
    subprocess.run(
        cmd,
        env=env,
        cwd=tmp,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=120,
        check=True,
    )
    output = tmp / "out/graphify-out/graph.json"
    if output.stat().st_size > 100_000_000:
        raise ValueError("oversized graph")
    raw = json.loads(output.read_bytes())
    nodes, ids = [], {}
    for n in raw["nodes"]:
        file, label = n.get("source_file"), n.get("label", "")
        if (
            file not in manifest
            or n.get("file_type") != "code"
            or not NAME.fullmatch(label)
            or len(label) > 160
            or OPAQUE.search(label)
            or SENSITIVE.search(label.encode())
        ):
            continue
        line = re.match(r"L?(\d+)", str(n.get("source_location", "")))
        ids[n["id"]] = len(nodes)
        nodes.append([label, file, int(line[1]) if line else 1])
    edges = []
    for e in raw["edges"]:
        a, b, kind = ids.get(e["source"]), ids.get(e["target"]), e.get("relation", "")
        if a is not None and b is not None and re.fullmatch("[a-z_]{1,48}", kind):
            edges.append(
                [
                    a,
                    b,
                    kind,
                    "EXTRACTED" if e.get("confidence") == "EXTRACTED" else "INFERRED",
                ]
            )
    if not nodes:
        raise ValueError("no structural nodes")
    # Qualified calls in tests can be absent from the upstream cross-file graph.
    # Keep only line references to unique known symbols, never source snippets.
    symbols = {}
    for i, (label, _, _) in enumerate(nodes):
        if label.endswith("()"):
            symbols[label[:-2]] = i if label[:-2] not in symbols else None
    references = {}
    for file in manifest:
        if not TEST_FILE.search(file):
            continue
        seen = set()
        for line, text in enumerate(
            (tmp / "src" / file).read_text(errors="replace").splitlines(), 1
        ):
            for name in re.findall(r"\b(\w+)\s*\(", text):
                i = symbols.get(name)
                if i is not None and i not in seen and nodes[i][1] != file:
                    references.setdefault(str(i), []).append([file, line])
                    seen.add(i)
    return {"nodes": nodes, "edges": edges, "test_refs": references}


def get_graph(context, status=False, expected_head=""):
    t = time.monotonic()
    ctx = context()
    root = Path(ctx.root).resolve()
    head, branch = ctx.head, ctx.branch
    cache = home() / "indexes"
    if (
        cache.resolve().is_relative_to(root)
        or cache.is_symlink()
        or home().is_symlink()
        or not cache.is_absolute()
    ):
        raise ValueError("unsafe cache")
    if not status:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    if cache.exists():
        info = cache.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("private cache required")
    key = digest(os.fsencode(root))
    index = cache / (key + ".json")
    if expected_head and expected_head != head:
        raise ValueError("different checkout")
    if status and (index.is_symlink() or not index.is_file()):
        latest = context()
        if (Path(latest.root).resolve(), latest.head, latest.branch) != (
            root, head, branch
        ):
            raise ValueError("checkout changed")
        return {
            "head": head,
            "branch": branch,
            "files": None,
            "excluded": None,
            "fingerprint": None,
            "current": False,
            "built": False,
            "bytes": 0,
            "seconds": round(time.monotonic() - t, 3),
        }, None
    guard = cache / (key + ".lock")
    # A copied index may lack its lock. Pin that inode and detect replacement.
    if status and not guard.exists():
        guard = index
    with open(
        guard, "rb" if status else "ab",
        opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
    ) as lock:
        operation = fcntl.LOCK_SH if status else fcntl.LOCK_EX
        fcntl.flock(lock, operation | fcntl.LOCK_NB)
        ctx = context()
        if (Path(ctx.root).resolve(), ctx.head, ctx.branch) != (root, head, branch):
            raise ValueError("different checkout")
        signature, files, skipped = snapshot(ctx)
        meta = {
            "head": ctx.head,
            "branch": ctx.branch,
            "files": len(files),
            "excluded": skipped,
            "fingerprint": signature,
            "current": False,
            "built": False,
        }
        graph = None
        if (
            index.is_file()
            and not index.is_symlink()
            and index.stat().st_size < 64_000_000
        ):
            try:
                saved = json.loads(index.read_bytes())
                if (
                    saved["signature"] == signature
                    and saved["graph"]["nodes"]
                    and isinstance(saved["graph"]["edges"], list)
                ):
                    graph = saved["graph"]
                    meta["current"] = True
            except (ValueError, KeyError, TypeError):
                pass
        if graph is None and not status:
            if not files or not python().is_file():
                raise ValueError("no sources or missing Graphify")
            if shutil.disk_usage(cache).free < 2_000_000_000:
                raise ValueError("low disk")
            with tempfile.TemporaryDirectory(dir=cache, prefix=key + ".") as folder:
                tmp = Path(folder).resolve()
                if snapshot(ctx, tmp / "src")[0] != signature:
                    raise ValueError("files changed")
                graph = extract(tmp, files)
                new = tmp / "index"
                new.write_text(
                    json.dumps(
                        {"signature": signature, "graph": graph}, separators=(",", ":")
                    )
                )
                if (
                    new.stat().st_size >= 64_000_000
                    or sum(p.stat().st_size for p in cache.glob("*.json") if p != index)
                    + new.stat().st_size
                    > 512_000_000
                ):
                    raise ValueError("index quota")
                if snapshot(context())[0] != signature:
                    raise ValueError("checkout changed")
                new.replace(index)
                meta.update(current=True, built=True)
        if snapshot(context())[0] != signature:
            raise ValueError("checkout changed")
        if guard == index and not os.path.samestat(os.fstat(lock.fileno()), index.stat()):
            raise ValueError("index changed")
        meta.update(
            seconds=round(time.monotonic() - t, 3),
            bytes=index.stat().st_size if graph else 0,
        )
        return meta, graph
