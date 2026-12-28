import { el, link, pill, box, sheet, icon, brand } from './dom.js'
import { pickWorkspace } from './inbox.js'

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

function confirmDecision(ctx, row, allow, label, details, card) {
  const error = el('small', {role:'alert'})
  const submit = el('button', {class:'primary', onclick:async () => {
    if (submit.disabled || !card.isConnected) return
    submit.disabled = true
    const checked = await ctx.checkInbox()
    const dialog = submit.closest('dialog')
    if (!dialog?.open) return
    if (!checked || !card.isConnected || ctx.queue.stale || error.textContent) return validate(true)
    const payload = {kind:row.kind, id:row.id, snapshot:row.snapshot, allow}
    try {
      const result = await ctx.post('decide', payload, row.ws)
      ctx.notify(states[result.status] || 'Решение записано')
    } catch (e) {
      ctx.notify(e.message)
    }
    if (submit.isConnected) {
      dialog.close()
      if (ctx.data.local) await ctx.refresh()
      else await ctx.checkInbox()
    }
  }}, label)
  function validate(failed = false) {
    if (submit.isConnected && (failed || !card.isConnected || ctx.queue.stale)) {
      submit.disabled = true
      error.textContent = 'Запрос изменился или недоступен. Закройте окно и проверьте карточку заново.'
    }
  }
  ctx.queue.validate = validate
  ctx.dialog(`${label} · ${row.workspaceName} · ${row.ws}`, div('stack', details, error, submit))
}

function request(ctx, row) {
  const pending = row.status === 'pending'
  const badge = pending ? `До ${time(row.until)}` : states[row.status] || row.status
  const fields = () => [
    ['Запрос', `${row.kind.toUpperCase()} #${row.id}`],
    row.op && ['Операция', row.op],
    row.server && ['Сервер Git', row.server],
    row.remote && ['Репозиторий', row.remote],
    row.where && ['Копия', row.where === 'job' ? 'Рабочая копия' : row.where === 'main' ? 'Основная папка' : row.where],
    row.branch && ['Ветка', row.branch],
    row.job && ['Работа', link(`#${row.job}`, 'job', row.ws, String(row.job))],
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
      confirmDecision(ctx, row, allow, label,
        [el('b', {}, row.title), el('pre', {}, row.detail), sheet(fields()), badge], card) }, label)
  }
  const space = ctx.spaces.find(s => s.slug === row.ws)
  const color = { pending: 'orange', denied: 'red', granted: 'green', used: 'green' }[row.status] || 'blue'
  const editable = ctx.writable && row.kind === 'git' && row.snapshot
  const result = row.status === 'used' ? results[row.result] || 'Результат неизвестен' : states[row.decision]
  const summary = [row.via, result !== badge && result].filter(Boolean).join(' · ')
  const card = el('article', { class: 'panel request' },
    div('flex wrap', link([space?.providerKey && el('span', { class: 'contour', title: space.provider,
      'aria-label': space.provider }, brand(space.providerKey)),
      `${row.workspaceName || space?.name || row.ws} · ${row.ws}`], 'overview', row.ws),
      row.created && el('time', {}, time(row.created)), el('span', { class: 'end' }, pill(badge, color))),
    el('h3', {}, row.title), row.detail && el('p', {}, row.detail),
    fold(`${row.kind.toUpperCase()} #${row.id} · Подробности`, sheet(fields())),
    row.kind === 'git' && link('Политики Git · '+row.ws,'policies',row.ws,'','textlink'),
    pending ? div('flex controls wrap', el('small', { class: 'grow' },
      row.reason || (editable ? 'Dashboard' : 'Режим чтения')),
      editable ? [decide(false), decide(true)] : null)
      : summary && el('small', {}, summary))
  return card
}

function inbox(ctx) {
  const history = ctx.item === 'history'
  const nav = el('nav', {class:'inbox-tabs'})
  const scope = div('inbox-scope flex wrap')
  const warning = el('p', {role:'alert', hidden:true}, 'Не удалось обновить очередь. Данные могут устареть. ',
    el('button', {onclick:()=>ctx.checkInbox()}, 'Повторить'))
  const list = div('stack')
  let cards = new Map()
  const queue = ctx.queue = {
    error() {
      queue.stale = true
      warning.hidden = false
      for (const b of list.querySelectorAll('button')) b.disabled = true
      queue.validate?.()
    },
    update({data, writable}) {
      const active = data.requests.filter(r => r.status === 'pending').sort((a,b) =>
        Date.parse(a.created) - Date.parse(b.created))
      const past = data.requests.filter(r => r.status !== 'pending')
      const spaces = data.spaces || ctx.spaces
      const selected = spaces.find(s => s.slug === ctx.ws) || (spaces.length === 1 && spaces[0])
      const events = selected ? link(`Уведомления · ${selected.unread}`, 'events', selected.slug) :
        spaces.length > 0 && el('a', {href:'#', onclick:event=>{
          event.preventDefault()
          pickWorkspace(ctx,'events',spaces)
        }}, 'Уведомления')
      const anchor = window.scrollY > 0 && [...list.children].find(node => node.getBoundingClientRect().bottom > 0)
      const top = anchor && anchor.getBoundingClientRect().top
      nav.replaceChildren(link(`Активные · ${active.length}`, 'inbox', ctx.ws, '', history ? '' : 'active'),
        link(`История · ${past.length}`, 'inbox', ctx.ws, 'history', history ? 'active' : ''))
      if (events) nav.append(events)
      const note = selected ? `Уведомления только для ${selected.name} · ${selected.slug}.` :
        'Для уведомлений выберите воркспейс.'
      scope.replaceChildren(el('small',{},data.local ?
        `Общая очередь недоступна. Показаны согласования только для ${ctx.ws}. ${note}` :
        `Согласования всех доступных воркспейсов. ${note}`))
      if (data.local && spaces.length > 1) scope.append(el('button',{
        onclick:()=>pickWorkspace(ctx,'inbox',spaces)},'Сменить воркспейс'))
      const next = new Map()
      const shown = history ? past : active
      const changedAccess = ctx.writable !== writable
      if (changedAccess && ctx.roleBadge) {
        ctx.roleBadge.className = writable ? 'pill orange' : 'pill muted'
        ctx.roleBadge.textContent = writable ? 'Владелец' : 'Чтение'
      }
      ctx.data = data
      ctx.writable = writable
      // Keep a card (and any confirmation attached to it) only for the
      // exact same preview, including workspace, binding and server ticket.
      for (const row of shown) {
        const key = JSON.stringify([row.ws,row.kind,row.id])
        const old = cards.get(key)
        const preview = JSON.stringify(row)
        const same = old && !changedAccess && old.preview === preview
        const card = same ? old.card : request(ctx,row)
        if (!same && old?.card.querySelector('details').open) card.querySelector('details').open = true
        next.set(key,{card,preview})
      }
      for (const [key,{card}] of cards) if (next.get(key)?.card !== card) card.remove()
      if (!shown.length) list.replaceChildren(history ? 'История пуста' : 'Нет ожидающих запросов')
      else {
        if (!cards.size) list.replaceChildren()
        let before = list.firstChild
        for (const {card} of next.values()) {
          if (card !== before) list.insertBefore(card,before)
          before = card.nextSibling
        }
      }
      cards = next
      if (queue.stale) for (const b of list.querySelectorAll('button')) b.disabled = false
      queue.stale = false
      warning.hidden = true
      queue.validate?.()
      if (anchor?.isConnected) window.scrollBy(0,anchor.getBoundingClientRect().top - top)
    },
  }
  queue.update(ctx)
  return div('inbox',nav,scope,warning,list)
}

// Desktop embeds may focus a native select without displaying its system popup.
function policyChoice(title, options, initial, onChange, placeholder = '') {
  const caption = el('span', {})
  const trigger = el('summary', {'aria-label':title}, caption)
  const buttons = options.map(([value,label])=>el('button', {
    type:'button', value, onclick:()=>{
      choose(value)
      close()
      onChange?.()
    },
  }, label))
  const menu = el('details', {class:'switch policy-choice', onkeydown:event=>{
    if (event.key === 'Escape' && menu.open) {
      event.preventDefault()
      event.stopPropagation()
      close()
    }
  }}, trigger, div('panel',buttons))
  function close() {
    menu.open = false
    trigger.focus()
  }
  function choose(value) {
    menu.value = value
    caption.textContent = options.find(([id])=>id === value)?.[1] || placeholder
    for (const button of buttons) button.setAttribute('aria-pressed',String(button.value === value))
  }
  choose(initial)
  return {node:div('policy-field',el('small',{},title),menu), get value(){return menu.value},
    choose, lock(){menu.open=false;menu.inert=true}}
}

function editLevel(ctx, row, target, scope) {
  const select=policyChoice('Новый уровень',Object.entries(levels),row.level,
    ()=>{save.disabled=select.value===row.level})
  const save=el('button',{class:'primary',disabled:true,onclick:async()=>{
    if(save.disabled || select.value===row.level) return
    save.disabled=true
    select.lock()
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
    select.node,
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
  const where = policyChoice('Расположение', [
    ['job','Рабочая копия'], ['main','Основная папка'], ['any','Без расположения'],
  ],current?.where || 'job')
  const branch = field('branch', 'Ветка')
  branch.required = true
  const fieldLabel=(label,input)=>el('label',{},el('small',{},label),input)
  const remote=field('remote','Проект/репозиторий')
  remote.setAttribute('list','known-remotes')
  return el('div', {}, el('form', { class: 'policy-search', onsubmit: event => {
    event.preventDefault()
    const fields = Object.fromEntries(new FormData(event.currentTarget))
    ctx.go(ctx.page, ctx.ws, JSON.stringify({...fields,where:where.value}))
  } }, fieldLabel('Сервер Git',field('server','Любой')),fieldLabel('Репозиторий',remote),
  el('datalist',{id:'known-remotes'},ctx.data.repos.map(r=>el('option',{value:r.remote}))),
  fieldLabel('Ветка',branch),where.node,
  div('flex wrap policy-search-actions',current && link('Сбросить',ctx.page,ctx.ws,'','textlink'),
    el('button', { type: 'submit' }, 'Проверить правила'))),
  current ? [el('h3', {}, `Git · ${current.branch}`), box(...current.rows.map(row => operation(ctx, row))),
    el('h3', {}, 'Git · базовые уровни')] : null)
}

function overrides(ctx,ops,target,scope) {
  return Object.entries(ops).map(([op,level]) => operation(ctx,{op,title:op,level,source:null},target,scope))
}

function channels(ctx) {
  const {ws} = ctx
  const command = `jwu -W ${ws} git channels`
  const {channels:before, channelEditor:snapshot} = ctx.data
  const editable = ctx.writable && typeof snapshot === 'string' && snapshot.length > 0
  const telegram = editable && ctx.data.telegram
  const options = telegram?.options || []
  const current = telegram?.state === 'ready' && options.find(o=>o.slug === telegram.target)
  const names = {cli:'Терминал', dashboard:'Dashboard', telegram:'Telegram'}
  const format = items => items.map(id=>names[id] || id).join(', ')
  const inputs = Object.keys(names).map(value=>el('input',{
    type:'checkbox', value, checked:before.includes(value), onchange:validate,
    disabled:!editable || (value === 'telegram' && telegram && !options.length && !before.includes(value)),
  }))
  const selected = () => inputs.filter(input=>input.checked).map(input=>input.value)
  const recipient = policyChoice('Личный бот и получатель',options.map(o=>[o.slug,o.label]),
    current?.slug || '',validate,'Выберите получателя')
  const unconfigured = telegram && before.includes('telegram') && !current
  const error = el('small',{role:'alert',hidden:true},'Оставьте хотя бы один локальный канал: Терминал или Dashboard.')
  const save = el('button',{disabled:true,onclick:preview},'Изменить каналы')
  function validate(event) {
    const after = selected()
    const enabled = !!telegram && after.includes('telegram')
    recipient.node.hidden = !enabled || !options.length
    if (enabled && event?.target.value === 'telegram' && options.length === 1) recipient.choose(options[0].slug)
    const changed = after.length !== before.length || after.some(id=>!before.includes(id)) ||
      (enabled && recipient.value && recipient.value !== current?.slug)
    error.hidden = after.includes('cli') || after.includes('dashboard')
    save.disabled = !editable || !error.hidden || !changed || (enabled && !recipient.value && !unconfigured)
  }
  validate()
  function preview() {
    validate()
    if (save.disabled || !ctx.isCurrent()) return
    const after = selected()
    const payload = {target:'channels',before,after,snapshot}
    const details = [['Воркспейс',`${ctx.current.name} · ${ws}`],['Сейчас',format(before)]]
    if (telegram && before.includes('telegram')) details.push(['Telegram сейчас',current?.label || 'Не настроен'])
    details.push(['После изменения',format(after)])
    if (telegram) {
      if (!after.includes('telegram')) payload.telegramTarget = ''
      else if (recipient.value) payload.telegramTarget = recipient.value
      else details.push(['Telegram после изменения','Без изменений: получатель не настроен'])
      if (payload.telegramTarget) details.push(['Будущие Git-запросы в Telegram',options.find(o=>o.slug===recipient.value).label])
    }
    const submit = el('button',{class:'primary',onclick:async()=>{
      if (submit.disabled || !ctx.isCurrent() || !submit.closest('dialog')?.open) return
      submit.disabled = save.disabled = true
      recipient.lock()
      for (const input of inputs) input.disabled = true
      let message
      try {
        const result = await ctx.post('policy',payload,ws)
        if (!result.ok || !Array.isArray(result.channels)) throw Error()
        message = `Каналы Git · ${ws}: ${format(result.channels)}`
      } catch {
        message = 'Изменение каналов не подтверждено. Сверьте текущие настройки перед повтором.'
      }
      if (ctx.isCurrent() && save.isConnected) {
        ctx.notify(message)
        submit.closest('dialog')?.close()
        await ctx.refresh()
      }
    }},'Сохранить каналы')
    ctx.dialog('Изменить каналы Git?',div('stack',
      sheet(details),
      telegram && (payload.telegramTarget || before.includes('telegram')) &&
        div('brief','После смены получателя или отключения Telegram кнопки в прежних сообщениях станут недействительными.'),
      div('brief','При включённом Dashboard подтверждать Git-запросы смогут все клиенты и плагины с доступом к административному серверу. Изменение каналов само по себе не одобряет запросы.'),
      submit))
  }
  return el('section',{class:'panel stack git-channels'},el('h3',{},'Где подтверждать Git-запросы'),
    div('flex wrap',inputs.map(input=>el('label',{class:'check'},input,names[input.value]))),
    telegram ? [
      unconfigured && el('small',{},telegram.state === 'changed'
        ? 'Сейчас Telegram не настроен: бот или чат изменился.'
        : 'Сейчас Telegram не настроен: получатель не выбран.'),
      options.length ? recipient.node : el('small',{},'Нет доступных ботов. Настройте личного бота и чат Telegram в терминале, затем обновите страницу.'),
    ] : el('small',{},'Telegram использует текущий маршрут. Чтобы включить или настроить бота, откройте настройки в терминале.'),
    editable ? [error,save] : [
      el('small',{},'Просмотр в терминале: ',el('code',{},command)),
      el('small',{},'Владелец может заменить набор каналов: ',el('code',{},`${command} --set cli,dashboard`)),
      el('small',{},'Добавить Telegram к текущим каналам: ',el('code',{},`${command} --add telegram`)),
    ])
}

function policies(ctx) {
  const d = ctx.data
  return el('div', {}, el('h2', {}, `Права · ${ctx.current?.name || ctx.ws}`),
    channels(ctx),
    muted(`Защита Git ${d.guard ? 'включена' : 'выключена'} · Базовые уровни воркспейса`),
    check(ctx),
    box(...d.operations.map(row => operation(ctx, row,'workspace','Базовый уровень воркспейса'))),
    muted('Приоритет: правила репозитория → правила воркспейса → операции репозитория → базовые уровни.'),
    link('Согласования', 'inbox', ctx.ws, '', 'textlink'),
    fold('Параметры допуска Git', sheet([['Срок запроса', `${d.request_ttl} с`],
      ['Срок допуска', `${d.grant_ttl} с`], ['Привязка', d.bind]])),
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
