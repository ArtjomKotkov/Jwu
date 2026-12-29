"""Verify one redirected log using the closing chat's original OpenCode execution records."""
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from .core import bounded_process, job_access


def _message(cli, session, mid):
    if not re.fullmatch(r"msg_[A-Za-z0-9_-]+", mid):
        raise ValueError("Нужен точный ID сообщения OpenCode.")
    code, out, err = bounded_process.run(
        [cli, "api", "get", f"/api/session/{session}/message/{mid}"], cwd="/", timeout=10)
    if not code and not err:
        data = json.loads(out)["data"]
        if data["id"] == mid:
            return data
    raise ValueError("Не удалось проверить исходное сообщение OpenCode.")


def _client(session, caller):
    cli = os.environ.get("JWU_OPENCODE_CLI", "")
    if (not os.path.isabs(cli) or not re.fullmatch(r"ses_[A-Za-z0-9_-]+", session or "")
            or job_access.session_key("opencode", session) != caller):
        raise ValueError("Не подтверждён закрывший чат OpenCode.")
    return cli


def execution(session, caller, ref, source_id, result_id, witness=""):
    cli = _client(session, caller)
    source = _message(cli, session, source_id)
    if not result_id:
        if witness:
            return _corroborated(source, ref, _message(cli, session, witness))
        return _review(source, ref)
    result = _message(cli, session, result_id)
    meta = result["metadata"]
    if (source["type"] != "assistant" or source["agent"] != "build" or result["type"] != "synthetic"
            or meta["source"] != "shell" or meta["state"] != "completed" or meta["exit"] != 0
            or not re.fullmatch(r"sh_[A-Za-z0-9_-]+", meta["shellID"]) or meta["shellID"] != meta["jobID"]):
        raise ValueError("Не подтверждён завершённый запуск Build.")
    call, = [x for x in source["content"] if x["type"] == "tool" and x["name"] == "shell"
             and x["state"]["status"] == "completed"
             and x["state"]["metadata"].get("shellID") == meta["shellID"]]
    args = call["state"]["input"]
    # Accept a literal, single command, never interpret shell syntax or message text.
    if not re.fullmatch(r"[A-Za-z0-9_./-]+(?: +[A-Za-z0-9_./:=+-]+)* +> *" + re.escape(ref) +
                        r"(?: +2>&1)?", args["command"]) or args.get("background") is not True:
        raise ValueError("Нет прямой записи вывода в этот лог.")
    return args["workdir"], call["time"]["ran"], result["time"]["created"], meta["shellID"]


def _template(path):
    match = re.fullmatch(r"(.+[.-])([a-zA-Z0-9]{6,32})", path.parent.name)
    if not match:
        raise ValueError("Не подтверждён случайный каталог запуска.")
    return str(path.parent.with_name(match[1] + "X" * len(match[2])))


def _export_command(cmd, path, *, count_only=False):
    """Recognize a straight-line export with an optional list of new files."""
    template = _template(path)
    if Path(template).is_relative_to(Path.home()):
        cmd = cmd.replace('"$HOME/' + str(Path(template).relative_to(Path.home())) + '"', template)
    cmd = re.sub(r" \|\| exit 1(?=; done|$)", "", cmd, flags=re.M)
    cmd = cmd.replace(" && jwu_git diff ", "\njwu_git diff ").replace(" && for ", "\nfor ")
    cmd = cmd.replace("; do printf ", "; do\n  printf ").replace("; done && wc ", "\ndone\nwc ")
    if count_only:
        cmd = cmd.replace(" && wc -lc ", "\nwc -lc ")
    lines = cmd.split("\n")
    creation = r"([A-Za-z_]\w*)=\$\(mktemp -d " + re.escape(template) + r"\)"
    word = r"[a-zA-Z0-9_./-]+"
    # Reject control flow, here-docs, shell substitutions and extra writers.
    for index, line in enumerate(lines):
        match = re.fullmatch(creation, line)
        if match:
            break
        if not re.fullmatch(r'set -e|umask 077|\w+=\([\w./ -]+\)|[\w./-]+ (?:check|format --check) "\$\{\w+\[@\]\}"'
                            r'|jwu_git diff --check [\w./-]+', line):
            return False
    else:
        return False
    dest = re.escape('"$' + match[1] + "/" + path.name + '"')
    write = r"jwu_git diff [\w./ -]+ > " + dest
    append = r"jwu_git diff --no-index -- /dev/null {} >> " + dest + r" \|\| \[\[ \$\? == 1 \]\]"
    var = r'"\$(?P=file)"'
    add = r"printf '[^'\n]+%s[^'\n]*' " + var + " >> " + dest + " && cat " + var + " >> " + dest
    loop = (r"for (?P<file>[a-zA-Z_]\w*) in [\w./ -]+; do\n +(?:"
            + append.format(var) + "|" + add + r")\ndone")
    show = r"jwu_git diff --stat [\w./-]+|(?:wc -l|grep '\^diff --git ') " + dest
    count = "wc -lc " + dest
    checksum = ("(?:" + count + " && )?shasum -a 256 " + dest
                + r"""(?: && stat -f '[% \w]+' "\$""" + match[1] + '" ' + dest + ")?")
    pattern = (write + r"\n(?:(?:" + append.format(word) + "|" + loop + r")\n)?"
               + (count if count_only else checksum) + r"(?:\n(?:" + show + r"))*\n?")
    return bool(re.fullmatch(pattern, "\n".join(lines[index + 1:])))


def _review(source, ref):
    """Accept only an original successful shell result, never user-supplied text or a later checksum."""
    path = Path(ref)
    if source["type"] != "assistant" or source["agent"] != "build":
        raise ValueError("Нет исходного запуска Build.")
    matches = []
    for call in source["content"]:
        if call["type"] != "tool" or call["name"] != "shell":
            continue
        state = call["state"]
        metadata = state["metadata"]
        if (state["status"] != "completed" or metadata["status"] != "completed"
                or metadata["exit"] != 0 or metadata["truncated"] is not False):
            continue
        if not _export_command(state["input"]["command"], path):
            continue
        for item in state["content"]:
            if item["type"] != "text":
                continue
            for sha in re.findall(r"^([0-9a-f]{64})  " + re.escape(ref) + r"$", item["text"], re.M):
                matches.append((state["input"].get("workdir"), call["time"]["ran"], call["time"]["completed"], sha))
    if len(matches) != 1:
        raise ValueError("Не подтверждено создание диффа с исходной контрольной суммой.")
    return matches[0]


def _corroborated(source, ref, witness):
    """A separate, immutable export can confirm a successful run without its own digest."""
    if any(m["agent"] != "build" or m["type"] != "assistant" for m in (source, witness)):
        raise ValueError("Нужны исходные запуски Build.")
    path = Path(ref)
    call, = [c for c in source["content"] if c.get("name") == "shell" and c["type"] == "tool"
             and _template(path) in c["state"]["input"]["command"]]
    state = call["state"]
    meta = state["metadata"]
    if (state["status"] != "completed" or meta["status"] != "completed" or meta["exit"] != 0
            or meta["truncated"] is not False):
        raise ValueError("Нет успешного исходного запуска.")
    cmd = state["input"]["command"]
    output = "\n".join(i["text"] for i in state["content"] if i["type"] == "text")
    start, end = call["time"]["ran"], call["time"]["completed"]
    cwd = state["input"].get("workdir")
    if _export_command(cmd, path, count_only=True):
        count = re.fullmatch(r"\s*\d+\s+(\d+)\s+" + re.escape(ref) + r"\s*", output)
        if not count:
            raise ValueError("Нет точного пути и размера исходного диффа.")
        paths = [p for c in witness["content"] if c.get("name") == "shell" and c["type"] == "tool"
                 for part in c["state"]["content"] if part["type"] == "text"
                 for p in re.findall(r"^[a-f0-9]{64}  (/.+)$", part["text"], re.M)]
        other, = [p for p in paths if Path(p).parent.parent == path.parent.parent and Path(p).name == path.name]
        other_cwd, a, b, digest = _review(witness, other)
        if other == ref or other_cwd != cwd:
            raise ValueError("Не совпадает источник второго экспорта.")
        return cwd, start, end, dict(sha=digest, size=int(count[1]), start=a, end=b)

    tool, = [c for c in witness["content"] if c.get("name") == "execute" and c["type"] == "tool"
             and c["state"]["metadata"].get("outputPath")]
    data = tool["state"]["metadata"]
    calls = data["toolCalls"]
    if (tool["state"]["status"] != "completed" or not data["truncated"] or not calls
            or not all(c["tool"] == "jwu.jwu_git_diff" and c["status"] == "completed" for c in calls)):
        raise ValueError("Нет исходного результата Git.")
    original = Path(data["outputPath"])
    if (original.parent != Path.home() / ".local/share/opencode/tool-output"
            or not re.fullmatch(r"tool_[\w-]+", original.name) or original.resolve(strict=True) != original):
        raise ValueError("Не подтверждён исходный файл клиента.")
    pattern = (r"(?P<d>[a-zA-Z_]\w*)=\$\(mktemp -d " + re.escape(_template(path)) +
               r"""\) && awk '[^'\n]+' """ + re.escape(str(original)) + r' > "\$(?P=d)/' + re.escape(path.name)
               + r'''" && grep -c '\^diff --git ' "\$(?P=d)/''' + re.escape(path.name)
               + r'" && print -r -- "\$(?P=d)/' + re.escape(path.name) + '"')
    if not re.fullmatch(pattern, cmd) or not re.fullmatch(r"\d+\n" + re.escape(ref) + r"\n?", output):
        raise ValueError("Не подтверждён экспорт из результата Git.")
    a, b = tool["time"]["ran"], tool["time"]["completed"]
    with original.open("rb") as f:
        node = os.fstat(f.fileno())
        if (node.st_uid != os.geteuid() or not stat.S_ISREG(node.st_mode) or node.st_nlink != 1
                or stat.S_IMODE(node.st_mode) != 0o600 or node.st_size > 8 * 1024 * 1024
                or not a <= getattr(node, "st_birthtime", 0) * 1000 <= node.st_ctime * 1000 < b + 1
                or b > start):
            raise ValueError("Исходный вывод Git изменился.")
        raw = f.read(8 * 1024 * 1024 + 1)
        if os.fstat(f.fileno()).st_ctime_ns != node.st_ctime_ns:
            raise ValueError("Исходный вывод Git изменился во время чтения.")
    payload = raw.rstrip(b" \t\r\n") + b"\n"
    if (not payload.startswith(b"diff --git ") and b"\ndiff --git " not in payload) or (
            int(output.splitlines()[0]) != sum(line.startswith(b"diff --git ") for line in payload.splitlines())):
        raise ValueError("Состав исходного вывода Git не совпал.")
    repo, = {c["input"]["path"] for c in calls}
    if cwd and cwd != repo:
        raise ValueError("Другая рабочая копия.")
    return repo, start, end, dict(sha=hashlib.sha256(payload).hexdigest(), size=len(payload), start=a, end=b)


def downloaded_file(session, caller, workspace, directory, message):
    """Match the server-side tool call and the one returned local attachment."""
    event = _message(_client(session, caller), session, message)
    matches = []
    for call in event.get("content", []):
        if call.get("type") != "tool" or call.get("name") != "execute":
            continue
        state = call["state"]
        meta = state.get("metadata", {})
        calls = meta.get("toolCalls", [])
        if (event.get("type") != "assistant" or event.get("agent") != "build"
                or state.get("status") != "completed" or meta.get("truncated") is not False
                or len(calls) != 1 or calls[0].get("tool") != "jwu.jwu_attachments"
                or calls[0].get("status") != "completed"):
            continue
        params = calls[0]["input"]
        if (params.get("download") is not True or params.get("dest") != str(directory)
                or params.get("workspace") != workspace):
            continue
        part, = state["content"]
        data = json.loads(part["text"])
        item, = data["downloaded"]
        name = item["filename"]
        if (part["type"] != "text" or data.get("dest") != str(directory)
                or item["workspace"] != workspace or item["key"] != params["key"] or data["key"] != item["key"]
                or item["path"] != str(directory / name) or not any(
                    a["id"] == item["id"] and a["filename"] == name and a["size"] == item["bytes"]
                    for a in data["attachments"])):
            continue
        matches.append((name, item["bytes"], call["time"]["ran"], call["time"]["completed"], item["key"]))
    if len(matches) != 1:
        raise ValueError("Не найдена однозначная загрузка одного вложения Jwu.")
    return matches[0]


def recorded_outputs(session, caller, directory, messages):
    """Only exact paths and digests printed by the original Build tool, never chat prose."""
    if not messages:
        return {}
    cli = _client(session, caller)
    if len(messages) > 32 or len(set(messages)) != len(messages):
        raise ValueError("Укажите до 32 разных сообщений запуска.")
    proofs = {}
    for mid in messages:
        source = _message(cli, session, mid)
        if source["type"] != "assistant" or source["agent"] != "build":
            raise ValueError("Нужны исходные запуски Build.")
        for call in source["content"]:
            if call["type"] != "tool" or call["name"] != "shell":
                continue
            state = call["state"]
            meta = state["metadata"]
            if (state["status"] != "completed" or meta.get("status") != "completed"
                    or meta.get("exit") != 0 or meta.get("truncated") is not False):
                continue
            cmd = state["input"]["command"].replace("$HOME/", str(Path.home()) + "/")
            for part in state["content"]:
                if part["type"] != "text":
                    continue
                pattern = r"^([0-9a-f]{64})  " + re.escape(str(directory)) + r"/([\w.-]+)$"
                for digest, name in re.findall(pattern, part["text"], re.M):
                    export = name.endswith((".diff", ".patch")) and _writes_diff(cmd, directory, name)
                    if export or _checks_allocated(cmd, directory, name):
                        proofs.setdefault(name, []).append((call["time"]["ran"], call["time"]["completed"], digest, export))
    return proofs


def _checks_allocated(cmd, directory, name):
    """A checksum alone is useful only for a file allocated by Jwu before the run."""
    last = cmd.strip().split("\n")[-1]
    if not last.startswith("shasum -a 256 "):
        return False
    args = last.removeprefix("shasum -a 256 ").split()
    if str(directory / name) in args:
        return True
    for var in re.findall(r'^([a-zA-Z_]\w*)=(?:"' + re.escape(str(directory)) + r'"|'
                          + re.escape(str(directory)) + r')$', cmd, re.M):
        if '"$' + var + "/" + name + '"' in args:
            return True
    return False


def _writes_diff(cmd, directory, name):
    # A registered private directory can receive several exports in one run.
    lines = cmd.splitlines()
    if not lines or lines[0] != "set -e":
        return False
    for i, line in enumerate(lines):
        if str(directory) not in line:
            continue
        match = re.fullmatch(r'([a-zA-Z_]\w*)="' + re.escape(str(directory)) + '"', line)
        if match:
            var = re.escape('"$' + match[1])
            break
        if line.startswith("jwu_git diff ") and ' > "' + str(directory) + '/' in line:
            var = re.escape('"' + str(directory))
            i -= 1
            break
        return False
    else:
        return False
    dest = var + "/" + re.escape(name) + '"'
    if not _straight_line(lines[1:i+1]):
        return False
    written = False
    hashed = False
    for line in lines[i+1:]:
        if hashed:
            if not re.fullmatch(r'wc -l [\w$"/.,{} -]+|jwu_git diff --(?:short)?stat(?: [\w./-]+)?'
                                r'|ls -l "/[\w./-]+" \| head', line):
                return False
        elif re.fullmatch(r'(?:jwu_git diff [\w./ -]+ >|cp "/[\w./-]+\.(?:diff|patch)") ' + dest, line):
            if written:
                return False
            written = True
        elif line.startswith("shasum -a 256 "):
            args = line[len("shasum -a 256 "):]
            group = re.fullmatch(var + r'/"\{([\w.,-]+)\}\.(diff|patch)', args)
            hashed = written and (bool(group and name.endswith("." + group[2]) and Path(name).stem in group[1].split(","))
                                  or all(re.fullmatch(var + r'/[\w.-]+\.(?:diff|patch)"', a) for a in args.split())
                                  and any(re.fullmatch(dest, a) for a in args.split()))
            if not hashed:
                return False
        elif not re.fullmatch(r'umask 077|mkdir ' + var + r'"|jwu_git diff [\w./ -]+ > ' + var
                              + r'/[\w.-]+\.(?:diff|patch)"', line):
            return False
    return hashed


def _straight_line(lines):
    """Only completed checks before the export; reject branches and unterminated shell constructs."""
    prelude = "\n".join(lines)
    prelude = re.sub(r"(?m)^python3 [\w./\"$ -]+ <<'(\w+)'\n[\s\S]*?^\1$", "python3 check", prelude)
    prelude = re.sub(r"<<<'[\w \n]+'", "", prelude)
    for line in prelude.splitlines():
        if not re.fullmatch(r'\w+="/[\w./-]+"|jwu_git (?:diff|ls-remote|merge-base) [\w./*\' -]+(?: \| xargs [\w./ -]+)?'
                            r'|[\w./-]+/(?:python|ruff) [\w./ -]+(?: *> "\$\w+/[\w.-]+")?|python3 check'
                            r'|for \w+ in \$\(jwu_git diff --name-only [\w.*\' -]+\); do node --check "\$\w+"; done',
                            line):
            return False
    return True
