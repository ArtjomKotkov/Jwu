"""One owner and an explicit workspace scope per process."""
import json
import ipaddress
import os
import re
import secrets
import sqlite3
import ssl
import socketserver
import stat
import threading
from contextlib import contextmanager
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone
from pathlib import Path

from ..core import chat_targets, workspaces
from ..core import addons, gitpolicy, syncstate
from ..core.job_access import session_key
from ..core.store import SCHEMA_VERSION, Store
from ..core import chat_roles, cleanup_instructions
from . import home
from .safe import text


def _counters(store, ws):
    now = datetime.now(timezone.utc)
    ttl = gitpolicy.load_existing(store, ws.id).request_ttl
    rows = store.conn.execute("SELECT created_at FROM git_grants WHERE workspace_id=? AND status='requested'", (ws.id,))
    pending = sum((now - datetime.fromisoformat(row[0])).total_seconds() < ttl for row in rows)
    pending += store.conn.execute(
        "SELECT count(*) FROM ssh_grants WHERE workspace_id=? AND status='requested' AND expires_at>?",
        (ws.id, int(now.timestamp()))).fetchone()[0]
    unread = store.conn.execute(
        "SELECT count(*) FROM mentions WHERE workspace_id=? AND archived=0 AND seen=0", (ws.id,)).fetchone()[0]
    return {"pending": pending, "unread": unread}

ROOT = Path(__file__).resolve().parents[2] / "dashboard/src"
if not ROOT.is_dir():
    ROOT = ROOT.parent.parent.parent / "dashboard/src"  # source checkout
ASSETS = {"": "live/index.html", **{name: name for name in ("theme.css", "operations.css", "indexing.css")},
          **{f"live/{p.name}": f"live/{p.name}" for p in (ROOT / "live").glob("*.js")}}


def _gateway(bind, hostname, cert, key, client_ca):
    if not any((hostname, cert, key, client_ca)) and bind == "127.0.0.1":
        return None
    ip = ipaddress.IPv4Address(bind)
    if not any(ip in ipaddress.IPv4Network(net) for net in (
            "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")):
        raise ValueError("Укажите конкретный адрес частного интерфейса.")
    if not all((cert, key, client_ca)):
        raise ValueError("Для шлюза нужны сертификат, закрытый ключ и CA устройств.")
    if hostname and (len(hostname) > 253 or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", hostname)):
        raise ValueError("Укажите DNS-имя из сертификата без схемы и порта.")
    if Path(key).stat().st_mode & 0o077:
        raise ValueError("Закрытый ключ доступен другим пользователям.")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert, key)
    tls.load_verify_locations(cafile=client_ca)
    tls.verify_mode = ssl.CERT_REQUIRED
    return tls


class _ViewStore(Store):
    """Reuse raw rows only within one read transaction, never mutable PR objects."""
    def _latest_pr_rows(self):
        if not hasattr(self, "_pr_rows"):
            self._pr_rows = super()._latest_pr_rows()
        return self._pr_rows

    def _latest_issue_rows(self):
        if not hasattr(self, "_issue_rows"):
            self._issue_rows = super()._latest_issue_rows()
        return self._issue_rows


class Dashboard(ThreadingHTTPServer):
    def __init__(self, path, allow, admin=False, port=0, component="", server="", *,
                 bind="127.0.0.1", hostname="", cert=None, key=None, client_ca=None, rpc_only=False,
                 plan_management=False, profile_photos=False, manual_jobs=False, all_active=False, policy_editor=False):
        if all_active and (all_active is not True or allow or not rpc_only or component or server):
            raise ValueError("Все активные воркспейсы доступны только в отдельном режиме локального RPC.")
        self.all_active = all_active
        self.manual_jobs = admin and rpc_only and manual_jobs and not component
        self.chat_roles = admin and rpc_only
        self._sync_lock = threading.Lock()
        self._syncs = {}
        self.plan_management = rpc_only and plan_management
        self.policy_editor = rpc_only and admin and policy_editor is True
        self.profile_photos = rpc_only and profile_photos
        self.tls = _gateway(bind, hostname, cert, key, client_ca)
        self.path = Path(path).resolve(strict=True)
        self.identity = self.path.stat()
        self._bindings = {}
        self._binding_lock = threading.Lock()
        self.target = None
        self.owner = secrets.token_hex(32)
        with Store(self.path, read_only=True) as store:
            if (not allow and not all_active) or store.get_meta("schema_version") != str(SCHEMA_VERSION) or store._needs_schema():
                raise ValueError("Нужны актуальная схема Jwu и список разрешённых воркспейсов.")
            if all_active:
                self._spaces(store)
            for slug in allow or ():
                ws = store.get_workspace_by_slug(slug)
                if not ws or ws.archived:
                    raise ValueError("Недоступный воркспейс.")
                self._bindings[slug] = (ws.id, ws.created_at)
            if component or server:
                self.target = chat_targets.inspect_target(store, component, client="opencode", server=server)
                if self.target.workspace not in self._bindings or not self.target.session_id:
                    raise ValueError("Нет назначенного чата разрешённого компонента.")
        self.admin = admin
        self.key = secrets.token_urlsafe(32)
        self.expires = time.monotonic() + 3600
        super().__init__((bind, port), Handler, bind_and_activate=not rpc_only)
        if rpc_only:
            self.server_close()
            return
        default = 443 if self.tls else 80
        self.host = (hostname or bind) + ("" if self.server_port == default else f":{self.server_port}")
        self.origin = ("https://" if self.tls else "http://") + self.host

    def finish_request(self, request, client_address):
        if not self.tls:
            return super().finish_request(request, client_address)
        # Handshake in the connection thread, before parsing HTTP or exposing assets.
        request.settimeout(10)
        try:
            with self.tls.wrap_socket(request, server_side=True) as secure:
                super().finish_request(secure, client_address)
        except (ssl.SSLError, TimeoutError, ConnectionError):
            return

    def _accept(self, ws):
        if not ws or ws.archived:
            return False
        binding = (ws.id, ws.created_at)
        # RPC previews address a slug. Never retarget it during this process,
        # even if it disappears between two requests or concurrent warm passes.
        with self._binding_lock:
            if self.all_active:
                self._bindings.setdefault(ws.slug, binding)
            return self._bindings.get(ws.slug) == binding

    def _spaces(self, store):
        if self.all_active:
            return [ws for ws in store.list_workspaces() if self._accept(ws)]
        return [self.workspace(store, slug) for slug in self._bindings]

    @property
    def allowed(self):
        """Detached snapshot for warm workers; each worker revalidates its slug."""
        if not self.all_active:
            return self._bindings.copy()
        try:
            if os.path.samestat(self.path.stat(), self.identity):
                with Store(self.path, read_only=True) as store:
                    return {ws.slug: (ws.id, ws.created_at) for ws in self._spaces(store)}
        except (OSError, sqlite3.Error):
            pass
        return {}

    def workspace(self, store, slug):
        ws = store.get_workspace_by_slug(slug)
        if not self._accept(ws):
            raise PermissionError
        store.workspace_id = ws.id
        return ws

    @contextmanager
    def _scoped(self, slug, *, read_only=False):
        with Store(self.path, read_only=True) as reader:
            ws = self.workspace(reader, slug)
            if read_only:
                yield reader, ws
                return
        with Store(self.path, ws.id) as store:
            yield store, self.workspace(store, slug)

    def executor(self, store, ws):
        target = self.target
        if not target or target.workspace != ws.slug:
            return ""
        current = chat_targets.inspect_target(store, target.component, client="opencode", server=target.server)
        if current != target:
            raise PermissionError
        return session_key("opencode", target.session_id)

    def _sync_status(self, store, ws, tracked=""):
        from ..core import daemon
        with self._sync_lock:
            manual = self._syncs.get(ws.slug, {"state": "idle"})
        if manual["state"] == "running" or tracked and manual.get("id") == tracked:
            return manual
        if ws.provider not in ("github", "jira"):
            return manual
        started = daemon.pass_in_progress(store)
        report = syncstate.read(store, ws.id).get("daemon", {})
        completed = "daemon:" + (report.get("started") or "")
        if tracked and tracked == completed and report.get("started"):
            return dict(state="done", id=tracked, failed=[text(k) for k in report.get("failed", [])])
        if started and report.get("started") != started:
            return dict(state="running", id="daemon:" + started, failed=[])
        return manual

    def _start_sync(self, source, ws, payload):
        slug = ws.slug
        if ws.provider not in ("github", "jira") or payload != {"confirm": slug, "version": ws.updated_at}:
            raise PermissionError
        current = self._sync_status(source, ws)
        if current["state"] == "running":
            return current

        def execute():
            result = dict(state="error", error="Синхронизация прервана. Проверьте подключение.")
            try:
                if not os.path.samestat(self.path.stat(), self.identity):
                    raise PermissionError
                with Store(self.path, ws.id) as store:
                    target = self.workspace(store, slug)
                    if target.provider != ws.provider or target.updated_at != ws.updated_at:
                        raise PermissionError
                    result = dict(state="done", **home.sync(store, target, payload, session=""))
            except PermissionError:
                result = dict(state="error", error="Настройки изменились. Обновите страницу.")
            except Exception:
                # Provider exceptions can contain credentials or private URLs.
                pass
            finally:
                with self._sync_lock:
                    self._syncs[slug] = dict(result, id=run_id)

        with self._sync_lock:
            active = self._syncs.get(slug)
            if active and active["state"] == "running":
                return active
            run_id = secrets.token_hex(16)
            status = dict(state="running", id=run_id, failed=[])
            self._syncs[slug] = status
            try:
                threading.Thread(target=execute, name="dashboard-sync", daemon=False).start()
            except RuntimeError:
                self._syncs.pop(slug, None)
                raise
            return status

    def dispatch(self, action, request):
        from . import access, board, work

        if not os.path.samestat(self.path.stat(), self.identity):
            raise PermissionError
        slug = request.get("ws", "")
        if not isinstance(slug, str):
            raise ValueError
        if action == "cleanup-role" and self.chat_roles:
            if slug:
                raise PermissionError
            with _ViewStore(self.path, read_only=True) as store:
                return chat_roles.selection(store, None)
        if action == "view":
            page, item = request.get("page"), request.get("item", "")
            if not isinstance(page, str) or not isinstance(item, str):
                raise ValueError
            with _ViewStore(self.path, read_only=True) as store:
                store.conn.execute("PRAGMA query_only = ON")
                store.conn.execute("BEGIN")
                if page in ("inbox-all", "inbox-status"):
                    from . import inbox

                    if slug or item:
                        raise ValueError("Для общей очереди не указывайте воркспейс или номер.")
                    data = inbox.view(store, self._spaces(store), self.owner, self.admin,
                                      summary=page == "inbox-status")
                elif page == "home":
                    spaces = self._spaces(store)
                    data = home.summary(store, spaces)
                    if self.chat_roles:
                        data["role"] = chat_roles.selection(store, None)
                        data["cleanupInstructions"] = cleanup_instructions.read(store)
                    for row, ws in zip(data["spaces"], spaces, strict=True):
                        row.update(_counters(store, ws))
                        row["syncJob"] = self._sync_status(store, ws)
                    directory = request.get("directory")
                    if isinstance(directory, str) and directory.startswith("/") and len(directory) < 4096:
                        match = workspaces.workspace_for_path(store, directory)
                        if match and any(ws.id == match[0].id for ws in spaces):
                            data["context"] = match[0].slug
                elif page == "disk-refresh":
                    from . import resources
                    if not self.admin:
                        raise PermissionError
                    spaces = [self.workspace(store, slug)] if slug else self._spaces(store)
                    data = dict(spaces=[dict(slug=ws.slug, name=text(ws.name or ws.slug),
                                             usage=resources.summary(store, ws, paths=True, manual=True))
                                        for ws in spaces], **home._disk(store))
                elif page == "chat-options":
                    candidates = request.get("candidates")
                    if not self.chat_roles or not isinstance(candidates, list) or not 1 <= len(candidates) <= 50:
                        raise PermissionError
                    scope = self.workspace(store, slug) if slug else None
                    if "role" in request and request["role"] != chat_roles.selection(store, scope):
                        raise PermissionError
                    data = {"ids": [c["id"] for c in candidates if chat_roles.valid_candidate(c)
                                    and ("role" not in request or c["id"] == request["role"]["id"])]}
                elif page == "addons":
                    if slug:
                        self.workspace(store, slug)
                    return {"data": {"samples": [], "addons": [
                        dict(name=text(a.name), version=text(a.version), state=text(a.state), active=a.active)
                        for a in addons.load()]}, "writable": self.admin}
                else:
                    ws = self.workspace(store, slug)
                    if page == "job-chat":
                        if not self.admin or not re.fullmatch(r"[1-9]\d{0,17}", item):
                            raise PermissionError
                        candidates = request.get("candidates")
                        if not isinstance(candidates, list) or not 1 <= len(candidates) <= 50:
                            raise ValueError
                        job = store.get_job(int(item))
                        match = None
                        if job and job.status == "active" and job.assignment == "assigned":
                            for candidate in candidates:
                                sid = candidate["id"]
                                if (not isinstance(sid,str) or not re.fullmatch(r"ses_[a-zA-Z0-9_-]{1,128}", sid)
                                        or session_key("opencode", sid) != job.assigned_session):
                                    continue
                                if chat_roles.job_chat_matches(store, ws, candidate):
                                    match = sid
                                break
                        return {"data": {"chat": match}, "writable": self.admin}
                    if page == "sync-status":
                        return {"data": self._sync_status(store, ws, item), "writable": self.admin}
                    if page == "events":
                        return {"data": {"events": [
                            dict(source=text(m.source), title=text(m.place or m.summary), date=text(m.created),
                                 author=text(m.author), seen=m.seen) for m in store.list_mentions(limit=100)
                        ]}, "writable": self.admin}
                    if page in ("tasks", "task", "pr"):
                        module = board
                    elif page in ("jobs", "job", "plans", "plan"):
                        module = work
                    elif page in ("access", "inbox", "policies"):
                        module = access
                    elif page in ("overview", "rules", "resources", "system", "index"):
                        module = home
                    else:
                        raise ValueError
                    session = self.owner if module is access else self.executor(store, ws) if module in (board, work) else ""
                    if module is board and self.manual_jobs:
                        session = board.MANUAL
                    options = {"editor": True, "allowed": self._accept} if module is access and self.policy_editor else {}
                    data = module.view(store, ws, page, item, session=session, writable=self.admin, **options)
                    if page == "overview" and self.chat_roles:
                        data["role"] = chat_roles.selection(store, ws)
                    if page != "index":
                        data["syncJob"] = self._sync_status(store, ws)
                    if module is board and self.profile_photos:
                        data["autoPhotos"] = True
                        data["jiraProfiles"] = bool(ws.jira_enabled)
                        data["canFetchPhotos"] = bool(ws.bitbucket_enabled)
                        data["canFetchJiraPhotos"] = bool(ws.jira_enabled and page == "task" and data["fields"])
                    if page in ("plans", "plan") and self.plan_management:
                        data["canManagePlans"] = True
                    if page == "system" and self.plan_management:
                        data["canManagePlans"] = True
                    if module is board and self.manual_jobs:
                        data["manualJobs"] = True
                        if page in ("tasks", "task"):
                            data["launchPaths"] = [p.path for p in ws.paths if text(p.path)==p.path and Path(p.path).is_dir()]
                    elif module is board and session and self.admin:
                        data["target"] = str(self.target.component)
                    if page == "job" and session and data["job"]["assignment"] == "assigned" and store.get_job(int(item)).assigned_session == session:
                        data["chat"] = self.target.session_id
                return {"data": data, "writable": self.admin}
        write = {"avatars": board.avatars, "details": board.details, "take": board.take, "reopen": work.reopen, "decide": access.decide,
                 "policy": access.policy}.get(action)
        payload = request.get("payload")
        if action == "chat-role" and self.chat_roles and isinstance(payload, dict):
            if slug:
                with self._scoped(slug) as (store, ws):
                    return chat_roles.save(store, ws, payload)
            with Store(self.path) as store:
                return chat_roles.save(store, None, payload)
        if not slug or not isinstance(payload, dict):
            raise PermissionError
        if action == "board-groups" and self.admin:
            from ..core import board_groups
            with self._scoped(slug) as (store, ws):
                try:
                    return board_groups.save(store, ws, payload)
                except ValueError as exc:
                    return {"ok": False, "error": text(str(exc), 300)}
        if action == "launch-check" and self.manual_jobs:
            directory = request.get("directory")
            if not isinstance(directory, str):
                raise PermissionError
            session = board.MANUAL
            if "sessionID" in request:
                sid = request.get("sessionID")
                if not isinstance(sid, str) or not re.fullmatch(r"ses_[A-Za-z0-9_-]{1,128}", sid):
                    raise PermissionError
                session = session_key("opencode", sid)
            with self._scoped(slug, read_only=True) as (store, ws):
                # Compare both session-specific revisions against the same WAL snapshot.
                store.conn.execute("BEGIN")
                return board.take(store, ws, payload, session=session, launch_directory=directory)
        if action == "sync" and self.admin:
            with self._scoped(slug, read_only=True) as (store, ws):
                return self._start_sync(store, ws, payload)
        if action == "index" and self.admin:
            from . import indexing
            with self._scoped(slug, read_only=True) as (store, ws):
                try:
                    return indexing.start(store, ws, payload, session=self.owner)
                except ValueError as exc:
                    return {"ok": False, "error": text(str(exc))}
        if action == "plan" and self.plan_management:
            from . import plan_actions
            with self._scoped(slug) as (store, ws):
                try:
                    return plan_actions.apply(store, ws, payload, session="")
                except ValueError as exc:
                    return {"ok": False, "error": text(str(exc), 400)}
        if not write or not (self.admin or action == "avatars" and self.profile_photos):
            raise PermissionError
        with self._scoped(slug, read_only=action in ("details", "avatars")) as (store, ws):
            if action == "take":
                import fcntl

                if self.manual_jobs:
                    return write(store, ws, payload, session=board.MANUAL)
                if not self.target or self.target.workspace != ws.slug:
                    raise PermissionError
                # Share the owner terminal's target lock through todo.take's commit.
                fd = os.open(self.target.path.parent / ".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as lock:
                    chat_targets._private(os.fstat(fd))
                    fcntl.flock(lock, fcntl.LOCK_SH)
                    return write(store, ws, payload, session=self.executor(store, ws))
            session = self.owner if action in ("decide", "policy") else ""
            if action == "policy" and self.policy_editor:
                return access.policy(store, ws, payload, session=session, editor=True, allowed=self._accept)
            return write(store, ws, payload, session=session)


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", mime="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get_all("Host") != [self.server.host] or not self.path.startswith("/dashboard/"):
            return self.reply(403)
        asset = ASSETS.get(self.path[len("/dashboard/"):])
        if not asset:
            return self.reply(404)
        file = ROOT / asset
        self.reply(200, file.read_bytes(), {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}[file.suffix])

    def do_POST(self):
        srv = self.server
        if (self.headers.get_all("Host") != [srv.host] or self.headers.get_all("Origin") != [srv.origin]
                or not self.path.startswith("/dashboard/api/")):
            return self.reply(403)
        if time.monotonic() >= srv.expires or not secrets.compare_digest(
                self.headers.get("Authorization", "").encode(), ("Bearer " + srv.key).encode()):
            return self.reply(401)
        try:
            size = int(self.headers.get("Content-Length", "-1"))
            if not 0 < size <= 65536 or self.headers.get_content_type() != "application/json":
                raise ValueError
            request = json.loads(self.rfile.read(size))
            if not isinstance(request, dict):
                raise ValueError
            result = srv.dispatch(self.path[len("/dashboard/api/"):], request)
            body = json.dumps(result, allow_nan=False).encode()
        except PermissionError:
            return self.reply(403)
        except (ValueError, KeyError, TypeError, RecursionError):
            return self.reply(400)
        except Exception:
            return self.reply(500)
        self.reply(200, body)


class _LocalRPC(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


class _RPCRequest(socketserver.StreamRequestHandler):
    timeout = 10

    def handle(self):
        try:
            raw = self.rfile.readline(65537)
            if len(raw) > 65536 or not raw.endswith(b"\n"):
                raise ValueError
            message = json.loads(raw)
            if not isinstance(message, dict) or not isinstance(message.get("body"), dict):
                raise ValueError
            response = self.server.dashboard.dispatch(message["action"], message["body"])
            status, body = 200, json.dumps(response, allow_nan=False)
        except PermissionError:
            status, body = 403, ""
        except (ValueError, KeyError, TypeError, RecursionError):
            status, body = 400, ""
        except Exception:
            status, body = 500, ""
        self.wfile.write(json.dumps({"status":status, "body":body}).encode()+b"\n")


@contextmanager
def local_rpc(dashboard):
    """Only an owner-started process delegates its selected scope to local OpenCode."""
    directory = Path.home()/".jwu-opencode"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError("Нужен личный каталог ~/.jwu-opencode с правами 0700.")
    path = directory/"dashboard.sock"
    with _LocalRPC(str(path), _RPCRequest) as endpoint:
        identity = path.lstat()
        try:
            path.chmod(0o600)
            endpoint.dashboard = dashboard
            yield endpoint
        finally:
            if path.exists() and os.path.samestat(identity, path.lstat()):
                path.unlink()


def serve(path, allow, admin, port, component, server, *, opencode=False, **gateway):
    if opencode and (port or gateway.get("bind","127.0.0.1")!="127.0.0.1" or
                     any(gateway.get(k) for k in ("hostname","cert","key","client_ca"))):
        raise ValueError("Режим OpenCode несовместим с параметрами HTTP.")
    with Dashboard(path, allow, admin, port, component, server, rpc_only=opencode, **gateway) as server:
        if opencode:
            with local_rpc(server) as endpoint:
                print("OpenCode · доступ до остановки процесса ·", "Владелец" if admin else "Только чтение")
                endpoint.serve_forever()
            return
        print(f"{server.origin}/dashboard/ · {'Владелец' if admin else 'Только чтение'}")
        print("Ключ на один час, не передавайте его в чат:", server.key)
        server.serve_forever()
