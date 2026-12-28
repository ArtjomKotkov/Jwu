import assert from 'node:assert/strict'
import test from 'node:test'
import { groupEditor } from '../src/live/group-editor.js'

class Element {
  children = []
  constructor(tag) { this.tag = tag }
  setAttribute(key, value) { this[key] = value }
  addEventListener(key, fn) { this[key] = fn }
  append(child) {
    this.children.push(child)
    if (this.tag === 'select' && (this.value === undefined || child.selected !== undefined)) this.value = child.value
  }
  replaceChildren(...children) { this.children = children }
  get nodes() { return [this, ...this.children.flatMap(child => child.nodes || [])] }
  all(tag) { return this.nodes.filter(node => node.tag === tag) }
  button(label) { return this.all('button').find(node => node.children[0] === label) }
  focus() { document.activeElement = this }
  closest() { return null }
}
globalThis.document = {createElement:tag => new Element(tag)}

const rule = source => ({source, statuses:[], prefixes:[]})
const group = (name, source) => ({name, rules:[rule(source)]})
function setup(changes = {}) {
  const settings = {
    version:'snapshot', custom:true, statuses:['Defect', 'В работе'],
    sources:{prs:'Мои открытые PR', tasks:'Мои задачи', review:'Ждут моего ревью', extra:'Другие'},
    groups:[group('Проверить', 'review')], ...changes,
  }
  const calls = []
  let editor
  const ctx = {
    writable:true, data:{groupSettings:settings},
    dialog(title, body) { assert.equal(title, 'Группы доски'); editor = body },
    async post(...args) { calls.push(args); return {ok:true} },
    refresh() { calls.push('refresh') },
  }
  const open = groupEditor(ctx)
  open.click()
  return {ctx, open, editor, calls, settings}
}

test('group editor is absent without writable settings', () => {
  assert.equal(groupEditor({writable:false, data:{groupSettings:{}}}), '')
  assert.equal(groupEditor({writable:true, data:{}}), '')
})

test('saves ordered groups, independent overlapping rules and case-insensitive lists', async () => {
  const {editor, calls, settings} = setup()
  const initial = structuredClone(settings)
  editor.button('Добавить группу').click()
  const row = editor.all('details')[1]
  const [name, status, prefix] = row.all('input')
  name.value = '  В работе  '
  name.input()
  const [source, pick] = row.all('select')
  assert.deepEqual(source.all('option').map(o => o.value), Object.keys(settings.sources))
  source.value = 'tasks'
  status.value = ' Defect, , defect '
  pick.value = 'В работе'
  pick.change()
  prefix.value = 'APP, DEMO-, app, '
  row.button('Добавить правило').click()
  row.all('select')[2].value = 'review'
  row.button('Добавить правило').click()
  row.all('button').filter(b => b.children[0] === 'Удалить правило').at(-1).click()
  row.button('↑ Выше').click()
  assert.equal(row.button('↑ Выше').disabled, true)
  await editor.button('Сохранить группы').click()
  assert.deepEqual(calls, [['board-groups', {version:'snapshot', groups:[
    {name:'В работе', rules:[
      {source:'tasks', statuses:['Defect','В работе'], prefixes:['APP','DEMO-']}, rule('review'),
    ]}, group('Проверить', 'review'),
  ]}], 'refresh'])
  assert.deepEqual(settings, initial)
})

test('a rejected write preserves the draft and version; retry and reset use the same endpoint', async () => {
  const {ctx, open, editor, calls} = setup()
  const save = editor.button('Сохранить группы')
  const name = editor.all('input')[0]
  name.value = 'Срочно'
  const post = ctx.post
  ctx.post = async () => ({ok:false,error:'Версия изменилась'})
  await save.click()
  const error = editor.nodes.find(n => n.role === 'alert')
  assert.equal(error.textContent, 'Версия изменилась')
  assert.equal(editor.inert, false)
  ctx.post = async () => { throw Error('Нет связи') }
  await editor.button('Сбросить группы').click()
  assert.equal(error.textContent, 'Нет связи')
  assert.deepEqual(calls, [])
  open.click()
  assert.equal(editor.all('input')[0].value, 'Срочно')
  ctx.post = post
  await Promise.all([save.click(), save.click()])
  assert.deepEqual(calls, [['board-groups', {groups:[group('Срочно','review')], version:'snapshot'}], 'refresh'])
  const other = setup()
  await other.editor.button('Сбросить группы').click()
  assert.deepEqual(other.calls, [['board-groups', {groups:null, version:'snapshot'}], 'refresh'])
})

test('invalid names and task numbers reveal the invalid field without posting', async () => {
  const {editor, calls} = setup()
  const [name,,prefix] = editor.all('input')
  for (const value of ['   ', 'А'.repeat(61), '**Важно**', '🔎 Проверить']) {
    name.value = value
    await editor.button('Сохранить группы').click()
    assert.equal(document.activeElement, name)
    assert.equal(editor.all('details')[0].open, true)
  }
  name.value = 'Задачи'
  prefix.value = 'DEMO-42'
  await editor.button('Сохранить группы').click()
  assert.equal(document.activeElement, prefix)
  assert.deepEqual(calls, [])
})

test('duplicate group names and unavailable sources cannot silently change the board', async () => {
  const {editor, calls} = setup({groups:[group('На проверку','tasks'), group('на проверку','missing')]})
  const second = editor.all('details')[1]
  const name = second.all('input')[0]
  await editor.button('Сохранить группы').click()
  assert.equal(document.activeElement, name)
  name.value = 'Все задачи'
  await editor.button('Сохранить группы').click()
  assert.equal(document.activeElement, second.all('select')[0])
  assert.deepEqual(calls, [])
})

test('limits apply to groups and rules; removing groups frees space', async () => {
  const {editor, calls} = setup({custom:false, statuses:[]})
  assert.equal(editor.button('Сбросить группы'), undefined)
  const first = editor.all('details')[0]
  assert.equal(first.button('Удалить группу').disabled, true)
  assert.equal(first.button('Удалить правило').disabled, true)
  for (let i=1; i<12; i++) first.button('Добавить правило').click()
  assert.equal(first.button('Добавить правило').disabled, true)
  for (let i=1; i<20; i++) editor.button('Добавить группу').click()
  assert.equal(editor.button('Добавить группу').disabled, true)
  for (const row of editor.all('details').slice(1)) row.button('Удалить группу').click()
  assert.equal(editor.button('Добавить группу').disabled, false)
  assert.equal(first.button('Удалить группу').disabled, true)
  await editor.button('Сохранить группы').click()
  assert.equal(calls[0][1].groups.length, 1)
  assert.equal(calls[0][1].groups[0].rules.length, 12)
})
