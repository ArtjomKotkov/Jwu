import assert from "node:assert/strict"
import adapter from "./index.js"
const callbacks=[]
await adapter.setup({session:{hook:async (name,f)=>callbacks.push([name,f])}})
assert.deepEqual(callbacks.map(([name])=>name),["context","context"])
for(const [agent,text,active] of [
  ["build","Проверь зависимости и ревью",true],
  ["plan","Fix a regression in billing.py",true],
  ["build","@jwu-todo",false],
  ["build","@jwu-track-time",false],
  ["build","Привет",false],
  ["reviewer-jwu-sample","review code",false],
]){
  const event={agent,system:[],messages:[{role:"user",content:[{type:"text",text}]}]}
  for(const [,callback] of callbacks)await callback(event)
  assert.equal(event.system.length,active?2:0)
  if(active){
    assert.match(event.system[0].text,/PONYTAIL MODE ACTIVE — level: full/)
    assert.match(event.system[1].text,/jwulive\.jwu_graph/)
  }
}
console.log("PASS upstream full, graph guidance, no command/skill/compaction hooks, non-code and reviewer excluded")
