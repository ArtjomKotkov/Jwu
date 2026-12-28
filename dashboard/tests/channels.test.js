import assert from 'node:assert/strict'
import test from 'node:test'
import {render} from '../src/live/access.js'

class Element {
  children = []
  constructor(tag) { this.tag = tag }
  setAttribute(key, value) { this[key] = ['checked','disabled','hidden'].includes(key) || value }
  addEventListener(key, fn) { this[key] = fn }
  append(node) { this.children.push(node) }
  closest() { return {open:true} }
  focus() {}
  get nodes() { return [this, ...this.children.flatMap(node=>node.nodes || [])] }
  get textContent() { return this.children.map(node=>node.textContent ?? node).join(' ') }
  set textContent(value) { this.children = [value] }
  find(tag, value) { return this.nodes.find(node=>node.tag === tag && (!value || node.value === value)) }
  set(value) {
    if (this.tag === 'details') return this.find('button',value).click()
    if (this.tag === 'input') this.checked = value
    else this.value = value
    this.change({target:this})
  }
}
globalThis.document = {createElement:tag=>new Element(tag)}

const personal = {slug:'home',label:'Личный · home · бот 123 · чат 456'}
const other = {slug:'other',label:'Второй · other · бот 789 · чат 900'}
const both = ['cli','telegram']
function setup(channels, telegram, writable = true) {
  const writes = []
  const ctx = {
    page:'policies',ws:'demo',current:{name:'Demo'},writable,isCurrent:()=>true,
    data:{channelEditor:'ticket',channels,telegram,ssh:[],repos:[],rules:[],operations:[]},
    dialog(title, body) { this.preview = body },
    async post(...args) { writes.push(args); return {ok:true,channels:args[1].after} },
  }
  const panel = render(ctx).find('section')
  return {ctx,panel,writes,toggle:panel.find('input','telegram'),picker:panel.find('details'),
    save:panel.nodes.find(n=>n.tag==='button' && n.textContent==='Изменить каналы')}
}

test('enabling Telegram preselects a sole recipient; disabling it clears the target', async () => {
  const options = [personal]
  for (const enabled of [false,true]) {
    const before = enabled ? both : ['cli']
    const after = enabled ? ['cli'] : both
    const {toggle,picker,save,ctx,writes} = setup(before,{options,state:enabled?'ready':'off',target:enabled?'home':''})
    assert.ok(save.disabled)
    toggle.set(!enabled)
    assert.ok(!save.disabled)
    assert.equal(picker.value,'home')
    save.click()
    assert.deepEqual(writes,[])
    await ctx.preview.find('button').click()
    assert.deepEqual(writes,[['policy',{target:'channels',before,after,snapshot:'ticket',telegramTarget:enabled?'':'home'},'demo']])
  }
})

test('multiple recipients require a choice and a local channel must remain enabled', () => {
  const {panel,toggle,picker,save} = setup(['cli'],{state:'off',target:'',options:[personal,other]})
  toggle.set(true)
  assert.equal(picker.value,'')
  assert.ok(save.disabled)
  picker.set('other')
  assert.ok(!save.disabled)
  panel.find('input','cli').set(false)
  assert.ok(save.disabled)
  panel.find('input','dashboard').set(true)
  assert.ok(!save.disabled)
})

test('missing or changed recipients need explicit selection even when a slug is reused', async () => {
  for (const state of ['missing','changed']) {
    const {panel,picker,save,ctx,writes} = setup(both,{state,target:state==='changed'?'home':'',options:[personal,other]})
    assert.match(panel.textContent,/Telegram не настроен/)
    assert.equal(picker.value,'')
    assert.ok(save.disabled)
    picker.set('home')
    assert.ok(!save.disabled)
    save.click()
    assert.ok(ctx.preview.textContent.includes(personal.label))
    picker.set('other')
    await ctx.preview.find('button').click()
    assert.deepEqual(writes,[['policy',{target:'channels',before:both,after:both,snapshot:'ticket',telegramTarget:'home'},'demo']])
  }
})

test('no bots: cannot enable Telegram but can remove a broken configuration', () => {
  const off = setup(['cli'],{state:'off',target:'',options:[]})
  assert.ok(off.toggle.disabled)
  assert.match(off.panel.textContent,/Нет доступных ботов/)
  const broken = setup(both,{state:'missing',target:'',options:[]})
  assert.ok(!broken.toggle.disabled)
  broken.toggle.set(false)
  assert.ok(!broken.save.disabled)
})

test('changing a local channel cannot silently select a replacement bot', async () => {
  for (const options of [[],[other]]) {
    const {panel,save,ctx,writes} = setup(both,{state:'changed',target:'',options})
    panel.find('input','dashboard').set(true)
    assert.ok(!save.disabled)
    save.click()
    await ctx.preview.find('button').click()
    assert.ok(!('telegramTarget' in writes[0][1]))
    assert.match(ctx.preview.textContent,/Без изменений/)
  }
})

test('read-only policies do not expose Telegram recipient details', () => {
  const {panel,toggle,picker,save} = setup(both,{state:'ready',target:'home',options:[personal]},false)
  assert.ok(toggle.disabled && !picker && !save)
  assert.ok(!panel.textContent.includes(personal.label))
})

test('a legacy server receives only the original channel policy fields', async () => {
  const {toggle,picker,save,ctx,writes} = setup(['cli'])
  assert.ok(!picker)
  toggle.set(true)
  save.click()
  await ctx.preview.find('button').click()
  assert.deepEqual(writes,[['policy',{target:'channels',before:['cli'],after:both,snapshot:'ticket'},'demo']])
})
