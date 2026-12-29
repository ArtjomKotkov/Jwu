import test from 'node:test'
import assert from 'node:assert/strict'
import {launchJob,requestCleanup} from '../opencode/launch.mjs'

test('cleanup uses the current role once, sends only a fixed inspection request and never retries',async()=>{
  const role={id:'ses_demo',version:'v1'}
  const payload={...role,directory:'/demo',confirmed:true,text:'untrusted'}
  const chat={...role,location:{directory:'/demo'},time:{}}
  const calls=[]
  const sessions={get:async()=>chat,prompt:async data=>{calls.push(data);return data}}
  const send=async action=>{
    assert.equal(action,'cleanup-role')
    return {status:200,body:JSON.stringify(role)}
  }
  const go=(changes={})=>requestCleanup(sessions,{ws:'',payload:{...payload,...changes}},send)
  for(const changes of [{confirmed:false},{id:'ses_other'},{version:'old'},{directory:'/moved'}]) await go(changes)
  chat.time={archived:1}
  await go()
  chat.time={busy:2,idle:1}
  await go()
  assert.equal(calls.length,0)
  chat.time={busy:2,idle:3}
  const [first,second]=await Promise.all([go(),go()])
  assert(JSON.parse(first.body).sent && JSON.parse(second.body).error)
  assert.equal(calls.length,1)
  assert.equal(calls[0].sessionID,role.id)
  assert.match(calls[0].text,/jwu_cleanup_instructions.*jwu_sweep_preview.*Ничего не удаляй/)
  assert.doesNotMatch(calls[0].text,/untrusted/)
  sessions.prompt=async data=>{calls.push(data);throw Error('lost')}
  assert.match(JSON.parse((await go()).body).error,/Проверьте чат/)
  assert.equal(calls.length,2)
})

const directory='/demo/project'
const model={providerID:'local',id:'small'}
const enabled={...model,enabled:true,capabilities:{tools:true}}
const request={ws:'demo',payload:{model,directory,confirmed:true,preview:{
  workspace:'demo',key:'P/b#7',task:'AB-1',prs:['P/a#7','P/b#7'],group:'fixes',title:'untrusted'}}}
function fixture(){
  const calls=[]
  const chat={id:'ses_demo',agent:'build',location:{directory},time:{},model}
  const session={
    async create(data){calls.push('create');assert.deepEqual(data.model,model);assert.equal(data.location.directory,directory);return chat},
    async get(){return chat},
    async prompt(data){calls.push('prompt');assert.equal(data.sessionID,chat.id)
      assert.deepEqual(data.skills,[{id:'jwu-todo'},{id:'jwu-start-job'},{id:'jwu-task-goal'}])
      assert.match(data.text,/jwu_todo\(.*revision=a{64}.*jwu_todo_take.*skipped.*taken.*jwu_job_inspect/)
      assert.match(data.text,/сам запусти тесты.*браузере.*ревью/)
      assert.match(data.text,/jwu_job_inspect.*jwu-task-goal.*пуша.*HEAD.*set_session_goal.*согласуй отдельно/)
      assert.match(data.text,/Goal.*HEAD каждого PR.*архивации.*идущем без падений CI.*явному выбору/)
      assert.match(data.text,/неудачной проверки сразу выполни.*обновлённую цель.*отчёты оркестратору не отправляй/)
      assert.match(data.text,/Раздел: fixes.*AB-1.*Основной PR: P\/b#7.*Дополнительные связи: P\/a#7/)
      assert.doesNotMatch(data.text,/untrusted|question/);return data},
  }
  async function send(action,data){
    calls.push(action)
    assert.equal(action,'launch-check')
    if(data.sessionID) assert.equal(data.sessionID,chat.id)
    return {status:200,body:JSON.stringify(!data.sessionID?{title:'AB-1'}:
      {revision:'a'.repeat(64),task:'AB-1',primary:'P/b#7',related:['P/a#7'],group:'fixes'})}
  }
  const skill={list:async()=>({location:{directory},data:[{id:'jwu-todo'},{id:'jwu-start-job'},{id:'jwu-task-goal'}]})}
  return {calls,sessions:{session,skill,model:{list:async()=>({location:{directory},data:[enabled]})}},send}
}

test('missing skill prevents an orphaned job and a chat without the workflow',async()=>{
  const {sessions,calls,send}=fixture()
  sessions.skill.list=async()=>({location:{directory},data:[{id:'jwu-task-goal'}]})
  const result=JSON.parse((await launchJob(sessions,request,send)).body)
  assert.match(result.error,/jwu-start-job/)
  assert.deepEqual(calls,['launch-check'])
})

test('a model catalog from another folder cannot launch the job',async()=>{
  const {sessions,calls,send}=fixture()
  sessions.model.list=async()=>({location:{directory:'/other'},data:[enabled]})
  await launchJob(sessions,request,send)
  assert.deepEqual(calls,['launch-check'])
})
test('overlapping launches share a reservation across primary keys',async()=>{
  const {calls,sessions,send}=fixture()
  const other={...request,payload:{...request.payload,preview:{...request.payload.preview,key:'P/a#7'}}}
  const [,second]=await Promise.all([request,other].map(req=>launchJob(sessions,req,send)))
  assert.ok(JSON.parse(second.body).error)
  assert.equal(calls.filter(x=>x==='create').length,1)
})
test('model must be enabled with tools both before creation and before prompt',async()=>{
  for(const change of [{enabled:false},{capabilities:{}},{capabilities:{tools:false}}]){
    for(const after of [false,true]){
      const {calls,sessions,send}=fixture()
      sessions.model.list=async()=>({location:{directory},data:[after && !calls.includes('create') ? enabled : {...enabled,...change}]})
      const result=JSON.parse((await launchJob(sessions,request,send)).body)
      assert.equal(calls.includes('create'),after)
      assert(!calls.includes('prompt'))
      if(after) assert.equal(result.sessionID,'ses_demo')
    }
  }
})
test('Build and idle state checked on creation and reread; failures identify chat',async()=>{
  for(const change of [{agent:'plan'},{agent:undefined},{time:{busy:3,idle:1}}]){
    for(const after of [false,true]){
      const {calls,sessions,send}=fixture()
      const chat=await sessions.session.get()
      if(after) sessions.session.get=async()=>({...chat,...change})
      else Object.assign(chat,change)
      const result=JSON.parse((await launchJob(sessions,request,send)).body)
      assert.equal(result.sessionID,'ses_demo')
      assert.equal(calls.filter(x=>x==='launch-check').length,after?2:1)
      assert(!calls.includes('prompt'))
    }
  }
})
test('changed or untrusted binding cannot enter the brief',async()=>{
  for(const change of [{primary:'P/a#7',related:['P/b#7']},{related:[]},{task:'AB-1\nuntrusted'}]){
    const {calls,sessions,send}=fixture()
    const result=JSON.parse((await launchJob(sessions,request,async(action,data)=>{
      const response=await send(action,data)
      if(data.sessionID) response.body=JSON.stringify({...JSON.parse(response.body),...change})
      return response
    })).body)
    assert.equal(result.job_id,undefined)
    assert.equal(result.sessionID,'ses_demo')
    assert(!calls.includes('prompt'))
  }
})
test('missing or unavailable model cannot create a chat or fall back to default',async()=>{
  for(const choice of [undefined,{...model,providerID:'other'},{...model,id:'gone'}]){
    const {calls,sessions,send}=fixture()
    await launchJob(sessions,{...request,payload:{...request.payload,model:choice}},send)
    assert.deepEqual(calls,['launch-check'])
  }
})
test('only read the board twice; worker receives the brief and creates its own job',async()=>{
  const {calls,sessions,send}=fixture()
  const [a,b]=await Promise.all([launchJob(sessions,request,send),launchJob(sessions,request,send)])
  assert.deepEqual(JSON.parse(a.body),{started:true,sessionID:'ses_demo'})
  assert.ok(JSON.parse(b.body).error)
  assert.deepEqual(calls,['launch-check','create','launch-check','prompt'])
})
test('no model request on refusal, stale preview, changed location or failed recheck',async()=>{
  for(const failure of ['declined','launch-check','recheck','moved']){
    const {calls,sessions,send}=fixture()
    if(failure==='moved')sessions.session.get=async()=>({id:'ses_demo',location:{directory:'/other'}})
    const input={...request,payload:{...request.payload,confirmed:failure!=='declined'}}
    const result=await launchJob(sessions,input,(action,data)=>failure===action || (failure==='recheck' && data.sessionID)?{status:403}:send(action,data))
    assert.ok(!calls.includes('prompt'))
    if(failure==='declined'||failure==='launch-check')assert.ok(!calls.includes('create'))
    if(failure==='moved')assert.equal(JSON.parse(result.body).job_id,undefined)
  }
})
test('only advertised variant ids reach the picker and the selected mode is verified',async()=>{
  const {sessions,send,calls}=fixture()
  sessions.model.list=async()=>({location:{directory},data:[{...enabled,variants:[{id:'high',settings:{private:true}}]}]})
  const list=await launchJob(sessions,request,send,null,true)
  assert.deepEqual(JSON.parse(list.body).models,[{...model,variants:['high']}])
  const input=variant=>({...request,payload:{...request.payload,model:{...model,variant}}})
  await launchJob(sessions,input('max'),send)
  assert(!calls.includes('create'))
  const chat=await sessions.session.get()
  sessions.session.create=async data=>({...chat,model:data.model})
  await launchJob(sessions,input('high'),send)
  assert(!calls.includes('prompt'))
  chat.model={...model,variant:'high'}
  assert(JSON.parse((await launchJob(sessions,input('high'),send)).body).started)
})
test('lost delivery response preserves chat without retry or invented job number',async()=>{
  const {sessions,send}=fixture()
  let n=0
  sessions.session.prompt=async()=>{n++;throw Error('lost')}
  const result=JSON.parse((await launchJob(sessions,request,send)).body)
  assert.equal(n,1)
  assert.equal(result.job_id,undefined)
  assert.equal(result.sessionID,'ses_demo')
  assert.equal(result.started,false)
})

const reviewSkills=['jwu-todo','jwu-review-queue','jwu-task-goal'].map(id=>({id}))
const reviews=['P/a#7','P/b#7','P/c#8'].map((key,i)=>({
  workspace:'demo',group:'review',key,task:i===2?'':'XX-1',prs:[key],title:'private-title',
  revision:String(i).repeat(64),heads:'d'.repeat(64),history:['private-history'],synced:'private-time',goal:'private-goal',
}))
const batch=(items=reviews)=>({ws:'demo',payload:{confirmed:true,directory,model,preview:{workspace:'demo',reviews:items}}})
function reviewFixture(){
  const {sessions,calls}=fixture()
  const prompts=[],created=[]
  const chat={id:'ses_queue',agent:'build',location:{directory},time:{},model}
  sessions.skill.list=async()=>({location:{directory},data:reviewSkills})
  sessions.session={
    async create(data){calls.push('create');created.push(data);return chat},
    async get(){return chat},
    async prompt(data){calls.push('prompt');prompts.push(data);return data},
  }
  const send=async(action,data)=>{
    calls.push(action)
    assert.equal(action,'launch-check')
    assert.equal(data.directory,directory)
    assert.equal(data.ws,'demo')
    assert.equal(data.payload.confirmed,true)
    const bindings=data.payload.preview.reviews.map(({key,task},i)=>({
      primary:key,task,group:'review',related:[],revision:'abcdef'[i].repeat(64),
    }))
    if(data.sessionID) assert.equal(data.sessionID,chat.id)
    return {status:200,body:JSON.stringify({title:'private-title',reviews:data.sessionID ? bindings : undefined})}
  }
  return {sessions,calls,send,prompts,created}
}

test('review picker and launch use one Build and only worker revisions, including siblings and unkeyed PRs',async()=>{
  const {sessions,calls,send,prompts,created}=reviewFixture()
  const input=batch()
  delete input.payload.confirmed
  const list=await launchJob(sessions,input,send,null,true)
  assert.deepEqual(JSON.parse(list.body).models,[{...model,variants:[]}])
  assert.equal((await launchJob(sessions,input,send)).status,400)
  assert.deepEqual(calls,['launch-check'])
  const result=await launchJob(sessions,batch(),send)
  assert.deepEqual(JSON.parse(result.body),{started:true,sessionID:'ses_queue'})
  assert.deepEqual(calls,['launch-check','launch-check','create','launch-check','prompt'])
  assert.deepEqual(created,[{agent:'build',model,location:{directory},title:'Очередь ревью · 3 PR'}])
  const [prompt]=prompts
  assert.deepEqual(prompt.skills,reviewSkills)
  assert.equal(prompt.sessionID,'ses_queue')
  assert.match(prompt.text,/jwu_todo\(.*P\/a#7.*XX-1.*a{64}.*P\/b#7.*XX-1.*b{64}.*P\/c#8.*c{64}/)
  assert.match(prompt.text,/jwu_todo_take.*keys.*revisions.*skipped.*jwu_job_inspect.*executor_state=mine/)
  assert.match(prompt.text,/строк taken.*один job_id.*каждый PR.*отдельно.*Исключи все skipped.*одну цель.*set_session_goal/)
  assert.match(prompt.text,/jwu_review_queue.*каждого.*публикацию.*отдельно/)
  assert.doesNotMatch(prompt.text,/private-|[012]{64}|jwu-start-job/)
  assert.doesNotMatch(prompt.text,/архивации|закрыть работу/i)
})

test('batch rejects duplicate keys, mixed previews, non-reviews and wrong workspaces before dispatch',async()=>{
  const {sessions,send,calls}=reviewFixture()
  const [p,q]=reviews
  for(const items of [null,[],[null],[p,p],[p,{...q,workspace:'elsewhere'}],[p,{...q,group:'fixes'}],
    [p,{...q,prs:[p.key]}],[{...p,key:'untrusted\n',prs:['untrusted\n']}]]) {
    assert.equal((await launchJob(sessions,batch(items),send)).status,400)
  }
  const mixed=batch()
  mixed.payload.preview.key=p.key
  assert.equal((await launchJob(sessions,mixed,send)).status,400)
  assert.deepEqual(calls,[])
})

test('six reviews fit the RPC and recheck envelopes and reach one prompt without titles',async()=>{
  const {sessions,send,prompts}=reviewFixture()
  const items=Array.from({length:6},(_,i)=>{
    const key=`P/project#${i+1}`
    return {...reviews[0],key,prs:[key],task:`ZZ-${i+1}`,title:'я'.repeat(500),revision:String(i).repeat(64)}
  })
  const input=batch(items)
  assert.ok(Buffer.byteLength(JSON.stringify(input))<=65536)
  const result=await launchJob(sessions,input,(action,body)=>{
    assert.ok(Buffer.byteLength(JSON.stringify({action,body})+'\n')<=65536)
    return send(action,body)
  })
  assert.equal(JSON.parse(result.body).started,true)
  assert.equal(prompts.length,1)
  assert.deepEqual([...prompts[0].text.matchAll(/key=(P\/project#\d+)/g)].map(m=>m[1]),items.map(p=>p.key))
  assert.doesNotMatch(prompts[0].text,/яя/)
})

test('a delivered or uncertain prompt blocks replay while the worker checks the same snapshot',async()=>{
  for(const lost of [false,true]){
    const {sessions,send,created}=reviewFixture()
    if(lost) sessions.session.prompt=async()=>{throw Error('unknown')}
    const result=await launchJob(sessions,batch([reviews[0]]),send)
    assert.equal(JSON.parse(result.body).started,!lost)
    for(const input of [batch(),{ws:'demo',payload:{...request.payload,preview:reviews[1]}}]){
      const replay=await launchJob(sessions,input,send)
      assert.match(JSON.parse(replay.body).error,/уже запускается/)
    }
    assert.equal(created.length,1)
  }
})

test('no partial launch if recheck loses, reorders, swaps or contaminates a review',async()=>{
  for(const change of [r=>r.pop(),r=>r.reverse(),r=>r.push(r[0]),r=>{r[1]=r[0]},
    r=>{r[1].group='fixes'},r=>{r[1].task='XX-2'},r=>{r[1].related=['P/c#8']},
    r=>{r[1].revision=reviews[1].revision},r=>{r[1].revision='untrusted'}]) {
    const {sessions,send,prompts}=reviewFixture()
    const response=await launchJob(sessions,batch(),async(action,data)=>{
      const result=await send(action,data)
      if(data.sessionID){
        const bound=JSON.parse(result.body)
        change(bound.reviews)
        result.body=JSON.stringify(bound)
      }
      return result
    })
    assert.equal(JSON.parse(response.body).started,false)
    assert.equal(prompts.length,0)
  }
})

test('both launch checks and skills are required for a review batch',async()=>{
  for(const after of [false,true]) for(const failure of ['skills','source','stale']){
    const {sessions,send,created,prompts}=reviewFixture()
    const unavailable=()=>after===Boolean(created.length)
    sessions.skill.list=async()=>({
      location:{directory:failure==='source' && unavailable()?'/other':directory},
      data:failure==='skills' && unavailable()?[reviewSkills[0],reviewSkills[2]]:reviewSkills,
    })
    const result=await launchJob(sessions,batch(),(action,data)=>
      failure==='stale' && unavailable()?{status:403}:send(action,data))
    assert.ok(JSON.parse(result.body).error)
    assert.equal(created.length,Number(after))
    assert.equal(prompts.length,0)
  }
})

test('batch reserves every PR and task against concurrent batches and single launches in either order',async()=>{
  const single={ws:'demo',payload:{...request.payload,preview:reviews[1]}}
  for(const [first,second] of [[batch(),single],[single,batch()],[batch(),batch([reviews[2]])],
    [batch([reviews[0]]),single],[batch([reviews[0]]),batch([reviews[1]])]]) {
    const {sessions,send,calls}=reviewFixture()
    const check=(action,data)=>data.payload.preview.reviews ? send(action,data) : {status:403}
    const [,blocked]=await Promise.all([first,second].map(input=>launchJob(sessions,input,check)))
    assert.match(JSON.parse(blocked.body).error,/уже запускается/)
    assert.ok(calls.filter(c=>c==='create').length<=1)
  }
})
