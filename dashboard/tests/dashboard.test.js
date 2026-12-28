import test from 'node:test'
import assert from 'node:assert/strict'
import {demo} from '../src/demo.js'
import {indexPanel, progress} from '../src/indexing.js'
import {readRoute} from '../src/routes.js'
import {preview} from '../scripts/preview.js'
import {inventory} from '../src/operations.js'
import {resolvePolicy} from '../src/planning.js'

test('Storage totals include protected copies but cleanup never selects them',()=>{
  const rows=inventory(demo.spaces,String,demo.taskId)
  const total=list=>list.reduce((n,r)=>n+r.size,0)
  assert.equal(total(rows),94)
  assert.equal(total(rows.filter(r=>r.clean)),23)
  assert.equal(rows.some(r=>r.clean&&r.type<2),false)
  demo.spaces.forEach((space,w)=>assert.equal(total(rows.filter(r=>r.w===w)),space[6]))
})
test('Main protection and explicit values win over inherited demo policies',()=>{
  const common={name:'common',values:{1:0}},repo={name:'repo',values:{1:2}}
  assert.equal(resolvePolicy([repo,common],1,'main').level,0)
  assert.equal(resolvePolicy([repo,common],1,'feature').level,2)
  assert.equal(resolvePolicy([common],1,'feature').level,0)
})

test('Only a unique chat binding selects a workspace',()=>{
  const route=(hash,ws=demo.workspaces)=>readRoute(hash,ws)
  assert.deepEqual(route('#chat/orbit'),{page:'overview',workspace:1,item:0})
  assert.equal(route('#chat/unknown').page,'home')
  assert.equal(route('#chat/atlas',[{id:'atlas'},{id:'atlas'}]).page,'home')
  for(const bad of ['#job/5/1','#task/0/8','#plan/1/7','#constructor','#tasks/undefined'])
    assert.equal(route(bad).page,'home')
})
test('Index uses file totals, no misleading progress for missing data',()=>{
  const [atlas,orbit,studio]=demo.workspaces
  assert.deepEqual(progress(atlas.index.folders),{files:2024,total:2200,percent:92})
  assert.equal(progress(orbit.index.folders),null)
  assert.equal(progress(studio.index.folders),null)
  assert.match(indexPanel(orbit.index),/SSH/)
  assert.match(indexPanel(studio.index),/Нет индекса/)
  assert.doesNotMatch(indexPanel({...atlas.index,state:'forbidden'}),/api|progress/)
  assert.match(indexPanel({state:'offline'}),/Нет связи/)
  assert.match(indexPanel({state:'error',folders:[{name:'<img>',message:'<br>'}]}),/&lt;img&gt;/)
})
test('Preview exposes only frontend assets below the mount path',async t=>{
  const {server,url}=await preview()
  t.after(()=>server.close())
  for(const name of ['','app.js','theme.css'])assert.equal((await fetch(url+name)).status,200)
  for(const name of ['../package.json','../scripts/preview.js','demo.js/extra'])
    assert.equal((await fetch(url+name)).status,404)
})
