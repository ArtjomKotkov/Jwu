"""Local TLS gateway, using temporary fixtures only."""
import json
import shutil
import ssl
import subprocess
import threading
from http.client import HTTPConnection
from socket import create_connection

import pytest

from jwu.core.store import Store
from jwu.web.server import Dashboard


@pytest.mark.parametrize("bind", ["0.0.0.0", "192.168.1.2", "100.64.1.2", "localhost", "203.0.113.42"])
def test_no_external_plaintext(bind, tmp_path):
    with pytest.raises(ValueError):
        Dashboard(tmp_path / "absent.db", ["work"], bind=bind)


def certificates(folder):
    binary = shutil.which("openssl")
    if not binary:
        pytest.skip("openssl required for throwaway client and server certificates")
    for name, usage in [("dashboard.test","serverAuth"), ("device.test","clientAuth"), ("other.test","clientAuth")]:
        subprocess.run([binary, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-nodes", "-days", "1", "-subj", "/CN="+name, "-addext", "subjectAltName=DNS:"+name+",DNS:local.playwright",
                        "-addext", "extendedKeyUsage="+usage, "-keyout", name+".key", "-out", name+".pem"],
                       cwd=folder, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=15)
        (folder/(name+".key")).chmod(0o600)
    return dict(hostname="dashboard.test",cert=folder/"dashboard.test.pem",key=folder/"dashboard.test.key",
                client_ca=folder/"device.test.pem")


def test_client_certificate_and_session_required(tmp_path):
    opts = certificates(tmp_path)
    db = tmp_path/"memory.db"
    with Store(db) as store:
        store.create_workspace("not-visible")
    with Dashboard(db, ["work"], **opts) as srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        def send(device, token="", origin=None, action="view", host=None):
            ctx = ssl.create_default_context(cafile=opts["cert"])
            if device:
                ctx.load_cert_chain(tmp_path/(device+".pem"), tmp_path/(device+".key"))
            conn = HTTPConnection(srv.host, timeout=3)
            try:
                conn.sock = ctx.wrap_socket(create_connection(srv.server_address, timeout=3),
                                            server_hostname=opts["hostname"])
                conn.request("POST", "/dashboard/api/"+action, json.dumps({"page":"home","ws":"work","payload":{}}),
                             {"Content-Type":"application/json","Origin":origin or srv.origin,
                              "Host":host or srv.host,"Authorization":"Bearer "+token})
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()
        try:
            for device in ("","other.test"):
                with pytest.raises((ssl.SSLError, ConnectionError)):
                    send(device, srv.key)
            assert send("device.test")[0] == 401
            assert send("device.test", srv.key, origin="http://"+srv.host)[0] == 403
            assert send("device.test", srv.key, host="other.test")[0] == 403
            assert send("device.test", srv.key, action="take")[0] == 403
            status, body = send("device.test", srv.key)
            assert status == 200 and [s["slug"] for s in json.loads(body)["data"]["spaces"]] == ["work"]
        finally:
            srv.shutdown()
            thread.join(3)
