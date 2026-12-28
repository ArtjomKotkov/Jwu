import {el, link, pill, box, sheet, icon, brand} from './dom.js'
import {verdict} from './board.js'

const labels = new Map(Object.entries({
  active: 'В работе', paused: 'Пауза', done: 'Завершена', cancelled: 'Отменена', pending: 'Ожидает',
  todo: 'К выполнению', doing: 'В работе', review: 'Проверка', blocked: 'Зависит',
  waiting_owner: 'Ждёт решения', dropped: 'Отменено', phase: 'Этап', summary: 'Итог',
  decision: 'Решение', warning: 'Предупреждение', remark: 'Замечание', note: 'Заметка',
  'test-fail': 'Ошибка проверки', 'test-pass': 'Проверка прошла', blocker: 'Блокер',
  constraint: 'Ограничение', bug: 'Ошибка', 'bug-resolved': 'Исправлено', next: 'Дальше',
  worktree: 'Рабочая копия', port: 'Порт', path: 'Путь', report: 'Отчёт',
  main: 'Основной исполнитель', owner: 'Владелец', tests: 'Тесты', build: 'Сборка',
  browser: 'Браузер', screenshot: 'Снимок экрана', stand: 'Стенд',
}))
const name = key => labels.get(key) || key
const color = key => {
  if (['done', 'test-pass', 'bug-resolved'].includes(key)) return 'green'
  if (['paused', 'waiting_owner', 'warning', 'review'].includes(key)) return 'orange'
  if (['blocker', 'test-fail', 'bug'].includes(key)) return 'red'
  return ['todo', 'blocked', 'cancelled', 'dropped'].includes(key) ? 'muted' : 'blue'
}
const div = (cls, ...nodes) => el('div', {class: cls}, ...nodes)
const title = (...nodes) => el('h2', {}, ...nodes)
const button = (label, onclick, cls = '') => el('button', {type: 'button', class: cls, onclick}, label)
const lines = values => values.length ? div('', values.map(v => div('', v))) : 'Нет'
const clock = new Intl.DateTimeFormat('ru-RU', {hour:'2-digit', minute:'2-digit'})
const day = new Intl.DateTimeFormat('ru-RU', {day:'2-digit', month:'2-digit'})
function stamp(value, showTime = false) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return el('time', {}, value)
  const today = date.toDateString() === new Date().toDateString()
  return el('time', {datetime:value, title:date.toLocaleString('ru-RU')},
    today ? clock.format(date) : day.format(date), !today && showTime ? [el('br'), clock.format(date)] : null)
}
const jobLink = (ws, id) => link(`#${id}`, 'job', ws, String(id), 'blue')
const stepState = key => key === 'done' ? 'Готово' : name(key)

function journalList(items) {
  const prompt = 'Поиск по журналу'
  const query = el('input', {class:'grow', type:'search', placeholder:prompt, id:'query', 'aria-label':prompt})
  const state = item => item.status || item.kind
  const states = new Set(items.map(state))
  const filter = el('select', {id:'status', 'aria-label':'Статус записи'},
    el('option', {value:''}, 'Все статусы'),
    [...states].map(k => el('option', {value:k}, stepState(k))))
  const list = el('section', {class:'panel compact', id:'journal'})
  function update() {
    const term = query.value.trim().toLowerCase()
    const matches = items.filter(row => {
      if (filter.value && state(row) !== filter.value) return false
      return [row.text, row.suite, row.branch, row.time, row.status, name(row.kind), stepState(state(row))]
        .join(' ').toLowerCase().includes(term)
    })
    list.replaceChildren(...(matches.length ? matches.map(journalRow) : [div('row', 'Нет подходящих записей')]))
  }
  query.addEventListener('input', update)
  filter.addEventListener('change', update)
  update()
  return div('', div('flex tools', query, filter), list)
}

function chatAction(ctx, job) {
  if (job.status !== 'active') return null
  if (ctx.page === 'job' && ctx.data.chat && globalThis.location?.protocol!=='about:' && globalThis.window?.opencode?.postMessage) {
    return button('Перейти в чат', () => window.opencode.postMessage({type:'jwu.openSession', sessionId:ctx.data.chat}), 'job-chat')
  }
  if (job.assignment === 'assigned' || job.chatAvailable) {
    return button('Перейти в чат', () => ctx.openJobChat(job), 'job-chat')
  }
  return button('Как назначить чат', () => ctx.transferHelp(job), 'job-chat')
}

const prLabel = pr => `${pr.repo}#${pr.number}`
function jobCard(ctx, job) {
  const refs = [job.task, ...(job.prs || []).map(prLabel)].filter(Boolean)
  const time = job.last_time || job.updated
  return el('article', {class:'panel job-card'},
    link([
      div('flex space job-head', el('code', {}, `#${job.id}`), pill(name(job.status), color(job.status))),
      el('h3', {}, job.title || 'Без названия'),
      refs.length ? div('job-refs', refs.join(' · ')) : null,
      job.branch ? el('code', {class:'job-branch'}, job.branch) : null,
      job.plans?.map(p => div('job-plan', p.label || `План: ${p.title}`)),
      div('job-last', job.last || 'Нет записей'), time ? stamp(time) : null,
    ], 'job', ctx.ws, String(job.id), 'job-link'), chatAction(ctx, job))
}

function jobsPage(ctx) {
  const query = el('input', {class:'grow', type:'search', 'aria-label':'Поиск работ',
    placeholder:'Номер, название, задача, PR, ветка или план'})
  const filter = el('select', {id:'filter', 'aria-label':'Статус остальных работ'},
    el('option', {value:''}, 'Все статусы'), el('option', {value:'paused'}, 'Пауза'),
    el('option', {value:'done'}, 'Завершены'), el('option', {value:'cancelled'}, 'Отменены'))
  const timestamp = job => Date.parse(job.last_time || job.updated) || 0
  const jobs = [...ctx.data.jobs].sort((a,b) => timestamp(b) - timestamp(a) || b.id - a.id)
  const batch = 12
  const list = div('')
  list.id = 'list'
  function group(label, items, open, limit = items.length) {
    const grid = div('jobs-grid')
    let shown = 0
    function append() {
      const next = items.slice(shown, shown + limit)
      grid.append(...next.map(job => jobCard(ctx, job)))
      shown += next.length
      more.hidden = shown >= items.length
    }
    const more = button('Показать ещё', append, 'jobs-more')
    append()
    return el('details', {class:'jobs-group', open}, el('summary', {}, `${label} · ${items.length}`),
      items.length ? grid : div('row', 'Работ не найдено'), more)
  }
  function update() {
    const term = query.value.trim().toLowerCase()
    const matches = jobs.filter(job => !term || [
      `#${job.id}`, job.title, job.task, job.branch, job.last, job.assignee, name(job.status),
      ...(job.prs || []).map(prLabel), ...(job.plans || []).flatMap(p => [p.key, p.title]),
    ].join(' ').toLowerCase().includes(term))
    const active = matches.filter(job => job.status === 'active')
    const others = matches.filter(job => job.status !== 'active' && (!filter.value || job.status === filter.value))
    list.replaceChildren(group('Активные', active, true),
      group('Остальные', others, Boolean(filter.value || (term && others.length)), batch))
  }
  query.addEventListener('input', () => {
    if (query.value.trim()) filter.value = ''
    update()
  })
  filter.addEventListener('change', update)
  update()
  return div('jobs', div('flex tools', query, filter), list)
}

function workRow(ws, job) {
  const row = link('', 'job', ws, String(job.id), 'row work')
  row.replaceChildren(el('code', {}, `#${job.id}`),
    el('span', {class: 'grow'}, job.title || job.task || 'Без названия', el('small', {}, job.last)),
    el('code', {class: 'hide'}, job.task), pill(name(job.status), color(job.status)), stamp(job.last_time || job.updated), ' ›')
  return row
}

function reopenHelp(ws, job) {
  if (!['paused', 'cancelled'].includes(job.status) || !['assigned', 'unassigned'].includes(job.assignment)) return null
  if (!/^[a-z0-9][a-z0-9._-]*$/.test(ws) || !Number.isSafeInteger(job.id) || job.id < 1) return null
  const command = text => el('code', {style:'display:block;overflow-wrap:anywhere'}, text)
  const cli = `jwu -W ${ws} job`
  return div('brief',
    el('b', {}, `Как продолжить работу №${job.id}`),
    el('p', {}, 'В отдельном терминале владельца выберите существующий чат. Остановите прежние записи и подтвердите возобновление с назначением. Номер, файлы и журнал сохранятся.'),
    command(`${cli} transfer ${job.id} --choose`),
    el('p', {}, `После передачи в выбранном чате: «Продолжи работу №${job.id} в ${ws}».`))
}

function confirmReopen(ctx, job) {
  const submit = button('Возобновить работу', async () => {
    submit.disabled = true
    try {
      await ctx.post('reopen', {job_id: job.id, lifecycle_token: job.lifecycle_token, user_approved: true})
    } catch (error) {
      submit.disabled = false
      ctx.notify(error.message)
      return
    }
    submit.closest('dialog')?.close()
    ctx.notify(`Работа #${job.id} возобновлена`)
    await ctx.refresh()
  }, 'primary')
  ctx.dialog(`Продолжить работу · #${job.id}`, div('', title(job.title),
    sheet([['Воркспейс', ctx.ws], ['Статус', name(job.status)], ['Последнее', job.last || 'Нет записей']]),
    div('brief', 'Статус изменится на «В работе». Номер и журнал сохранятся. Чат не назначается.'),
    submit))
}

function pullRequest(ws, {repo, number, snapshot}, provider) {
  const label = `${repo} #${number}`
  if (!snapshot) return label
  return div('', link([brand(provider==='jira'?'bitbucket':provider==='github'?'github':'git'), label], 'pr', ws, snapshot.id, 'textlink'), ' · ', snapshot.status,
    verdict(snapshot.ai),
    snapshot.ci.map(c => el('small', {}, `${c.name} · ${c.state==='SUCCESSFUL'?'✓':c.state}`)),
    snapshot.warning ? el('small', {class: 'orange'}, snapshot.warning) : null,
    snapshot.tests ? el('small', {}, snapshot.tests) : null,
    snapshot.reviewers.map(r => el('small', {}, [r.name, r.status].filter(Boolean).join(' · '))))
}

function avatar(name) {
  if (!name) return icon('M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0 M4 21a8 8 0 0 1 16 0')
  const k = Array.from(name).reduce((n, c) => (n * 31 + c.codePointAt(0)) % 4, 0)
  const image = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
  image.setAttribute('viewBox', '0 0 32 32')
  image.setAttribute('aria-hidden', 'true')
  function add(tag, attrs) {
    const node = document.createElementNS(image.namespaceURI, tag)
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value)
    image.append(node)
  }
  add('rect', {width:32,height:32,fill:['#e5ceff','#bfe8d7','#f8dcb7','#bed5fa'][k]})
  add('circle', {cx:16,cy:34,r:12,fill:['#7a4ab6','#38735a','#ae581e','#284782'][k]})
  add('rect', {x:8,y:5,width:16,height:19,rx:8,fill:'#efb88f'})
  add('path', {fill:['#493234','#533821','#b65a34','#27282c'][k],d:'M7 15Q5 2 16 3Q27 2 25 14L20 9Q15 13 7 12Z'})
  for (const cx of [13,19]) add('circle', {cx,cy:15,r:1})
  add('path', {d:'M13 19q3 3 6 0',fill:'none',stroke:'#79391f'})
  if (k === 1) add('path', {d:'M9 14h6v3H9zM17 14h6v3h-6zM15 15h2',fill:'none',stroke:'#333'})
  return image
}

function owner(job) {
  const text = job.assignee || assignment(job)
  const image = avatar(job.assignee)
  return el('span', {class:'owner'}, image, el('span', {},
    el('small', {}, job.assignee ? 'Исполнитель задачи' : 'Исполнитель'), text))
}

function journalRow(entry) {
  const key = entry.status || entry.kind
  const heading = entry.suite || entry.branch || name(entry.kind)
  return div('entry', stamp(entry.time, true), div('', div('flex', el('b', {}, heading),
    pill(stepState(key), color(key))), el('p', {}, entry.text)))
}

function jobPage(ctx) {
  const {data: {job}, ws} = ctx
  const copies = job.resources.filter(r => r.kind === 'worktree' && !r.removed)
  const last = job.journal[0]
  const rows = [
    ['Планы', job.plans.length ? lines(job.plans.map(p => link(`${p.label} · ${p.title}`, 'plan', ws, p.key, 'blue'))) : 'Нет привязки'],
    ['Рабочая копия', lines(copies.map(r => el('code', {}, r.ref)))],
    ['Последнее', last ? [stamp(last.time), ' · ', job.last] : 'Нет записей'],
  ]
  if (job.assignee) rows.unshift(['Назначение работы', assignment(job)])
  if (job.blocker.length) rows.unshift(['Блокер', div('orange', lines(job.blocker))])
  if (job.next_action.length) rows.push(['Дальше по журналу', lines(job.next_action)])
  const actions = [chatAction(ctx, job)].filter(Boolean)
  if (ctx.writable && job.assignment === 'manual' && job.lifecycle_token) actions.push(button('Продолжить', () => confirmReopen(ctx, job), 'primary'))
  const provider = ctx.data.provider
  const source = {jira:'Jira',github:'GitHub',local:'Локально'}[provider]
  const heading = el('h3', {}, job.title || job.task || 'Без названия')
  heading.style.margin = '8px 0'
  return div('', el('section', {class: 'panel'},
    div('flex space wrap', el('code', {}, `#${job.id}`), pill(name(job.status), color(job.status))),
    heading, job.description ? el('p', {class:'about'}, job.description) : null,
    div('flex space wrap', owner(job),
      job.task ? link([el('span', {class:'contour', title:source, 'aria-label':source}, brand(provider)),
        job.task], 'task', ws, job.task, 'internal') : null),
    job.result.length ? div('brief', el('small', {}, 'Краткий итог'), job.result[0]) : null,
    sheet(rows), reopenHelp(ws, job), actions.length ? div('flex wrap tools', actions) : null),
  el('details', {class: 'panel fold'}, el('summary', {}, 'Ресурсы · ', String(job.resources.length)),
    div('', job.resources.length ? job.resources.map(r => div('row',
    el('span', {class: 'grow'}, name(r.kind), el('small', {}, [r.ref, r.branch].filter(Boolean).join(' · '))),
    r.status || r.removed ? pill(r.status || 'Регистрация снята', 'muted') : null)) : div('row', 'Нет зарегистрированных ресурсов'))),
  job.checks.length ? el('details', {class: 'panel fold'}, el('summary', {}, 'Проверки из журнала'),
    div('', job.checks.map(c => div('row', pill(name(c.kind), color(c.kind)), c.text)),
      el('small', {}, 'Актуальность для текущей версии не проверена.'))) : null,
  title('Журнал ', pill(String(job.journal.length), 'muted')),
  journalList(job.journal),
  job.prs.length ? [title('Ревью и сборки по снимку'), box(job.prs.map(p => div('row', pullRequest(ws, p, provider))))] : null)
}

const canManage = ctx => ctx.data.canManagePlans === true
const planHint = ctx => canManage(ctx) ? null :
  el('p', {class:'muted'}, 'Изменять шаги можно в назначенном Build-чате.')

function planAction(ctx, plan, op, step) {
  const pending = op === 'finish' ? plan.steps.filter(s => s.open) : []
  const [heading, label] = {
    create:['Новый план','Создать план'],
    restore:['Восстановить план?', 'Восстановить'],
    finish:['Завершить план?', pending.length ? 'Отменить открытые шаги и завершить план' : 'Завершить'],
    edit:['Изменить название и цель', 'Сохранить'],
    add:[step ? 'Добавить подшаг' : 'Добавить шаг', 'Добавить'],
    step:['Изменить шаг', 'Сохранить'],
    done:['Отметить шаг выполненным?', 'Отметить выполненным'],
    delete:['Удалить план?', 'Удалить план'],
  }[op]
  const fields = []
  const rows = []
  function field(key, caption, multiline = false) {
    const input = multiline ? el('textarea', {name:key, rows:4}) : el('input', {name:key, required:true})
    input.value = op === 'add' ? '' : (step || plan)[key] ?? ''
    fields.push({key, input, initial:input.value})
    rows.push(el('label', {}, caption, input))
  }
  if (op === 'delete') {
    rows.push(div('brief', 'План исчезнет из списка активных. История плана сохранится. Восстановить можно из архива. Статусы шагов, связанные работы и назначения не изменятся.'))
  } else if (pending.length) {
    rows.push(div('brief', `План завершится. Открытые шаги и подшаги будут отменены (${pending.length}). Они не засчитаются как выполненные. История сохранится. Связанные работы и назначения не изменятся.`),
      el('ul', {}, pending.map(s => el('li', {}, s.title))))
  } else if (op === 'restore' || op === 'finish') {
    rows.push(div('brief', op === 'restore' ? 'План вернётся в активные с прежними шагами.' : 'План будет отмечен завершённым.'))
  } else if (op === 'done') {
    rows.push(div('brief', 'Подтверждение запишется в историю шага. Зависимости и обязательные проверки сохраняются.'))
    if (step.needs?.length) rows.push(el('small',{},'Нужны: ',step.needs.map(name).join(', ')))
  } else {
    field('title', 'Название')
    if (op === 'edit' || op === 'create') field('goal', 'Цель', true)
    else field('detail', 'Описание', true)
  }
  const error = div('red')
  error.setAttribute('role', 'alert')
  const submit = el('button', {type:'submit', class:op === 'delete' ? 'red' : 'primary'}, label)
  async function save(event) {
    event.preventDefault()
    if (submit.disabled) return
    const changes = {}
    for (const {key, input, initial} of fields) {
      const value = input.value.trim()
      if (key === 'title' && !value) {
        error.textContent = 'Укажите название'
        return
      }
      if (op === 'add' || value !== initial.trim()) changes[key] = value
    }
    if (fields.length && !Object.keys(changes).length) {
      error.textContent = 'Нет изменений'
      return
    }
    if (op === 'add') changes.parent = step?.key ?? ''
    if (op === 'step' || op === 'done') changes.step = step.key
    if (['delete','restore','finish'].includes(op)) changes.confirm = plan.key
    if (pending.length) changes.cancel_open = String(pending.length)
    if (op === 'done') changes.confirm = `${plan.key}/${step.key}`
    submit.disabled = true
    error.textContent = ''
    try {
      const result = await ctx.post('plan', op==='create' ? {op,...changes} : {key:plan.key, version:plan.version, op, ...changes})
      if (!result.ok) throw new Error(result.error || 'Не удалось изменить план')
      if (result.key) {
        submit.closest('dialog')?.close()
        return ctx.go('plan',ctx.ws,result.key)
      }
    } catch (err) {
      error.textContent = err.message
      submit.disabled = false
      return
    }
    submit.closest('dialog')?.close()
    if (op === 'delete' && ctx.page === 'plan') return ctx.go('plans', ctx.ws)
    return ctx.refresh()
  }
  ctx.dialog(heading, el('form', {class:'plan-form', onsubmit:save},
    plan.title && title(plan.title), step ? el('p', {}, step.label, ' · ', step.title) : null,
    rows, error, div('flex wrap', submit, button('Отмена', () => submit.closest('dialog')?.close()))))
}

function planMenu(ctx, plan, step) {
  if (!canManage(ctx)) return null
  const item = (label, op, cls) => button(label, () => planAction(ctx, plan, op, step), cls)
  if (plan.status==='dropped') return step ? null : item('Восстановить','restore','textlink')
  const menu = button('⋯', () => ctx.dialog(step ? step.title : plan.title,
    div('plan-actions', step
      ? [item('Изменить шаг', 'step'), item('Добавить подшаг', 'add')]
      : [item('Изменить название и цель', 'edit'), item('Добавить шаг', 'add'),
        plan.status==='active' && item('Завершить план','finish'), item('Удалить план', 'delete', 'red')])), 'plan-menu')
  menu.setAttribute('aria-label', step ? `Действия шага · ${step.title}` : `Управление планом · ${plan.title}`)
  return menu
}

function stepDialog(ctx, step) {
  const refs = values => lines(values.map(r => r.key
    ? link(`${r.done ? '✓' : '○'} ${r.label}`, 'plan', ctx.ws, r.key, 'blue') : r.label))
  const rows = [
    ['Статус', pill(stepState(step.state), color(step.state))],
    ['Исполнитель', name(step.executor)], ['Зависимости', refs(step.after)],
    [step.jobs.length > 1 ? 'Работы' : 'Работа', lines(step.jobs.map(id => jobLink(ctx.ws, id)))],
  ]
  if (step.parallel.length) rows.push(['Совместно', refs(step.parallel)])
  if (step.needs.length) rows.push(['Для завершения', step.needs.map(name).join(', ')])
  rows.push(['Подтверждение', step.evidence.length ? lines(step.evidence.map(e =>
    div('', e.url ? el('a', {href: e.url, rel: 'noopener noreferrer', target: '_blank'}, name(e.kind))
      : name(e.kind), ' · ', e.text))) : 'Нет материалов'])
  const content = div('', el('p', {}, el('b', {}, step.title), step.detail ? ` · ${step.detail}` : ''), sheet(rows),
    step.waiting.length ? div('brief', lines(step.waiting)) : null,
    planHint(ctx))
  content.querySelectorAll('a[href^="#"]').forEach(a => a.addEventListener('click', () => a.closest('dialog')?.close()))
  ctx.dialog(step.label, content)
}

function tree(ctx, plan, open, waiting) {
  const detail = ctx.page === 'plan'
  const progress = plan.total ? Math.round(100 * plan.done / plan.total) : 0
  const heading = el('span', {class:'grow planname', title:plan.label},
    el('code', {}, plan.status ? name(plan.status) : ''), el('b', {}, plan.label || plan.title))
  const anchor = link('', 'plan', ctx.ws, plan.key, 'grow')
  if (!detail) anchor.replaceChildren(heading)
  const head = el(detail ? 'div' : 'summary', {class: detail ? 'flex planhead' : ''},
    detail ? heading : anchor, pill(`${plan.done} из ${plan.total} · ${progress}%`), planMenu(ctx, plan))
  const fill = el('i', {class: 'blue'})
  fill.style.width = `${progress}%`
  const children = new Map()
  plan.steps.forEach((step, i) => {
    if (!children.has(step.parent)) children.set(step.parent, [])
    children.get(step.parent).push(i)
  })
  function branch(parent, prefix, counts) {
    return (children.get(parent) || []).map((index, i) => {
      const step = plan.steps[index]
      const number = step.position === undefined ? `${prefix}${i + 1}` :
        step.position ? `${step.position}/${step.main_steps}` : '—'
      const groupCount = {done:0, total:0}
      const nested = branch(index, number + '.', groupCount)
      counts.done += groupCount.done + Number(step.state === 'done')
      counts.total += groupCount.total + Number(step.state !== 'dropped')
      if (waiting && step.state !== 'waiting_owner' && !nested.length) return null
      const check = el('input', {type:'checkbox', 'aria-label':`${number} · ${step.title}`})
      check.checked = step.state === 'done'
      check.disabled = !canManage(ctx) || (plan.status && plan.status!=='active') || !step.key || check.checked || step.state === 'dropped'
      if (!check.disabled) check.addEventListener('click', event => {
        event.preventDefault()
        planAction(ctx, plan, 'done', step)
      })
      const menu = planMenu(ctx, plan, step)
      if (nested.length) {
        const {done, total} = groupCount
        const info = button(el('small', {class:total && done === total ? 'green' : ''}, `${done} / ${total}`),
          () => stepDialog(ctx, step), 'textlink')
        Object.assign(info.style, {padding:'0', border:'0', background:'none', minHeight:'0', font:'inherit'})
        info.setAttribute('aria-label', `Подробности шага ${number} · ${step.title} · ${stepState(step.state)}`)
        info.title = `Подробности шага · ${stepState(step.state)}`
        return el('details', {open}, el('summary', {}, menu ? check : null, el('code', {}, number),
          el('b', {class:'grow'}, step.title), info, menu), div('', nested))
      }
      const action = button('', () => stepDialog(ctx, step), 'step-info')
      action.append(el('code', {}, number), el('span', {class: 'grow'}, step.title),
        el('span', {class: color(step.state)}, stepState(step.state)))
      return div(step.state === 'doing' ? 'step now' : 'step', check, action, menu)
    }).filter(Boolean)
  }
  const node = el(detail ? 'section' : 'details', {class:'panel plan', 'data-plan':plan.key}, head, div('bar', fill),
    div('branch', branch(null, '', {done:0,total:0})))
  if (!detail) node.open = open
  return node
}

function plansPage(ctx) {
  const list = div('')
  let waiting = false
  function update() {
    const plans = ctx.data.plans.filter(p => !waiting || p.steps.some(s => s.state === 'waiting_owner'))
    list.replaceChildren(...plans.map((p, i) => tree(ctx, p, waiting || i === 0, waiting)))
    if (!plans.length) list.append(div('row', waiting ? 'Нет шагов, ожидающих решения' : 'Нет планов'))
  }
  const expand = value => list.querySelectorAll('details').forEach(node => { node.open = value })
  const filter = () => {
    waiting = !waiting
    toggle.classList.toggle('active', waiting)
    toggle.setAttribute('aria-pressed', String(waiting))
    update()
  }
  const toggle = button('Ждут решения', () => {
    if (waiting) return filter()
    const rows = ctx.data.plans.flatMap(p => p.steps.filter(s => s.state === 'waiting_owner')
      .map(s => button(`${s.label} · ${s.title}`, () => stepDialog(ctx, s), 'row')))
    ctx.dialog('Ждут решения владельца', div('', el('hr'), rows.length ? rows : 'Нет ожидающих шагов',
      rows.length ? button('Показать в планах', event => {
        event.currentTarget.closest('dialog')?.close()
        filter()
      }) : null))
  })
  update()
  const archive = ctx.data.archive || []
  return div('', div('flex tools wrap', canManage(ctx) && button('Новый план',()=>planAction(ctx,{},'create'),'primary'),
    button('Развернуть всё', () => expand(true)), button('Свернуть всё', () => expand(false)), toggle), list,
    archive.length ? el('details',{class:'panel fold'},el('summary',{},`Архив · ${archive.length}`),
      div('',archive.map(p=>link(p.title,'plan',ctx.ws,p.key,'row textlink')))) : null)
}

function assignment(job) {
  return ({assigned:'Назначен исполнитель', unassigned:'Нужно повторное назначение',
    closed:'Назначение завершено', manual:'Без назначения'})[job.assignment]
}

export function render(ctx) {
  const {page, data, ws} = ctx
  if (page === 'jobs') return jobsPage(ctx)
  if (page === 'job') return jobPage(ctx)
  if (page === 'plans') return plansPage(ctx)
  return div('', tree(ctx, data.plan, true, false),
    title('Связанные работы'), box(data.jobs.length ? data.jobs.map(job => workRow(ws, job)) : div('row', 'Нет работ')),
    el('details', {class:'panel fold'}, el('summary', {}, data.plan.label),
      div('', sheet([['Статус', name(data.plan.status)], ['Цель', data.plan.goal || 'Не указана'],
        ['Правила', lines(data.plan.rules)]]), planHint(ctx))),
    title('История плана'), box(data.plan.history.map(e => div('entry', stamp(e.time, true), div('', el('p', {}, e.text))))))
}
