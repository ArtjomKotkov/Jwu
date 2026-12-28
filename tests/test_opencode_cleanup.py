import json

import pytest

from jwu import opencode_cleanup as oc


def test_sibling_on_second_page_blocks_even_when_idle(tmp_path, monkeypatch):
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
    with pytest.raises(ValueError, match="другим открытым"):
        oc.check_sessions(current, [root])
    rows[1]["location"]["directory"] = str(tmp_path / "copy2")
    oc.check_sessions(current, [root])
    with pytest.raises(ValueError, match="Исполнитель"):
        oc.check_sessions("oc-unknown", [root])
    rows[0]["location"]["directory"] = str(root)
    with pytest.raises(ValueError, match="перенесите"):
        oc.check_sessions(current, [root])
