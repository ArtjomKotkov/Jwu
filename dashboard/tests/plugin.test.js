import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {runInNewContext} from 'node:vm'

const read = file => readFileSync(new URL(`../opencode/${file}`, import.meta.url), 'utf8')
const entry = read('init.js')
const endpoint = 'http://127.0.0.1:4173/dashboard/'

function host(url = endpoint, server = '') {
  function signal() {
    let handler
    return {Connect(fn) { handler = fn }, fire(...args) { return handler(...args) }}
  }
  const source = {id: 'ses_a', directory: '/demo/project', serverId: 'local'}
  const target = {...source, id: 'ses_b'}
  const page = {status: 'ready', url}
  const events = []
  const services = {
    Dialog:{ConfirmAsync:async()=>true},
    Sessions: {Routed: () => source, Get: id => id === target.id ? target : null,
      Changed: signal(), RoutedChanged: signal()},
    Layout: {OpenPanel: id => events.push(id)},
    Tabs: {Open: spec => events.push({...spec})},
    Theme: {Changed: signal(), IsDark: () => true},
    Embeds: {
      Available: () => true, Changed: signal(), Message: signal(), State: () => page,
      async CreateAsync(opts) { events.push(opts.url); return 'private' },
      Close: id => events.push(`closed:${id}`),
      InsertCss: (_, css) => { events.push(css); return 'style' },
      RemoveCss: () => {},
      PostMessage: (_, data) => events.push({...data}),
    },
  }
  const ui = {button: props => props, text: text => ({text}), col: (_, rows) => rows, row:(_,rows)=>rows,
    badge:props=>props,embed: props => props,progressBar:props=>props}
  const module = {}
  runInNewContext(entry.replace("const dashboard = ''", () => `const dashboard = ${JSON.stringify(url)}`)
    .replace("const rpcServer = 'routed'", () => `const rpcServer = ${JSON.stringify(server)}`),
    {module, setTimeout:fn=>setTimeout(fn,1000).unref(),clearTimeout, require: name => ({'@opencode/plugin': {defineWindow: fn => fn}, '@opencode/ui': ui,'./panel.js':'<html>'})[name]})
  const ctx = {
    GetService: key => services[key], CreateSignal: () => ({Fire() {}, Version: () => 1}),
    AddPanel(panel) { this.panel = panel }, AddSlot(slot) { this.slot = slot },
  }
  module.exports(ctx)
  const props = {sessionId: source.id, directory: source.directory}
  const view = {Handler: fn => fn, Memo: (_, __, fn) => fn()}
  const render = () => ctx.panel.render(view, props)
  const button = text => render().find?.(row => row.text === text)?.onPress
  return {ctx, services, props, view, source, target, events, page, render, button}
}

test('server and GUI package, one launcher and no connection on render', () => {
  assert.deepEqual(JSON.parse(read('package.json')).exports, {'.':'./bridge.mjs','./gui-experimental': './plugin.toml'})
  assert.match(read('plugin.toml'), /^capabilities = \["embeds", "server-rpc"\]$/m)
  assert.doesNotMatch(entry, /EvalAsync|CaptureAsync|Clipboard|ctx\.options|RequestAsync|console\./)
  const h = host()
  assert.equal(h.ctx.slot, undefined)
  assert.equal(h.ctx.panel.launcher, true)
  assert.equal(h.ctx.panel.title, 'Jwu')
  h.render()
  assert.deepEqual(h.events, [])
  h.props.directory = '/another'
  assert.match(h.render().text, /каталог/)
  h.services.Embeds.Available = () => false
  assert.match(h.render().text, /веб-версию/)
})

test('RPC mode pins server and private document and drops late replies',async()=>{
  const h=host('about:srcdoc','mini')
  assert.match(h.render().text,/сервере/)
  h.source.serverId='mini'
  let calls=0
  h.services.Server={async RpcAsync(id,method,input,opts){
    calls++
    assert.equal(id,'jwu-dashboard')
    assert.equal(method,'request')
    assert.equal(opts.server,'mini')
    assert.equal(opts.directory,h.props.directory)
    assert.equal(input.action,'view')
    assert.equal('key' in input,false)
    return {ok:true,json:{output:{status:200,body:'{}'}}}
  }}
  await h.ctx.panel.onFocus(h.props)
  const ask=()=>h.services.Embeds.Message.fire('private',{type:'jwu.request',id:1,action:'view',
    body:JSON.stringify({page:'home',directory:h.source.directory})})
  await ask()
  const {received,sent,...reply}=h.events.at(-1)
  assert.ok(Number.isSafeInteger(received) && sent>=received)
  assert.deepEqual(reply,{type:'jwu.response',id:1,status:200,body:'{}'})
  const pending=ask()
  h.source.id='other'
  h.services.Sessions.RoutedChanged.fire()
  await pending
  assert.equal(h.events.at(-1),'closed:private')
  assert.equal(calls,2)
})

test('launch and catalog use only a folder returned by this board on the routed server',async()=>{
  const h=host('about:srcdoc','routed')
  const calls=[]
  h.services.Server={async RpcAsync(id,method,input,opts){
    calls.push([input.action,opts.directory])
    return {ok:true,json:{output:{status:200,body:JSON.stringify({data:{launchPaths:['/repo']}})}}}
  }}
  await h.ctx.panel.onFocus(h.props)
  const ask=(action,ws='work',directory='/repo')=>h.services.Embeds.Message.fire('private',
    {type:'jwu.request',id:1,action,body:JSON.stringify({page:'tasks',ws,payload:{directory}})})
  await ask('launch')
  await ask('view')
  await ask('launch','other')
  await ask('launch-models','work','/other')
  await ask('launch-models')
  await ask('launch')
  assert.deepEqual(calls.filter(([a])=>a!=='view'),[['launch-models','/repo'],['launch','/repo']])
})

test('route change before RoutedChanged shows recovery instead of an empty tab',async()=>{
  const h=host('about:srcdoc','routed')
  await h.ctx.panel.onFocus(h.props)
  h.source.id=h.props.sessionId='ses_next'
  assert.equal(h.render()[0][1].text,'Восстановить')
})

test('focus automatically reads home before the embedded engine is ready',async()=>{
  const h=host('about:srcdoc','routed')
  const calls=[]
  h.services.Server={async RpcAsync(id,method,{body}){
    calls.push(JSON.parse(body).page)
    return {ok:true,json:{output:{status:200,body:JSON.stringify({data:{spaces:[{name:'Atlas',slug:'work'}]}})}}}
  }}
  assert.equal(h.button('Открыть Dashboard'),undefined)
  const opening=h.ctx.panel.onFocus(h.props)
  assert.ok(h.render().flat(6).some(x=>x?.text?.includes('Запуск браузера')))
  await opening
  assert.deepEqual(calls,['home'])
  assert.equal(h.render().flat(6).some(x=>x?.text==='Atlas' || x?.text==='Полный вид'),false)
  assert.equal(h.render().at(-1).grow,1)
  assert.equal(h.render().length,1)
  assert.equal(h.render().at(-1).embed,'private')
  await h.services.Embeds.Message.fire('private',{type:'jwu.visible'})
  assert.equal(h.render().length,1)
  assert.equal(h.render()[0].embed,'private')
  assert.match(h.events.at(-1).text,/Открытие: .*ответ Jwu: .*страница готова/)
})

test('only an owner-pinned canonical endpoint can be opened', () => {
  for (const url of ['', 'http://localhost:4173/dashboard/', 'http://10.0.0.1:123/dashboard/',
    'http://127.0.0.1:65536/dashboard/', 'http://127.0.0.1:0/dashboard/', 'https://u:p@host.test/dashboard/',
    'https://host.test/../dashboard/', 'https://host.test\\@other.test/dashboard/', endpoint + '?token=x',
    endpoint + '#chat/demo', endpoint + '\n']) assert.match(host(url).render().text, /адрес/, url)
  assert.ok(host('https://gateway.example.test:8443/dashboard/').button('Открыть Dashboard'))
})

test('context, theme, and redirect handling stay bound to the private surface', async () => {
  const h = host()
  await h.button('Открыть Dashboard')()
  assert.equal(h.events[0], endpoint)
  assert.equal(h.render().at(-1).embed, 'private')
  assert.deepEqual(h.events.at(-1), {type: 'jwu.context', theme: 'dark', directory: '/demo/project'})
  h.services.Theme.IsDark = () => false
  h.services.Theme.Changed.fire()
  assert.equal(h.events.at(-1).theme, 'light')
  h.page.url = endpoint + '#jobs/1'
  h.services.Embeds.Changed.fire('private')
  h.page.url = 'https://other.test/dashboard/'
  h.services.Embeds.Changed.fire('private')
  assert.equal(h.events.at(-1), 'closed:private')
})

test('provider links use the system browser only while the panel is still routed', async () => {
  const h=host()
  await h.button('Открыть Dashboard')()
  const url='https://git.example/projects/P/repos/demo/pull-requests/3'
  const send=(url,id='private')=>h.services.Embeds.Message.fire(id,{type:'jwu.openLink',url})
  await send(url)
  assert.deepEqual(h.events.at(-1),{type:'jwu.linkUnavailable',url})
  const opened=[]
  h.services.System={OpenExternal:url=>opened.push(url)}
  await send(url,'other')
  await send('javascript:alert(1)')
  await send('https://user:password@host/path')
  await send(url)
  h.source.directory='/other'
  await send(url)
  assert.deepEqual(opened,[url])
})

test('navigation requires a native click and rechecks server and directory', async () => {
  const h = host()
  await h.button('Открыть Dashboard')()
  const ask = (id = 'private') => h.services.Embeds.Message.fire(id, {type: 'jwu.openSession', sessionId: 'ses_b'})
  ask('other')
  assert.equal(h.button('Перейти'), undefined)
  h.target.serverId = 'remote'
  ask()
  assert.equal(h.button('Перейти'), undefined)
  h.target.serverId = 'local'
  h.services.Dialog.ConfirmAsync=async spec=>{
    assert.equal(spec.confirmLabel,'Перейти')
    assert.equal(spec.cancelLabel,'Отмена')
    assert.equal(h.render().length,1)
    h.target.directory='/other'
    return true
  }
  await ask()
  assert.equal(h.events.some(event => event.sessionId), false)
  h.target.directory = h.source.directory
  h.services.Dialog.ConfirmAsync=async()=>false
  await ask()
  assert.ok(!h.events.some(event=>event?.focus))
  h.services.Dialog.ConfirmAsync=async()=>true
  await ask()
  assert.deepEqual(h.events.at(-1), {server: 'local', sessionId: 'ses_b', focus: true})
})

test('card settings persist in plugin storage by server and workspace',async()=>{
  const h=host('about:srcdoc','routed')
  h.services.Server={async RpcAsync(){return {ok:true,json:{output:{status:200,body:'{}'}}}}}
  const files=new Map()
  h.services.App={ReadDataFileAsync:async k=>files.get(k),WriteDataFileAsync:async(k,v)=>{files.set(k,v);return {ok:true}}}
  await h.ctx.panel.onFocus(h.props)
  const save=values=>h.services.Embeds.Message.fire('private',{type:'jwu.cardSettings',ws:'demo.dev',values})
  const values={avatars:false,order:['title','prs'],recentModels:['local/small'],favoriteModels:['demo/large']}
  await save(values)
  await save({recentModels:['bad\nname']})
  await save({secret:'not a display option'})
  h.ctx.panel.onClose(h.props)
  await h.ctx.panel.onFocus(h.props)
  assert.deepEqual(JSON.parse(JSON.stringify(h.events.at(-1).settings)),{'demo.dev':values})
  assert.equal(files.size,1)
})

test('job chat lookup runs on demand, checks assignment again and handles a missing session',async()=>{
  const h=host('about:srcdoc','routed')
  const target={...h.target,directory:'/demo/other'}
  let calls=0,assigned=true
  h.services.Sessions.List=()=>[target,{...target,id:'ses_d',serverId:'elsewhere'}]
  h.services.Sessions.Get=id=>id===target.id?target:null
  h.services.Server={async RpcAsync(id,method,{body}){
    const req=JSON.parse(body)
    if(req.page==='job-chat') {
      calls++
      if(calls===2) assigned=false
      assert.equal(req.candidates.length,1)
      assert.equal(req.ws,'work')
    }
    return {ok:true,json:{output:{status:200,body:JSON.stringify({data:{chat:assigned?target.id:null}})}}}
  }}
  await h.ctx.panel.onFocus(h.props)
  assert.equal(calls,0)
  const ask=()=>h.services.Embeds.Message.fire('private',{type:'jwu.openJobChat',item:'17',ws:'work'})
  h.services.Dialog.ConfirmAsync=async()=>assert.fail('assignment already checked on click')
  await ask()
  assert.equal(h.events.at(-1).type,'jwu.chatUnavailable')
  assert.equal(calls,2)
  h.services.Sessions.List=()=>[]
  await ask()
  assert.equal(h.events.at(-1).type,'jwu.chatUnavailable')
  assert.ok(!h.events.some(e=>e?.focus))
  h.services.Sessions.List=()=>[target]
  assigned=true
  await ask()
  assert.equal(h.events.at(-1).sessionId,target.id)
})

test('board resolves live job titles by binding only and pins navigation to the displayed chat',async()=>{
  const h=host('about:srcdoc','routed')
  const chat={...h.target,title:'Одинаковое имя'}
  const other={...chat,id:'ses_other'}
  const entries=[chat,other,{...chat,id:'ses_old',time:{archived:123}},{...chat,id:'ses_else',serverId:'else'}]
  h.services.Sessions.List=()=>entries
  h.services.Sessions.Get=id=>entries.find(s=>s.id===id)
  let binding=chat.id
  const requests=[]
  h.services.Server={async RpcAsync(id,method,{body}){
    const req=JSON.parse(body)
    if(req.page==='job-chat') requests.push(req)
    return {ok:true,json:{output:{status:200,body:JSON.stringify({data:{chat:binding}})}}}
  }}
  await h.ctx.panel.onFocus(h.props)
  const send=message=>h.services.Embeds.Message.fire('private',message)
  const lookup=()=>send({type:'jwu.boardChats',seq:1,ws:'work',items:['17','17']})
  await lookup()
  assert.equal(requests.length,1)
  assert.deepEqual(requests[0].candidates.map(c=>c.id),[chat.id,other.id])
  const result=h.events.at(-1)
  assert.equal(result.type,'jwu.boardChat')
  assert.equal(result.title,chat.title)
  assert.equal(result.sessionId,chat.id)
  binding=other.id
  await send({type:'jwu.openJobChat',ws:'work',item:'17',sessionId:chat.id})
  assert.equal(h.events.at(-1).type,'jwu.chatUnavailable')
  other.archived=true
  await lookup()
  assert.equal(h.events.filter(e=>e?.type==='jwu.boardChat').length,1)
  assert.ok(!h.events.some(e=>e?.focus))
})

test('role picker only lists eligible root sessions on the current server and never renames',async()=>{
  const h=host('about:srcdoc','routed')
  h.target.title='Any title'
  h.services.Sessions.List=()=>[h.target,{...h.target,id:'ses_other',serverId:'other'},{...h.target,id:'ses_child',parentId:'ses_b'}]
  let batch
  h.services.Server={async RpcAsync(id,method,{body}){
    const req=JSON.parse(body)
    if(req.page==='chat-options')batch=req.candidates
    return {ok:true,json:{output:{status:200,body:JSON.stringify({data:{ids:['ses_b']}})}}}
  }}
  await h.ctx.panel.onFocus(h.props)
  const role=op=>h.services.Embeds.Message.fire('private',{type:'jwu.role',seq:5,op,sessionId:'ses_b',ws:'work',version:'v1'})
  await role('list')
  assert.deepEqual(batch,[{id:'ses_b',directory:'/demo/project'}])
  assert.equal(h.events.at(-1).chats[0].title,'Any title')
  h.target.title='Changed'
  await role('get')
  assert.equal(h.events.at(-1).chats[0].title,'Changed')
  h.services.Dialog.ConfirmAsync=async spec=>{
    assert.equal(spec.body,'Changed')
    assert.equal(h.render().length,1)
    return true
  }
  await role('open')
  assert.equal(h.events.at(-1).sessionId,'ses_b')
})

test('selected RPC tab restores after a chat round trip without another onFocus',async()=>{
  const h=host('about:srcdoc','routed')
  let count=0
  h.services.Server={async RpcAsync(){return {ok:true,json:{output:{status:200,body:'{}'}}}}}
  h.services.Embeds.CreateAsync=async()=>`panel-${++count}`
  const change=async id=>{h.source.id=id;await h.services.Sessions.RoutedChanged.fire()}
  await h.ctx.panel.onFocus(h.props)
  await h.services.Embeds.Message.fire('panel-1',{type:'jwu.position',route:'#tasks/work/',x:310,y:87})
  await change('ses_b')
  assert.equal(h.events.at(-1),'closed:panel-1')
  h.source.serverId='different'
  await change('ses_a')
  assert.equal(count,1)
  h.source.serverId='local'
  await change('ses_a')
  assert.equal(h.render().at(-1).embed,'panel-2')
  assert.deepEqual({...h.events.at(-1).position},{route:'#tasks/work/',x:310,y:87})
  await h.ctx.panel.onFocus(h.props)
  assert.equal(count,2)
  h.ctx.panel.onClose(h.props)
  await change('ses_b')
  await change('ses_a')
  assert.equal(count,2)
})

test('route changes revoke a pending embed', async () => {
  const h = host()
  const opening = h.button('Открыть Dashboard')()
  h.source.id = 'ses_next'
  h.services.Sessions.RoutedChanged.fire()
  await opening
  assert.deepEqual(h.events, [endpoint, 'closed:private'])
})
