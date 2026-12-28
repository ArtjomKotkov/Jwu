"""Prepare the OpenCode bridge and a separate, offline Desktop distribution."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from .install_files import Installation, read_json


def _assets() -> Path:
    packages = Path(__file__).resolve().parents[1]
    if packages.name == "src" and (packages.parent / "pyproject.toml").is_file():
        packages = packages.parent
    return packages / "dashboard"


def _script(live: Path) -> str:
    """Mirror the named local imports and declarations in dashboard/scripts/build.js."""
    modules = []
    seen = set()

    def bundle(name):
        if name in seen:
            return
        seen.add(name)
        code = (live / name).read_text(encoding="utf-8")

        def dependency(match):
            names, child = match.groups()
            bundle(child)
            return "const {" + names.replace(" as ", ":") + "} = modules['" + child + "'];"

        code = re.sub(r"^import \{([\w, ]+)\} from '\./([a-z-]+\.js)'[; ]*$", dependency, code, flags=re.M)
        exports = r"^export (const|function) (\w+)"
        names = [key for _, key in re.findall(exports, code, re.M)]
        code = re.sub(exports, r"\1 \2", code, flags=re.M)
        if re.search(r"^[ \t]*(?:export|import)\b", code, re.M):
            raise ValueError(f"Неподдерживаемый модуль Dashboard: {name}")
        modules.append(f"modules['{name}'] = (()=>{{\n{code}\nreturn {{{','.join(names)}}};\n}})();")

    bundle("main.js")
    script = "(()=>{'use strict';const modules=Object.create(null);\n" + "\n".join(modules) + "\n})();"
    return re.sub("</script", r"<\\/script", script, flags=re.I)


def _panel(src: Path) -> bytes:
    live = src / "live"
    script = _script(live)
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    html = (live / "index.html").read_bytes().decode()

    def replace(marker, value):
        nonlocal html
        if html.count(marker) != 1:
            raise ValueError(f"Неожиданный шаблон Dashboard: {marker}")
        html = html.replace(marker, value)

    replace('<script type="module" src="./live/main.js"></script>', "")
    policy = (f"default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; "
              "img-src data:; base-uri 'none'; form-action 'none'")
    replace("<title>", f'<meta http-equiv="Content-Security-Policy" content="{policy}"><title>')
    replace("</html>", f"<script>{script}</script></html>")
    for name in ("theme.css", "indexing.css", "operations.css"):
        css = (src / name).read_bytes().decode()
        replace(f'<link rel="stylesheet" href="./{name}">', f"<style>{css}</style>")
    return ("module.exports = " + json.dumps(html, ensure_ascii=False) + "\n").encode()


def _desktop(assets: Path) -> bytes:
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        # Fixed order and timestamps keep repeated previews byte-identical.
        for name in ("plugin.toml", "init.js", "panel.js"):
            data = _panel(assets / "src") if name == "panel.js" else (assets / "opencode" / name).read_bytes()
            archive.writestr(ZipInfo(f"jwu-dashboard/{name}"), data)
    return output.getvalue()


def plan_dashboard(plan: Installation, root: Path) -> Path:
    """Return the absolute package directory for the caller's plugins entry."""
    assets = _assets()
    source = assets / "opencode"
    dest = Path(os.path.abspath(root)) / "jwu-dashboard"
    bridge = dest / "bridge"
    package = read_json((source / "package.json").read_text(encoding="utf-8"))
    # Desktop loads the separate manifest. Never advertise GUI code to the server.
    if package.get("exports", {}).get(".") != "./bridge.mjs":
        raise ValueError("Неизвестная точка входа Dashboard для OpenCode")
    package["exports"] = {".": "./bridge.mjs"}
    label = "OpenCode: Jwu Dashboard"
    plan.add(dest / "jwu-dashboard.zip", label, _desktop(assets))
    for name in ("README.md", "agent.py"):
        plan.add(dest / name, label, (source / name).read_bytes())
    for name in ("launch.mjs", "bridge.mjs"):
        plan.add(bridge / name, label, (source / name).read_bytes())
    plan.add(bridge / "package.json", label, (json.dumps(package, indent=2) + "\n").encode())
    plan.notices.extend([
        f"Dashboard: только для личного сервера. Проверьте @opencode/plugin в {bridge} "
        "и доверие к плагину. Jwu не устанавливает зависимости npm.",
        f"Desktop: {dest / 'jwu-dashboard.zip'} распакуйте только в отдельном профиле GUI. "
        f"См. {dest / 'README.md'}.",
        "Для чтения запустите вручную: jwu web --opencode --allow <slug>. "
        "Доступ получат все клиенты и плагины сервера.",
    ])
    return bridge
