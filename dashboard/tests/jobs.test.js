import assert from 'node:assert/strict'
import test from 'node:test'
import {render} from '../src/live/work.js'

class Element {
  children = []
  style = {}
  value = ''
  constructor(tag) { this.tag = tag }
  setAttribute(key, value) { this[key] = key === 'open' ? true : value }
  addEventListener(key, handler) { this[key] = handler }
  append(...nodes) { this.children.push(...nodes) }
  replaceChildren(...nodes) { this.children = nodes }
  get nodes() { return [this, ...this.children.flatMap(node => node.nodes ?? [])] }
  get text() { return this.children.map(node => node.text ?? node).join(' ') }
  all(tag) { return this.nodes.filter(node => node.tag === tag) }
  find(key, value) { return this.nodes.find(node => node[key] === value) }
}
globalThis.document = {createElement:tag => new Element(tag), createElementNS:(_,tag) => new Element(tag)}

const list = jobs => render({page:'jobs', ws:'work', data:{jobs}})
const job = {id:8, status:'active', title:'Карточки', task:'AB-1', branch:'feat/cards',
  prs:[{repo:'web',number:42}], plans:[{title:'Выпуск', key:'PLAN-5', label:'План: Выпуск 1/2'}],
  last:'Проверка', last_time:'2026-12-01T12:00:00Z', updated:'2026-12-05T00:00:00Z'}

test('groups use job status and order by latest journal time, falling back to updated', () => {
  const root = list([job, {id:4,status:'active',updated:'2026-12-02'}, {id:5,status:'paused'}])
  const [active, others] = root.find('id','list').all('details')
  assert.ok(active.open)
  assert.ok(!others.open)
  assert.deepEqual(active.all('a').map(a => a.href), ['#job/work/4','#job/work/8'])
  assert.match(others.text, /Пауза/)
  const card = active.all('article')[1]
  for (const text of ['#8','В работе','Карточки','AB-1','web#42','feat/cards','План: Выпуск 1/2','Проверка']) {
    assert.ok(card.text.includes(text), text)
  }
  assert.equal(card.all('time')[0].datetime, job.last_time)
  assert.equal(card.all('a')[0].all('button').length, 0)
})

test('filter affects only other jobs; global search finds matches beyond the first batch', () => {
  const root = list([{id:1,status:'active'}, {id:2,status:'paused'}, {...job,status:'cancelled'},
    ...Array.from({length:15}, (_,i) => ({id:i+10, status:'done', updated:'2026-12-03'}))])
  const groups = () => root.all('details')
  const more = groups()[1].all('button')[0]
  assert.equal(groups()[1].all('article').length, 12)
  more.click()
  assert.equal(groups()[1].all('article').length, 17)
  assert.ok(more.hidden)
  const filter = root.find('id','filter')
  for (const [value,count] of [['paused',1],['cancelled',1],['done',12]]) {
    filter.value = value
    filter.change()
    assert.ok(groups()[1].open)
    assert.equal(groups()[0].all('article').length, 1)
    assert.equal(groups()[1].all('article').length, count)
  }
  const query = root.all('input')[0]
  for (const term of ['выпуск','FEAT/cards','web#42','ab-1','проверка','#8']) {
    query.value = term
    query.input()
    assert.ok(groups()[1].open)
    assert.deepEqual(root.all('a').map(a => a.href), ['#job/work/8'])
  }
  query.value = ''
  query.input()
  assert.ok(!groups()[1].open)
  assert.equal(groups()[1].all('article').length, 12)
})

const detail = {...job, resources:[], journal:[], blocker:[], next_action:[], result:[], checks:[], prs:[], plans:[]}
test('resource history distinguishes inheritance, release and removal', () => {
  const resources = ['Передана другой работе', '', 'Копия удалена', 'Унаследована']
    .map((status,i) => ({status,kind:'worktree',ref:`/copy${i}`,removed:i<3?'yesterday':''}))
  const root = render({page:'job',data:{job:{...detail,resources}}})
  for (const label of ['Передана другой работе','Регистрация снята','Копия удалена','Унаследована'])
    assert.ok(root.text.includes(label))
})
test('only a remaining registration suggests continuing cleanup', () => {
  const card = removed => render({page:'job',ws:'team',data:{job:{...detail,status:'done',
    resources:[{kind:'worktree',ref:'/copy',removed}]}}})
  assert.match(card('').text,/Продолжи уборку работы №8 в team/)
  assert.doesNotMatch(card('yesterday').text,/Продолжи уборку/)
})
test('resume in a chosen chat without a terminal or a dashboard write', () => {
  for (const status of ['paused','cancelled']) {
    for (const writable of [true,false]) {
      const job = {...detail,status,assignment:'unassigned'}
      const root = render({page:'job',ws:'team-a',writable,data:{job}})
      assert.doesNotMatch(root.text, /job transfer|терминал/)
      assert.match(root.text, /Продолжи работу №8 в team-a/)
      assert.equal(root.all('button').length, 0)
    }
  }
})

test('resume instructions only appear for safe identifiers and recoverable assignments', () => {
  const paused = {...detail,status:'paused',assignment:'unassigned'}
  const card = (props,ws='team') => render({page:'job',ws,writable:true,data:{job:{...paused,...props}}})
  for (const root of [card({},'team;exit'),card({id:'8;exit'}),card({status:'active'}),card({status:'done'})]) {
    assert.doesNotMatch(root.text,/Продолжи работу/)
  }
  const manual = card({assignment:'manual',lifecycle_token:'snapshot'})
  assert.doesNotMatch(manual.text,/jwu -W/)
  assert.equal(manual.find('class','primary').text,'Продолжить')
})

for (const page of ['jobs','job']) {
  test(`${page}: chat actions depend on active job assignment`, () => {
    for (const [props,open] of [[{assignment:'assigned'},true],[{chatAvailable:true},true],[{assignment:'manual'},false]]) {
      const job = {...detail,...props}
      const calls = []
      const ctx = {page, data:{job,jobs:[job]}, openJobChat:j => calls.push(['open',j]), transferHelp:j => calls.push(['help',j])}
      render(ctx).find('class','job-chat').click()
      assert.deepEqual(calls, [[open ? 'open' : 'help',job]])
      job.status = 'done'
      assert.equal(render(ctx).find('class','job-chat'), undefined)
    }
  })
}

test('newly created job can still open the chat returned by the host', t => {
  const messages = []
  globalThis.window = {opencode:{postMessage:message => messages.push(message)}}
  t.after(() => { delete globalThis.window })
  const root = render({page:'job',data:{job:{...detail,assignment:'assigned'},chat:'ses_demo'}})
  root.find('class','job-chat').click()
  assert.deepEqual(messages,[{type:'jwu.openSession',sessionId:'ses_demo'}])
})
