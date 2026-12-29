import json

import pytest

from jwu import opencode_cleanup as oc


def test_only_busy_or_unknown_sibling_blocks_on_second_page(tmp_path, monkeypatch):
    root = tmp_path / "copy"
    root.mkdir()
    current = oc.job_access.session_key("opencode", "ses_owner")
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/isolated/opencode")
    rows = [{"id": "ses_owner", "location": {"directory": str(tmp_path)}},
            {"id": "ses_other", "location": {"directory": str(root / "subfolder")}, "time": {"idle": 42}}]
    def run(cmd, **kw):
        page = int("cursor=" in cmd[-1])
        return 0, json.dumps({"data":[rows[page]], "cursor":{"next":None if page else "page2"}}).encode(), b""
    monkeypatch.setattr(oc.bounded_process, "run", run)
    oc.check_sessions(current, [root])
    rows[1]["time"]["busy"] = 43
    with pytest.raises(ValueError, match="другим открытым"):
        oc.check_sessions(current, [root])
    rows[1]["location"]["directory"] = str(tmp_path / "copy2")
    oc.check_sessions(current, [root])
    with pytest.raises(ValueError, match="Исполнитель"):
        oc.check_sessions("oc-unknown", [root])
    rows[0]["location"]["directory"] = str(root)
    with pytest.raises(ValueError, match="перенесите"):
        oc.check_sessions(current, [root])


@pytest.mark.parametrize("case", ["ok", "wrong", "inside", "other", "missing", "child", "active", "no_meta"])
def test_archived_closer_still_checks_open_sessions(tmp_path, monkeypatch, case):
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/isolated/opencode")
    root = tmp_path / "copy"
    caller = oc.job_access.session_key("opencode", "ses_owner")
    requests = []
    def run(cmd, **kw):
        url = cmd[-1]
        requests.append(url)
        if url == "/api/session/ses_owner":
            if case == "missing":
                return 1, b"", b""
            row = {"id": "ses_wrong" if case == "wrong" else "ses_owner",
                   "parentID": "ses_root" if case == "child" else None,
                   "location": {"directory": str(root if case == "inside" else tmp_path)},
                   "time": {"archived": None if case == "active" else 42}}
            return 0, json.dumps({"data": row}).encode(), b""
        other = {"id": "ses_other", "location": {"directory": str(root if case == "other" else tmp_path)}}
        return 0, json.dumps({"data": [other]}).encode(), b""
    monkeypatch.setattr(oc.bounded_process, "run", run)
    if case == "ok":
        oc.check_sessions(caller, [root], closing_id="ses_owner")
    else:
        with pytest.raises(ValueError):
            oc.check_sessions(caller, [root], closing_id=None if case == "no_meta" else "ses_owner")
    assert requests[0].startswith("/api/session?archived=false")
    assert len(requests) == (1 if case in ("other", "no_meta") else 2)
