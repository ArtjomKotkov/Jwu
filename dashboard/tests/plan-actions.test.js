import assert from 'node:assert/strict'
import test from 'node:test'
import {render} from '../src/live/work.js'

class Element {
  children = []
  style = {}
  constructor(tag) { this.tag = tag }
  setAttribute(key, value) { this[key] = value }
  addEventListener(key, handler) { this[key] = handler }
  append(...nodes) { this.children.push(...nodes) }
  replaceChildren(...nodes) { this.children = nodes }
  closest() { return null }
  get nodes() { return [this, ...this.children.flatMap(node => node.nodes ?? [])] }
  get text() { return this.children.map(node => node.text ?? node).join(' ') }
  find(key, value) { return this.nodes.find(node => node[key] === value) }
}
globalThis.document = {createElement:tag => new Element(tag)}

const version = {key:'PLAN-7', version:19}
function setup(page = 'plans', canManagePlans = true) {
  const plan = {...version, status:'active', title:'Выпуск', goal:'Проверить', done:1, total:3, rules:[], history:[],
    steps:[
      {key:'8', parent:null, state:'doing', open:true, title:'Проверки', detail:'Описание'},
      {key:'8.4', parent:0, state:'blocked', open:true, title:'Тесты'},
      {key:'9', parent:null, state:'done', title:'Сборка'},
      {key:'10', parent:null, state:'dropped', title:'Отмена'},
    ]}
  const ctx = {page, ws:'local', writable:true, posts:[], refreshed:0,
    data:{plan, plans:[plan], jobs:[], canManagePlans},
    dialog(heading, body) { ctx.heading = heading; ctx.body = body },
    async post(action, payload) { ctx.posts.push([action, payload]); return ctx.result ?? {ok:true} },
    refresh() { ctx.refreshed++ },
    go(...args) { ctx.route = args },
  }
  ctx.root = render(ctx)
  ctx.open = (label, index = 0) => {
    ctx.root.nodes.filter(node => node.class === 'plan-menu')[index].click()
    ctx.body.find('text', label).click()
  }
  ctx.save = () => ctx.body.submit({preventDefault() {}})
  return ctx
}

test('ordinary write access does not enable plan actions', () => {
  const {root} = setup('plan', false)
  assert.equal(root.find('class', 'plan-menu'), undefined)
  assert.ok(root.nodes.filter(node => node.type === 'checkbox').every(node => node.disabled))
  assert.match(root.text, /Build-чате/)
})

for (const page of ['plan', 'plans']) {
  test(`${page}: edit sends only changed fields and allows clearing goal`, async () => {
    const ctx = setup(page)
    ctx.open('Изменить название и цель')
    await ctx.save()
    assert.equal(ctx.posts.length, 0)
    ctx.body.find('name', 'goal').value = ''
    await ctx.save()
    assert.deepEqual(ctx.posts, [['plan', {...version, op:'edit', goal:''}]])
    assert.equal(ctx.refreshed, 1)
  })

  test(`${page}: finish previews and confirms cancellation of open steps only`, async () => {
    const ctx = setup(page)
    ctx.open('Завершить план')
    assert.match(ctx.body.text, /отменены \(2\).*не засчитаются.*Проверки.*Тесты/)
    assert.doesNotMatch(ctx.body.text, /Сборка/)
    assert.match(ctx.body.find('type', 'submit').text, /Отменить открытые шаги/)
    assert.equal(ctx.posts.length, 0)
    await ctx.save()
    assert.deepEqual(ctx.posts, [['plan', {...version, op:'finish', confirm:version.key, cancel_open:'2'}]])
  })

  test(`${page}: deletion requires a separate confirmation and preserves history`, async () => {
    const ctx = setup(page)
    ctx.open('Удалить план')
    assert.match(ctx.body.text, /Выпуск.*активных.*История плана сохранится/)
    assert.match(ctx.body.text, /работы и назначения не изменятся/)
    assert.equal(ctx.posts.length, 0)
    await ctx.save()
    assert.deepEqual(ctx.posts, [['plan', {...version, op:'delete', confirm:version.key}]])
    if (page === 'plan') assert.deepEqual(ctx.route, ['plans', 'local'])
    else assert.equal(ctx.refreshed, 1)
  })
}

test('finish without open steps keeps the ordinary confirmation', async () => {
  const ctx = setup()
  ctx.data.plan.steps = ctx.data.plan.steps.filter(s => !s.open)
  ctx.open('Завершить план')
  assert.equal(ctx.body.find('type', 'submit').text, 'Завершить')
  await ctx.save()
  assert.deepEqual(ctx.posts, [['plan', {...version, op:'finish', confirm:version.key}]])
})

test('new steps use an empty parent or the local parent key', async () => {
  for (const [index, label, parent] of [[0,'Добавить шаг',''], [1,'Добавить подшаг','8']]) {
    const ctx = setup()
    ctx.open(label, index)
    ctx.body.find('name', 'title').value = '  '
    await ctx.save()
    assert.equal(ctx.posts.length, 0)
    ctx.body.find('name', 'title').value = 'Ревью'
    await ctx.save()
    assert.deepEqual(ctx.posts, [['plan', {...version, op:'add', parent, title:'Ревью', detail:''}]])
  }
})

test('failed step edits keep the form open and allow retry', async () => {
  const ctx = setup()
  ctx.open('Изменить шаг', 2)
  ctx.body.find('name', 'title').value = 'Прогон'
  ctx.result = {ok:false, error:'План изменился'}
  await ctx.save()
  assert.deepEqual(ctx.posts, [['plan', {...version, op:'step', step:'8.4', title:'Прогон'}]])
  assert.equal(ctx.body.find('role', 'alert').textContent, ctx.result.error)
  assert.equal(ctx.body.find('type', 'submit').disabled, false)
  assert.equal(ctx.refreshed, 0)
})

test('checkbox requires confirmation, prevents duplicate completion and locks terminal steps', async () => {
  const ctx = setup()
  const [group, child, done, dropped] = ctx.root.nodes.filter(node => node.type === 'checkbox')
  assert.ok(!group.disabled && !child.disabled && done.disabled && done.checked && dropped.disabled)
  let prevented = false
  child.click({preventDefault() { prevented = true }})
  assert.ok(prevented)
  assert.match(ctx.heading, /выполненным/)
  assert.equal(ctx.posts.length, 0)
  await Promise.all([ctx.save(), ctx.save()])
  assert.deepEqual(ctx.posts, [['plan', {...version, op:'done', step:'8.4',confirm:`${version.key}/8.4`}]])
  assert.equal(ctx.refreshed, 1)
})
