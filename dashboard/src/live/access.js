import { el, link, pill, box, sheet, icon, brand } from './dom.js'

const levels = { allow: 'Разрешено', ask: 'Спросить', grant: 'Допуск', deny: 'Запрещено' }
const colors = { allow: 'green', ask: 'blue', grant: 'orange', deny: 'red' }
const states = {
  granted: 'Разрешено', denied: 'Отклонено', expired: 'Срок истёк',
  revoked: 'Канал отключён', used: 'Допуск использован', pending: 'Ожидает решения',
  dropped: 'Запрос снят',
}
const results = { success: 'Успешно', failed: 'Ошибка', unchanged: 'Без изменений' }
const div = (name, ...children) => el('div', { class: name }, ...children)
const muted = (message) => el('p', { class: 'muted' }, message)
const time = (value) => new Date(value).toLocaleString('ru-RU')
const level = (value) => pill(levels[value] || value, colors[value])
const fold = (title, ...content) => el('details', { class: 'fold' }, el('summary', {}, title), content)
const lock = 'M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3 M12 15v2'
const pencil = 'M15 5l4 4 M4 16L17 3a2 2 0 0 1 3 0l1 1a2 2 0 0 1 0 3L8 20l-5 1z'

function policyButton(label, edit) {
  const glyph = icon(edit ? pencil : lock)
  glyph.removeAttribute('class')
  glyph.setAttribute('stroke-width', '1.7')
  glyph.setAttribute('width', '16')
  glyph.setAttribute('height', '16')
  return el('button', { title: label, 'aria-label': label, disabled: !edit, onclick: edit }, glyph)
}

function confirm(ctx, title, details, label, action, payload) {
  const button = el('button', { class: 'primary', onclick: async () => {
    button.disabled = true
    try {
      const result = await ctx.post(action, payload)
      button.closest('dialog')?.close()
      ctx.notify(action === 'policy' ? 'Политика изменена' : states[result.status] || 'Решение записано')
      await ctx.refresh()
    } catch (error) {
      button.closest('dialog')?.close()
      ctx.notify(error.message)
      await ctx.refresh()
    }
  } }, label)
  ctx.dialog(title, div('stack', details, button))
}

function request(ctx, row) {
  const pending = row.status === 'pending'
  const badge = pending ? `До ${time(row.until)}` : states[row.status] || row.status
  const fields = [
    ['Запрос', `${row.kind.toUpperCase()} #${row.id}`],
    row.op && ['Операция', row.op],
    row.remote && ['Репозиторий', row.remote],
    row.branch && ['Ветка', row.branch],
    row.job && ['Работа', link(`#${row.job}`, 'job', ctx.ws, String(row.job))],
    row.head && ['HEAD', row.head],
    pending && row.rule && ['Правило Git', row.rule],
    pending && row.binding && ['Привязка', row.binding],
    pending && row.ttl && ['Разовый допуск', `${row.ttl} с после решения. Исполнение отдельно.`],
    !pending && ['Решение', states[row.decision] || 'Нет решения'],
    row.via && ['Канал', row.via],
    !pending && row.until && ['Срок', time(row.until)],
    !pending && ['Исполнение', row.status === 'used'
      ? results[row.result] || 'Результат неизвестен' : 'Нет записи об использовании допуска'],
  ].filter(Boolean)
  const decide = (allow) => {
    const label = allow ? 'Разрешить' : 'Отклонить'
    return el('button', { class: allow ? 'primary' : 'red', onclick: () =>
      confirm(ctx, `${label} · ${ctx.ws}`, [el('b', {}, row.title), el('pre', {}, row.detail), sheet(fields), badge],
        label, 'decide', { kind: row.kind, id: row.id, snapshot: row.snapshot, allow }) }, label)
  }
  const space = ctx.current
  const color = { pending: 'orange', denied: 'red', granted: 'green', used: 'green' }[row.status] || 'blue'
  const editable = ctx.writable && row.snapshot
  const result = row.status === 'used' ? results[row.result] || 'Результат неизвестен' : states[row.decision]
  const summary = [row.via, result !== badge && result].filter(Boolean).join(' · ')
  return el('article', { class: 'panel request' },
    div('flex wrap', link([space?.providerKey && el('span', { class: 'contour', title: space.provider,
      'aria-label': space.provider }, brand(space.providerKey)),
      space?.name || ctx.ws], 'overview', ctx.ws),
      row.created && el('time', {}, time(row.created)), el('span', { class: 'end' }, pill(badge, color))),
    el('h3', {}, row.title), row.detail && el('p', {}, row.detail),
    fold(`${row.kind.toUpperCase()} #${row.id} · Подробности`, sheet(fields)),
    pending ? div('flex controls wrap', el('small', { class: 'grow' },
      row.reason || (editable ? 'Dashboard' : 'Режим чтения')),
      editable ? [decide(false), decide(true)] : null)
      : summary && el('small', {}, summary))
}

function inbox(ctx) {
  const history = ctx.item === 'history'
  const rows = ctx.data.requests
  const active = rows.filter(r => r.status === 'pending').sort((a,b) =>
    Date.parse(a.created) - Date.parse(b.created))
  const past = rows.filter(r => r.status !== 'pending')
  const shown = history ? past : active
  return el('div', {}, el('nav', {},
    link(`Активные · ${active.length}`, 'inbox', ctx.ws, '', history ? '' : 'active'),
    link(`История · ${past.length}`, 'inbox', ctx.ws, 'history', history ? 'active' : '')),
    div('stack', shown.length ? shown.map(r => request(ctx, r)) : history ? 'История пуста' : 'Нет ожидающих запросов'))
}

function editLevel(ctx, row, target, scope) {
  const select=el('select',{'aria-label':'Новый уровень',onchange:()=>{save.disabled=select.value===row.level}},
    Object.entries(levels).map(([value,label])=>el('option',{value},label)))
  select.value=row.level
  const save=el('button',{class:'primary',disabled:true,onclick:async()=>{
    if(save.disabled || select.value===row.level) return
    save.disabled=select.disabled=true
    try {
      await ctx.post('policy',{target,op:row.op,before:row.level,after:select.value,snapshot:ctx.data.editor})
      ctx.notify(`Сохранено: ${row.title} · ${levels[select.value]}`)
    } catch {
      ctx.notify('Сохранение не подтверждено. Сверьте текущий уровень перед повтором.')
    }
    save.closest('dialog')?.close()
    await ctx.refresh()
  }},'Сохранить')
  ctx.dialog(`Git · ${row.title}`,div('stack',
    sheet([['Воркспейс',ctx.ws],['Область',scope],['Сейчас',levels[row.level]]]),
    el('label',{},'Новый уровень',select),
    muted('Изменится только эта операция. Более приоритетные правила сохранятся.'),
    save))
}

function operation(ctx, row, target, scope) {
  const editor=ctx.writable && ctx.data.editor && target
  const edit = () => confirm(ctx, `Запретить · ${row.op}`, [
    sheet([['Воркспейс', ctx.ws], ['Операция', row.title], ['Сейчас', levels[row.level]],
      ['После изменения', levels.deny]]),
    div('brief', 'Изменится базовый уровень для всех веток, где нет более приоритетного правила. ' +
      'Зависимые операции наследуют запрет, если у них нет своего правила. Настройки репозиториев и допуски сохранятся.'),
  ], 'Запретить', 'policy', row.preview)
  const editable = ctx.writable && row.preview
  return div('row policy',
    el('span', { class: 'grow' }, el('b', {}, row.title), row.source!==null && el('small', {}, row.source || `Воркспейс ${ctx.ws} · ${row.op}`)),
    level(row.level), editor ? policyButton(`Изменить: ${row.title}`,()=>editLevel(ctx,row,target,scope))
      : editable ? policyButton(`Запретить: ${row.title}`, edit)
      : policyButton(`${row.title}: только чтение`))
}

function check(ctx) {
  const current = ctx.data.effective
  const field = (name, label) => el('input', {
    type: 'search', class: 'grow', name, value: current?.[name] || '', placeholder: label, 'aria-label': label, maxlength: '500',
  })
  const where = el('select', { name: 'where', 'aria-label': 'Расположение' },
    el('option', { value: 'job' }, 'Рабочая копия'), el('option', { value: 'main' }, 'Основная папка'),
    el('option', { value: 'any' }, 'Без расположения'))
  where.value = current?.where || 'job'
  const branch = field('branch', 'Ветка')
  branch.required = true
  const fieldLabel=(label,input)=>el('label',{},el('small',{},label),input)
  const remote=field('remote','Проект/репозиторий')
  remote.setAttribute('list','known-remotes')
  return el('div', {}, el('form', { class: 'policy-search', onsubmit: event => {
    event.preventDefault()
    ctx.go(ctx.page, ctx.ws, JSON.stringify(Object.fromEntries(new FormData(event.currentTarget))))
  } }, fieldLabel('Сервер Git',field('server','Любой')),fieldLabel('Репозиторий',remote),
  el('datalist',{id:'known-remotes'},ctx.data.repos.map(r=>el('option',{value:r.remote}))),
  fieldLabel('Ветка',branch),fieldLabel('Расположение',where),
  div('flex wrap policy-search-actions',current && link('Сбросить',ctx.page,ctx.ws,'','textlink'),
    el('button', { type: 'submit' }, 'Проверить правила'))),
  current ? [el('h3', {}, `Git · ${current.branch}`), box(...current.rows.map(row => operation(ctx, row))),
    el('h3', {}, 'Git · базовые уровни')] : null)
}

function overrides(ctx,ops,target,scope) {
  return Object.entries(ops).map(([op,level]) => operation(ctx,{op,title:op,level,source:null},target,scope))
}

function policies(ctx) {
  const d = ctx.data
  return el('div', {}, el('h2', {}, `Права · ${ctx.current?.name || ctx.ws}`),
    muted(`Защита Git ${d.guard ? 'включена' : 'выключена'} · Базовые уровни воркспейса`),
    check(ctx),
    box(...d.operations.map(row => operation(ctx, row,'workspace','Базовый уровень воркспейса'))),
    muted('Приоритет: правила репозитория → правила воркспейса → операции репозитория → базовые уровни.'),
    link('Согласования', 'inbox', ctx.ws, '', 'textlink'),
    fold('Параметры допуска Git', sheet([['Каналы', d.channels.join(', ')],
      ['Срок запроса', `${d.request_ttl} с`], ['Срок допуска', `${d.grant_ttl} с`], ['Привязка', d.bind]])),
    div('stack policy-groups', d.rules.map((r,i) => box(div('policy-heading',
      el('b', {}, `${r.scope} · ${r.name}${r.enabled ? '' : ' · выключено'}`),
      el('small',{},`Ветки: ${r.branch} · ключ: ${r.key} · где: ${r.where === 'any' ? 'везде' : r.where}`)),
      ...overrides(ctx,r.ops,`rule:${i}`,`${r.scope} · ${r.name} · ${r.branch} · ${r.key} · ${r.where}`))),
    d.repos.map((r,i) => box(div('policy-heading', el('b', {}, r.remote), el('small',{},`Защита Git: ${r.guard == null
      ? 'наследуется' : r.guard ? 'включена' : 'выключена'}`)), ...overrides(ctx,r.ops,`repo:${i}`,r.remote)))),
    el('h3', {}, 'SSH · правила стендов'),
    d.ssh.length ? box(...d.ssh.map(r => div('row policy', el('span', { class: 'grow' },
      `${r.server} · ${r.action} ${r.kind} ${r.target}`), level(r.level),
      policyButton(`${r.server}: только чтение`)))) : muted('Правил SSH нет'))
}

export function render(ctx) {
  return ctx.page === 'inbox' ? inbox(ctx) : policies(ctx)
}
