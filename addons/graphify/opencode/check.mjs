import assert from "node:assert/strict"
import adapter from "./index.js"
const callbacks=[]
const graphOnly=process.argv.includes("--graph-only")
await adapter.setup({options:{ponytail:!graphOnly},session:{hook:async (name,f)=>callbacks.push([name,f])}})
assert.deepEqual(callbacks.map(([name])=>name),graphOnly?["context"]:["context","context"])
for(const [agent,text,active] of [
  ["build","Проверь зависимости и ревью",true],
  ["plan","Fix a regression in billing.py",true],
  ["build","@jwu-orchestrator",true],
  ["build","@jwu-close-job",true],
  ["build","@jwu-review-pr",true],
  ["build","@jwu-todo",false],
  ["build","@jwu-track-time",false],
  ["build","Привет",false],
  ["reviewer-jwu-sample","review code",false],
]){
  const event={agent,system:[],messages:[{role:"user",content:[{type:"text",text}]}]}
  for(const [,callback] of callbacks)await callback(event)
  assert.equal(event.system.length,active?callbacks.length:0)
  if(active){
    if(!graphOnly) assert.match(event.system[0].text,/PONYTAIL MODE ACTIVE — level: full/)
    const hint=event.system.at(-1).text
    assert.match(hint,/search.*tools\.jwu\.jwu_resolve_workspace.*tools\.jwu\.jwu_graph/)
    assert.match(hint,/явно задан другой namespace/)
    assert.doesNotMatch(hint,/jwulive|до glob\/grep/)
    if(text==="@jwu-close-job") assert.match(hint,/mode:'status'/)
    else assert.match(hint,/grep и read без графа/)
    if(text==="@jwu-review-pr") assert.match(hint,/callers.*expected_head/)
  }
}
console.log(graphOnly?"PASS graph guidance":"PASS upstream full, graph guidance, no command/skill/compaction hooks, non-code and reviewer excluded")
