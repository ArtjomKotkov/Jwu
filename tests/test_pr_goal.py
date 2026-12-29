"""Run the Build skill's actual Code Mode snippets against synthetic PRs."""
import json
import re
import shutil
import subprocess

import pytest

from jwu.core import closed_cleanup, job_access, resource_inventory
from jwu.skills_install import skill_bundle
from tests.test_scratch import allocate, close, env, seal


def scripts():
    source = (skill_bundle("opencode") / "jwu-task-goal" / "SKILL.md").read_text(encoding="utf-8")
    return re.findall(r"```js\n(.*?)\n```", source, re.S)


def run_node(code):
    if not shutil.which("node"):
        pytest.skip("Node is needed for Code Mode examples")
    return subprocess.check_output(["node", "--input-type=module"], input=code, text=True, timeout=15)


def test_wait_and_close_decisions():
    finish, timer = scripts()
    run_node(finish + "\nconst tick = async (args,tools,now=1,state=null) => {\n" + timer + "\n}\n" + r"""
import assert from 'node:assert/strict'
const head = '1'.repeat(40), other = '2'.repeat(40)
const id = 'demo/P/r#12', scope = [{id,head,own:true}]
const report = {id,head,complete:true,findings:0}
const check = {id,head,complete:true,states:['passed','running']}
const decide = (r={},c={},prev=null,strict=false) =>
  finish(scope,[{...report,...r}],[{...check,...c}],true,prev,strict)
assert.equal(decide(), 'offer-running')
assert.equal(decide({},{states:['passed']}), 'offer-passed')
assert.equal(decide({},{},null,true), 'offer-explicit-change')
assert.equal(decide({},{},'close',true), 'hold')
assert.equal(decide({},{},'close-accept-running',true), 'continue')
assert.equal(decide({},{},'close'), 'continue')
assert.equal(decide({},{states:['failed']},'close'), 'hold')
for (const p of ['open','asked','wait']) assert.equal(decide({},{},p), 'hold')
assert.equal(decide({},{states:['passed']},'wait'), 'offer-passed')
for (const r of [{head:other},{complete:false},{findings:null},{findings:1,severity:'minor',status:'PASSED'}])
  assert.equal(decide(r), 'hold')
for (const states of [[],['queued'],['running','failed'],['aborted'],['unknown']])
  assert.equal(decide({},{states}), 'hold')
assert.equal(decide({},{head:other}), 'hold')
assert.equal(decide({},{complete:false}), 'hold')
assert.equal(finish(scope,[report],[check],false,null,false), 'hold')
assert.equal(finish([{id,head,own:false}],[report],[check],true,null,false), 'hold')
const second = {id:'demo/P/r#13',head:other,own:true}
const batch = [...scope,second]
assert.equal(finish(batch,[report],[check],true,null,false), 'hold')
assert.equal(finish(batch,[report,{...report,...second}],[check,{...check,...second}],true,null,false),'offer-running')
const ref = {workspace:'demo',project:'P',repo:'r',pr_id:12}
const args = {job:3,until:100,prs:[{ref,head,reviewKey:'ai',ciKeys:['test']}]}
const ai = {key:'ai',state:'INPROGRESS',url:'test',date_added:5,kind:'other'}
const test = {key:'test',state:'INPROGRESS',kind:'tests'}
const ci = {...ref,pr:12,commit:head,builds:[ai,test]}
const tools = {jwu:{jwu_pr_head:async () => ({head}),jwu_builds:async () => ci}}
assert.equal((await tick(args,tools)).send,undefined)
ai.state='SUCCESSFUL'
const signal = await tick(args,tools)
assert.ok(signal.done && signal.send.prompt.includes('отчёт'))
assert.equal(decide({findings:1}), 'hold')
assert.equal(decide(), 'offer-running')
args.prs[0].seen=['ai','test',5,'SUCCESSFUL']
args.prs.push({...args.prs[0],ref:{...ref,pr_id:13},seen:null})
const sibling = {...ci,pr:13,builds:[{...ai,state:'INPROGRESS'},test]}
tools.jwu.jwu_builds=async r => r.pr_id===13 ? sibling : ci
assert.equal((await tick(args,tools)).send,undefined)
sibling.builds[0].state='SUCCESSFUL'
assert.match((await tick(args,tools)).send.prompt,/#13/)
args.prs.pop()
ci.builds=[ai]
assert.equal((await tick(args,tools)).send,undefined)
ci.builds.push(test)
assert.ok((await tick(args,tools)).done)
args.waitFinal=true
assert.equal((await tick(args,tools)).send,undefined)
ai.date_added++
assert.match((await tick(args,tools)).send.prompt,/новый отчёт/)
args.prs[0].seen[2]++
test.state='SUCCESSFUL'
assert.ok((await tick(args,tools)).done)
test.state='FAILED'
assert.match((await tick(args,tools)).send.prompt,/сбой/)
assert.match((await tick(args,tools,100)).send.prompt,/срок/)
tools.jwu.jwu_pr_head=async () => ({head:other})
assert.match((await tick(args,tools)).send.prompt,/HEAD/)
tools.jwu.jwu_pr_head=async () => {throw Error()}
const error=await tick(args,tools)
assert.ok(!error.send && (await tick(args,tools,2,error.state)).done)
""")


def test_close_choice_cleanup_then_archive(env, monkeypatch):
    """Real job and sealed resource, local stand-in for the owning OpenCode session."""
    from jwu import opencode_cleanup

    store, job, path = env
    allocate(env)
    seal(env)
    finish, _ = scripts()
    decisions = json.loads(run_node(finish + """
const pr = {own:true,id:'demo/P/r#12',head:'a'.repeat(40),complete:true}
console.log(JSON.stringify([null,'asked','close'].map(previous =>
  finish([pr],[{...pr,findings:0}],[{...pr,states:['running']}],true,previous,false))))
"""))
    assert decisions == ["offer-running", "hold", "continue"]
    assert store.get_job(job.id).status == "active" and path.exists()
    store.add_job_record(job.id, "Owner: close, clean up and archive. CI still running.", kind="decision")
    done = close(env)
    assert done.status == "done" and path.exists()
    session = {"id": "ses_fixture", "location": {"directory": str(path)}, "time": {}}
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/isolated/opencode")
    monkeypatch.setattr(opencode_cleanup.bounded_process, "run",
                        lambda *a, **kw: (0, json.dumps({"data": [session]}).encode(), b""))
    caller = job_access.session_key("opencode", session["id"])
    def step(**params):
        return closed_cleanup.cleanup(store, job.id, "owner",
                                      check_paths=lambda paths: opencode_cleanup.check_sessions(caller, paths),
                                      **params)
    with job_access.actor("owner", done.lifecycle_token):
        with pytest.raises(ValueError, match="перенесите"):
            step()
        assert "archived" not in session["time"] and path.exists()
        session["location"]["directory"] = str(path.parent)
        preview = step()
        assert preview["can_apply"] and not preview["complete"]
        result = step(dry_run=False, **{k:preview[k] for k in ("resource_id", "action", "preview_token")})
        assert result["complete"] and step()["complete"]
        inventory = resource_inventory.inventory(store, done)
        assert not inventory["items"] and not inventory["orphans"] and not path.exists()
    # Execute only the documented archive commands, on an in-memory transport.
    from shlex import split
    cleanup = (skill_bundle("opencode") / "jwu-cleanup" / "SKILL.md").read_text(encoding="utf-8")
    get, patch = re.findall(r"`(opencode api [^`]+)`", cleanup.split("## Архивирование")[-1])
    calls = []
    def api(command):
        name, cli, method, url, *args = split(command.replace("$OPENCODE_SESSION_ID", session["id"]))
        assert (name, cli, url) == ("opencode", "api", "/api/session/ses_fixture")
        calls.append(method)
        if method == "get":
            return json.loads(json.dumps({"data": session}))["data"]
        assert method == "patch" and args[0] == "--data" and json.loads(args[1]) == {"archived": True}
        session["time"]["archived"] = 1
    current = api(get)
    assert not current.get("parentID") and current["id"] == "ses_fixture" and not current["time"].get("archived")
    api(patch)
    assert api(get)["time"]["archived"] and calls == ["get", "patch", "get"]
