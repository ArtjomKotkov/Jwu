import assert from 'node:assert/strict'
import test from 'node:test'
import { render } from '../src/live/board.js'
import { updatedAgo } from '../src/live/overview.js'

// Minimal DOM for the live renderer. Exercise the real link and child handling.
class Element {
  children = []
  constructor(tag) { this.tag = tag }
  setAttribute(key, value) { this[key] = value }
  addEventListener(key, fn) { this[key] = fn }
  append(child) {
    if (child instanceof Element) child.parent=this
    this.children.push(child)
  }
  replaceChildren(...children) { this.children = []; children.forEach(c=>this.append(c)) }
  replaceWith(node) {
    node.parent=this.parent
    this.parent.children[this.parent.children.indexOf(this)]=node
  }
  closest() { return null }
  get text() { return this.children.map(c => c.text ?? c).join(' ') }
  get nodes() { return [this, ...this.children.flatMap(c => c.nodes ?? [])] }
}
globalThis.document = { createElement: tag => new Element(tag), createElementNS: (_,tag) => new Element(tag) }

function context(ci, ai) {
  const pr = { id: 'P/repo#2', task: 'AB-1', title: 'Search', reviewers: [],
    ci: ci ? [{ state: 'SUCCESSFUL', name: 'suite' }] : [],
    ai: ai ? { state: 'FAILED' } : null }
  const card = { key: 'AB-1', task: 'AB-1', section: 'Tasks', title: '<script>',
    jobs: [], prs: [pr], problems: [], preview: { key: 'AB-1', prs: [pr.id] } }
  return { page: 'tasks', ws: 'local', writable: true,
    data: { ...card, pr, cards: [card], fields: [], branches: [], comments: [], links: [] } }
}

test('task, board and PR display compact metadata without repeated notices',()=>{
  const ctx=context(true,false)
  ctx.ws='clean'
  ctx.data.fields=[['Приоритет','Critical']]
  ctx.data.jobs.push({id:9,status:'done'},{id:8,status:'cancelled'},{id:7,status:'active'})
  const c=ctx.data.cards[0]
  Object.assign(c,{section:'Несделанные задачи',problems:['нет сборки на последнем коммите','⚠️ ещё PR по задаче: x#2','апрувы 1/1','Есть упоминание','todo.statuses.todo','произвольный текст']})
  Object.assign(ctx.data.pr,{status:'OPEN',conflicted:true})
  ctx.data.cards.push({...c,section:'Ответить',group:'reply'})
  for(const page of ['tasks','task','pr']){
    const root=render({...ctx,page})
    assert.match(root.text,/CONFLICT/)
    assert.doesNotMatch(root.text,/апрувы|Есть упоминание|todo.statuses.todo|произвольный текст/)
    assert.doesNotMatch(root.text,/Конфликт Git|Open|ещё PR|нет сборки|Ответить|Завершена|Отменена/)
    for(const [id,color] of [[9,'green'],[8,'muted'],[7,'blue']]){
      const job=root.nodes.find(n=>n.href===`#job/clean/${id}`)
      assert.equal(job.text,`#${id}`)
      assert.equal(job.class,`pill ${color}`)
    }
    if(page==='task'){
      assert.doesNotMatch(root.text,/Несделанные задачи/)
      assert.ok(root.nodes.some(n=>n.class==='priority pill red'))
    }
    if(page!=='tasks')assert.equal(root.nodes.find(n=>n.class==='flex wrap detail-key').children[0].class,'back')
  }
})

test('a taken card gains the verified chat next to its job without rebuilding the board',()=>{
  const ctx=context(false,false)
  ctx.ws='chat-board'
  const calls=[]
  ctx.openJobChat=(job,id)=>calls.push([job.id,id])
  const root=render(ctx)
  const lane=root.nodes.find(n=>n.class==='lane')
  const card=ctx.data.cards[0]
  const job={id:'15',status:'active'}
  ctx.lookupBoardChats=ids=>assert.deepEqual(ids,['15'])
  assert.equal(ctx.updateBoardJobs({...card},[card]),false)
  assert.equal(ctx.updateBoardJobs({...card},[{...card,jobs:[job]}]),true)
  assert.match(root.text,/Продолжить работу/)
  const title='<chat> '+ 'Длинное название '.repeat(20)
  ctx.setBoardChat('15',{title,sessionId:'ses_bound'})
  assert.ok(root.nodes.includes(lane))
  assert.doesNotMatch(root.text,/Продолжить работу/)
  const row=root.nodes.find(n=>n.class==='board-chat-row')
  assert.equal(row.children[0].href,'#job/chat-board/15')
  assert.equal(row.children[1].title,title)
  row.children[1].click()
  assert.deepEqual(calls,[['15','ses_bound']])
  ctx.setBoardChat('15',null)
  assert.match(root.text,/Продолжить работу/)
})

test('shared sections show one review in two places, launch only free reviews once', async()=>{
  const ctx=context(true,false)
  ctx.ws='example'
  ctx.data.launchPaths=['/demo']
  ctx.data.groupSettings={custom:true,version:'v1',groups:[{name:'Очередь'},{name:'Команда'}]}
  ctx.launchModels=async()=>[model]
  let dialog
  ctx.dialog=(_,node)=>{dialog=node}
  const card=ctx.data.cards[0]
  const make=(n,available)=>({...card,key:`P/catalog#${n}`,task:`AB-${n}`,group:'review',
    sections:['Команда','Очередь'],preview:available?{key:`P/catalog#${n}`,group:'review'}:null})
  ctx.data.cards=[make(1,true),make(2,true),make(3,false)]
  const calls=[]
  ctx.launchJob=(...args)=>calls.push(args)
  const root=render(ctx)
  assert.equal(root.nodes.filter(n=>n.tag==='article').length,6)
  assert.match(root.text,/3 из 3/)
  const lane=root.nodes.filter(n=>n.class==='lane')[0]
  assert.match(lane.text,/Очередь/)
  const action=lane.nodes.find(n=>n.class==='take review-batch')
  assert.equal(action.text,'Взять все ревью · 2')
  action.click()
  await Promise.resolve()
  assert.match(dialog.text,/P\/catalog#1.*P\/catalog#2/)
  assert.doesNotMatch(dialog.text,/catalog#3|Создать без запуска/)
  dialog.nodes.find(n=>n.title?.endsWith('· demo/small')).click()
  const launch=dialog.nodes.find(n=>n.tag==='button' && n.text==='Запустить ревью')
  await launch.click()
  await launch.click()
  assert.deepEqual(calls,[[{workspace:ctx.ws,reviews:ctx.data.cards.slice(0,2).map(c=>c.preview)},'/demo',model]])
  ctx.data.cards[0].sections=['Очередь']
  ctx.data.cards[1].sections=['Команда']
  const settings=render({...ctx,item:'settings'})
  settings.nodes.find(n=>n.tag==='label' && n.text.includes('Таблица')).children[0].change({target:{checked:true}})
  const actions=render(ctx).nodes.filter(n=>n.class==='take review-batch')
  assert.deepEqual(actions.map(n=>n.text),['Очередь: Взять все ревью · 1','Команда: Взять все ревью · 1'])
  actions[1].click()
  assert.match(dialog.text,/catalog#2/)
  assert.doesNotMatch(dialog.text,/catalog#1/)
})

test('review counts stay expanded and share one badge across views',()=>{
  const ctx=context(true,true)
  ctx.data.pr.ai.description='verdict: critical=0 major=7 minor=9 blocking=7'
  for(const page of ['tasks','task','pr']){
    const root=render({...ctx,page})
    const report=root.nodes.filter(n=>n.class==='ai-verdict')
    assert.equal(report.length,1)
    assert.doesNotMatch(root.text,/verdict:|Пройдена/)
    for(const [label,color] of [['Minor','green'],['Major','yellow'],['Critical','red'],['Blocker','red']])
      assert.ok(report[0].nodes.some(n=>n.class===`pill ${color}` && n.text.startsWith(label)))
  }
  ctx.data.pr.ai.description='verdict: critical=0 major=1 minor=0'
  assert.doesNotMatch(render(ctx).text,/Blocker/)
})

test('sync age uses time zones and rolls over',()=>{
  const stamp='2026-12-27T14:00:00+07:00'
  assert.equal(updatedAgo(stamp,Date.parse('2026-12-27T07:07:33Z')),'Обновлено 7 мин назад')
  assert.equal(updatedAgo(stamp,Date.parse('2026-12-27T08:00:00Z')),'Обновлено 1 ч назад')
})

test('local empty board offers jobs and plans without a stale warning',()=>{
  const root=render({page:'tasks',providerKey:'local',ws:'demo',data:{cards:[],stale:true}})
  assert.doesNotMatch(root.text,/устарел|0 из 0/)
  assert.deepEqual(root.nodes.filter(n=>n.href).map(n=>n.href),['#tasks/demo/settings','#jobs/demo/','#plans/demo/'])
})

test('empty board retains the last successful sync during refresh',()=>{
  const ctx={page:'tasks',providerKey:'jira',ws:'empty',data:{cards:[],stale:true}}
  assert.match(render(ctx).text,/Нет свежего снимка/)
  for (const root of [render({...ctx,current:{success:'today'}}),render({...ctx,data:{...ctx.data,synced:'today'}})]) {
    assert.match(root.text,/нет задач и PR/)
    assert.doesNotMatch(root.text,/Нет свежего снимка/)
  }
  const settings=render({...ctx,item:'settings',writable:true})
  assert.match(settings.text,/Пример карточки/)
  assert.ok(settings.nodes.some(n=>n.class==='track'))
  assert.equal(settings.nodes.find(n=>n.class==='take').click,undefined)
})

test('Claude infrastructure failures show a short reason without provider JSON',()=>{
  const ctx=context(true,true)
  for (const page of ['tasks','task','pr']) {
    for (const [description,reason] of [
      ['infra error Claude: {"message":"You’ve hit your limit","private":"details"}',/лимит/],
      ['infra_error: {"message":"private"}',/недоступен/],
      [{type:'rate_limit_error',message:'private'},/лимит/],
    ]) {
      ctx.data.pr.ai.description=description
      const root=render({...ctx,page})
      assert.match(root.text,reason)
      assert.doesNotMatch(root.text,/private|infra|\{/)
    }
  }
})

test('long PR heading keeps both keys and opens its unabridged title', () => {
  const ctx = context(false, false)
  ctx.page = 'pr'
  ctx.data.pr.title = 'AB-1 & AB-2: ' + 'Проверка '.repeat(15)
  let opened
  ctx.dialog = (_, node) => {opened=node.text}
  const root = render(ctx)
  const heading = root.nodes.find(n=>n.class==='pr-heading')
  assert.ok(heading.text.length<=80 && heading.text.endsWith('…'))
  assert.ok(!heading.text.includes('AB-1') && root.text.includes('AB-2'))
  heading.click()
  assert.equal(opened,ctx.data.pr.title)
})

for (const ci of [false, true]) for (const ai of [false, true]) {
  test(`independent check indicators: CI=${ci} AI=${ai}`, () => {
    const ctx = context(ci, ai)
    for (const page of ['tasks', 'task', 'pr']) {
      const root = render({ ...ctx, page })
      assert.equal(root.nodes.some(n => n.tag === 'b' && n.text === 'CI'), ci)
      assert.equal(root.text.includes('1/1'), ci)
      assert.equal(root.text.includes('Нейроревью ×'), ai)
      assert.equal(root.nodes.some(n => n.tag === 'script'), false)
      if (page === 'tasks') assert.ok(root.nodes.some(n => n.href === '#pr/local/P%2Frepo%232'))
    }
  })
}

test('board and issue share independent display preferences', () => {
  const ctx = context(true,true)
  const pr = ctx.data.pr
  pr.ci[0].state = 'FAILED'
  pr.warning = 'Unavailable'
  assert.ok(!render(ctx).nodes.some(n=>n.class==='result red'))
  for (const view of [() => render(ctx), () => render({...ctx,page:'task'})]) {
    ctx.preferences = {failures:true}
    const root=view()
    assert.ok(root.nodes.some(n => n.class === 'result red'))
    assert.ok(view().nodes.some(n => n.class === 'track'))
    ctx.preferences = {track:false, failures:false, ai:false}
    assert.ok(!view().nodes.some(n => ['track','result red'].includes(n.class)))
    assert.ok(view().text.includes('suite') && !view().text.includes('Нейроревью'))
    ctx.preferences = {ci:false}
    assert.ok(view().text.includes('Нейроревью'))
    assert.doesNotMatch(view().text, /suite|Unavailable|CI/)
    ctx.preferences = {ci:false,ai:false}
    assert.ok(!view().nodes.some(n => n.class === 'ci-fold'))
  }
})

test('card editor uses a real read-only preview, persists full preferences and resets layout',()=>{
  const preferences={other:true,failures:true,order:['title','title','unknown']}
  let saves=0
  const ctx={...context(true,true),ws:'editor',item:'settings',preferences,
    savePreferences:next=>{saves++;assert.equal(next,preferences);assert.equal(next.other,true)}}
  const card=ctx.data.cards[0]
  ctx.data.cards.unshift({...card,task:'AB-0',prs:[]})
  Object.assign(card,{assignee:'Anna',status:'Open',priority:'High'})
  Object.assign(ctx.data.pr,{status:'OPEN',reviewers:[{name:'Ivan'}]})
  ctx.data.pr.ci[0].state='FAILED'
  const root=render(ctx)
  const find=cls=>root.nodes.find(n=>n.class===cls)
  const toggle=(label,checked=false)=>root.nodes.find(n=>n.tag==='label'&&n.text.trim()===label).children[0].change({target:{checked}})
  assert.doesNotMatch(root.text,/аддоны/i)
  assert.match(find('preview-stage').text,/AB-1/)
  assert.equal(find('take').click,undefined)
  assert.equal(find('preview-stage').children[0].inert,'')
  assert.ok(find('card full-task').text.startsWith('<script>'))
  root.nodes.find(n=>n['aria-label']==='Ниже: Название').click()
  assert.deepEqual(preferences.order,['heading','title','prs','jobs','action'])
  assert.ok(find('card full-task').text.startsWith('AB-1'))
  toggle('Аватары')
  assert.match(find('preview-stage').text,/Ivan/)
  assert.ok(!find('preview-stage').nodes.some(n=>n['data-profile']))
  toggle('Компактные карточки',true)
  assert.ok(find('card compact-task') && find('track') && find('result red'))
  for (const label of ['Статус задачи','Статус PR','Ревьюеры','Кнопка работы','Нейроревью','Полоса проверок','Названия упавших проверок']) toggle(label)
  assert.doesNotMatch(find('preview-stage').text,/Open|Ivan|работу|Нейроревью|suite/)
  assert.ok(find('check-count') && !find('track'))
  assert.equal(saves,10)
  const board=render({...ctx,item:''})
  assert.doesNotMatch(board.text,/Ivan|Нейроревью|suite/)
  root.nodes.find(n=>n.text==='Сбросить вид').click()
  assert.ok(find('face') && find('track') && find('card full-task') && find('take'))
  assert.equal(saves,11)
})

test('sync allows point refresh for a valid preview only, existing work stays accessible',()=>{
  const ctx=context(true,false)
  ctx.data.syncJob={state:'running'}
  const button=()=>render(ctx).nodes.find(n=>n.class==='take')
  assert.equal(button()['aria-disabled'],'false')
  ctx.data.cards[0].preview=null
  assert.equal(button()['aria-disabled'],'true')
  ctx.data.jobs.push({id:7,status:'active'})
  assert.match(button().text,/Продолжить работу/)
})

test('completed jobs allow new work only when writable', () => {
  const ctx=context(false,false)
  ctx.data.jobs.push({id:'7',status:'done'})
  assert.match(render({...ctx,page:'task'}).text,/Новая работа/)
  assert.doesNotMatch(render({...ctx,page:'task',writable:false}).text,/Новая работа/)
})

test('issue dates use the local offset and Jira markup stays inert',()=>{
  const ctx=context(false,false)
  const date='2026-12-27T02:00:00.123+0300'
  ctx.data.fields=[['Обновлено',date]]
  ctx.data.comments=[{date,author:'Test',body:'[~demo]\n{code:js}<img>{code}\n{{item}}'}]
  const root=render({...ctx,page:'task'})
  assert.equal(root.text.match(/\(UTC[+−]\d\d:\d\d\)/g).length,2)
  assert.match(root.text,/@demo/)
  assert.ok(root.nodes.some(n=>n.tag==='pre' && n.text==='<img>'))
  assert.ok(!root.nodes.some(n=>n.tag==='img'))
})

test('creation waits for confirmation; open jobs only navigate', async () => {
  const ctx = context(false, false)
  let dialog, sent, route
  ctx.dialog = (_, node) => { dialog = node }
  ctx.post = async (...request) => { sent = request; return { job_id: '9' } }
  ctx.go = (...args) => { route = args }
  render(ctx).nodes.find(n => n.class === 'take').click()
  assert.equal(sent, undefined)
  await dialog.nodes.find(n => n.class === 'take').click()
  assert.deepEqual(sent, ['take', { confirmed: true, preview: ctx.data.cards[0].preview }])
  assert.deepEqual(route, ['job', 'local', '9'])
  ctx.data.jobs.push({ id: '9', status: 'paused' }, { id: '10', status: 'active' })
  const root = render(ctx)
  assert.equal(root.text.includes('Взять в работу'), false)
  root.nodes.find(n => n.class === 'take').click()
  assert.equal(dialog.nodes.filter(n => n.class === 'row').length, 2)
  assert.ok(root.text.includes('Выберите работу'))
  for (const id of ['9', '10']) assert.ok(root.nodes.some(n => n.href === `#job/local/${id}`))
})

const model={id:'small',providerID:'demo'}
function launchDialog(paths, prs = ['DEMO/catalog-api#42'], key=prs[0], repos, disk) {
  const ctx = context(false, false)
  ctx.launchModels=async()=>[model]
  ctx.data.launchPaths = paths
  ctx.data.launchDisk = disk
  ctx.data.launchRepos = repos || {'DEMO/catalog-api#42':paths.filter(p=>p.endsWith('/catalog-api'))}
  ctx.data.preview.key = key || 'AB-1'
  ctx.data.preview.prs = prs
  let dialog
  ctx.dialog = (_, node) => { dialog = node }
  render(ctx).nodes.find(n => n.class === 'take').click()
  const [manual, launch] = dialog.nodes.filter(n => n.tag === 'button' && ['manual-job','take'].includes(n.class))
  const options=dialog.nodes.filter(n=>n.class==='launch-option')
  const select={
    get value(){return options.find(o=>o['aria-pressed']==='true')?.title || ''},
    get disabled(){return options.every(o=>o.disabled)},
    choose(path){options.find(o=>o.title===path).click()},
    async chooseModel(){
      await Promise.resolve()
      assert.ok(launch.disabled)
      dialog.nodes.find(n=>n.title?.endsWith('· demo/small')).click()
    },
  }
  return { ctx, dialog, manual, launch, select }
}

test('only a verified primary repository can suggest a folder',()=>{
  const refs=['P/a#7','P/b#7']
  const paths=['/work','/work/a']
  const repos={'P/a#7':['/work/a']}
  assert.equal(launchDialog(paths,refs,refs[1],repos).select.value,'')
  assert.equal(launchDialog(paths,refs,refs[0],repos).select.value,'/work/a')
  assert.equal(launchDialog(paths,refs,refs[0],{}).select.value,'')
})
test('low disk does not block analysis or manual creation',async()=>{
  const disk={path:'/copies',free:12.48,hard:14,soft:15,hardOk:false,ok:false}
  const {dialog,select,launch,manual}=launchDialog(['/work'],[],undefined,{},disk)
  assert.match(dialog.text,/12.48 ГиБ.*14.*15.*Новая копия недоступна/)
  await select.chooseModel()
  assert(!launch.disabled && !manual.disabled)
})
test('the root work folder overrides the suggested PR folder',async()=>{
  const {ctx,select,launch}=launchDialog(['/demo/work','/demo/work/catalog-api'])
  assert.equal(select.value,'/demo/work/catalog-api')
  await select.chooseModel()
  select.choose('/demo/work')
  await select.chooseModel()
  assert.equal(select.value,'/demo/work')
  let selected
  ctx.launchJob=async(_,path)=>{selected=path}
  await launch.click()
  assert.equal(selected,'/demo/work')
})

test('launch selects the PR repository and locks both actions until success', async () => {
  const {ctx, dialog, manual, launch, select} = launchDialog(['/work/api','/work/catalog-api'])
  assert.equal(select.value, '/work/catalog-api')
  assert.equal(launch.text, 'Создать и запустить')
  await select.chooseModel()
  assert.equal(launch.disabled, false)
  assert.match(dialog.text, /разбери DEMO\/catalog-api#42.*поставь цель.*новый чат.*лимит модели/)
  const calls = []
  let finish, closed = 0
  launch.closest = () => ({close:() => closed++})
  ctx.launchJob = (...args) => new Promise(resolve => { calls.push(args); finish = resolve })
  const pending = launch.click()
  assert.ok(launch.disabled && manual.disabled && select.disabled)
  assert.equal(closed, 0)
  await launch.click()
  await manual.click()
  assert.deepEqual(calls, [[ctx.data.preview, '/work/catalog-api',model]])
  finish()
  await pending
  assert.equal(closed, 1)
})

test('ambiguous folders require a choice; unknown outcome prevents another submission', async () => {
  for (const paths of [['/a/catalog-api','/b/catalog-api'], ['/a/api','/b/ui']]) {
    const {ctx, select, launch, manual} = launchDialog(paths)
    const calls = []
    ctx.launchJob = async (...args) => { calls.push(args); throw new Error('unknown') }
    assert.equal(select.value, '')
    assert.ok(launch.disabled)
    await launch.click()
    assert.equal(calls.length, 0)
    select.choose(paths[1])
    await select.chooseModel()
    assert.equal(launch.disabled, false)
    await launch.click()
    assert.ok(launch.disabled && manual.disabled)
    await launch.click()
    await manual.click()
    assert.deepEqual(calls, [[ctx.data.preview, paths[1],model]])
  }
})

test('single folder is selected without PRs and manual creation remains available', async () => {
  const {ctx, select, launch, manual} = launchDialog(['/work/api'], [])
  assert.equal(select.value, '/work/api')
  const calls = []
  ctx.post = async (...args) => { calls.push(args); return {job_id:'9'} }
  ctx.go = () => {}
  const pending = manual.click()
  assert.ok(launch.disabled && manual.disabled)
  await launch.click()
  await pending
  assert.deepEqual(calls, [['take', {confirmed:true,preview:ctx.data.preview}]])
  assert.equal(launchDialog([]).manual.text, 'Создать работу')
})

test('board uses the original filters, SVG metadata and workspace layout', () => {
  const ctx = {...context(true,true), ws:'views', providerKey:'jira', writable:false}
  const c = ctx.data.cards[0]
  Object.assign(c,{section:'📋 Задачи', group:'todo', assignee:'Test', priority:'High', status:'В работе'})
  c.prs[0].reviewers.push({name:'Tester',status:'APPROVED'})
  const root = render(ctx)
  const find = cls => root.nodes.find(n => n.class === cls)
  assert.ok(find('switch work-filter') && find('switch section-filter'))
  assert.equal(root.text.includes('📋'),false)
  assert.ok(root.nodes.some(n => n.href === '#tasks/views/settings'))
  for (const cls of ['owner','face','priority pill red','contour','density-toggle']) {
    assert.equal(find(cls).children[0].tag,'svg')
  }
  assert.equal(find('take'),undefined)
  find('density-toggle').click()
  assert.ok(find('card compact-task') && find('check-count'))
  find('switch work-filter').nodes.find(n => n.text === 'С незавершёнными').click()
  assert.ok(root.text.includes('Нет задач'))
  root.nodes.find(n=>n.text==='Показать все').click()
  assert.ok(root.nodes.some(n=>n.class==='card compact-task'))
  const settings = render({...ctx,item:'settings'})
  settings.nodes.find(n => n.text === 'Сбросить вид').click()
  settings.nodes.find(n => n.tag === 'label' && n.text.includes('Таблица')).children[0].change({target:{checked:true}})
  assert.ok(render(ctx).nodes.some(n => n.tag === 'table'))
})
