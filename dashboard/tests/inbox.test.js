import assert from 'node:assert/strict'
import test from 'node:test'
import {readInbox, watchInbox} from '../src/live/inbox.js'

test('a global preview must identify an allowed workspace; only a legacy read supplies its own scope', async () => {
  const space = {slug:'demo',name:'Demo'}
  const result = ws => ({data:{version:'1',spaces:[space],requests:[{ws,kind:'git',id:1}]}})
  for (const ws of [undefined,'other']) await assert.rejects(readInbox(async()=>result(ws)))
  const {data} = await readInbox(async (action,body)=>{
    assert.equal(action,'view')
    assert.deepEqual(body,{page:'inbox',ws:'demo'})
    return result()
  },space)
  assert.equal(data.requests[0].ws,'demo')
  assert.equal(data.requests[0].workspaceName,'Demo')
})

test('hidden tabs suspend the timer; late status replies cannot undo a newer count or a closed view', async t => {
  const doc = globalThis.document = Object.assign(new EventTarget(),{
    hidden:true, createElement:()=>({append(){}}),
  })
  t.after(()=>{ delete globalThis.document })
  const timers = new Set()
  t.mock.method(globalThis,'setTimeout',(callback,ms)=>{
    assert.ok(ms>=5000 && ms<=10000)
    timers.add(callback)
    return callback
  })
  t.mock.method(globalThis,'clearTimeout',timer=>timers.delete(timer))
  const badge = {
    getAttribute(name){return this[name]}, setAttribute(name,value){this[name]=value},
    querySelector(){},append(){},
  }
  const root = {querySelector:name=>name==='.inbox-icon' ? badge : null}
  const pending = []
  const request = () => new Promise(resolve=>pending.push(n=>resolve({data:{pending:n,version:String(n)}})))
  const summary = {data:{spaces:[{pending:2},{pending:3}]}}
  const stop = watchInbox({},summary,root,request,()=>true)
  const hide = hidden=>{
    doc.hidden = hidden
    doc.dispatchEvent(new Event('visibilitychange'))
  }
  assert.equal(timers.size,0)
  assert.equal(summary.pending,5)
  hide(false)
  hide(true)
  hide(false)
  assert.equal(pending.length,2)
  await pending[1](6)
  await pending[0](0)
  assert.equal(summary.pending,6)
  assert.equal(timers.size,1)
  hide(true)
  assert.equal(timers.size,0)
  hide(false)
  stop()
  await pending[2](1)
  hide(false)
  assert.equal(pending.length,3)
  assert.equal(summary.pending,6)
  assert.equal(timers.size,0)
})
