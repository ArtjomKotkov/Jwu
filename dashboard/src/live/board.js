import { el, link, pill, box, sheet, icon, brand, route, localTime } from './dom.js'
import { launchPicker } from './launch-picker.js'
import { groupEditor } from './group-editor.js'

const div = (cls, ...children) => el('div', { class: cls }, ...children)
const small = value => el('small', {}, value)
const heading = label => el('h2', {}, label)
const external = (label, href, cls = 'textlink') => href?.startsWith('https://')
  ? el('a', { class: cls, href, target: '_blank', rel: 'noopener noreferrer' }, label)
  : el('span', { class: cls }, label)
const span = (cls, ...children) => el('span', {class:cls}, children)
const status = ({status:value,conflicted}) => conflicted && value==='OPEN' ? pill('CONFLICT','yellow') : value ? pill(({OPEN:'Open', DECLINED:'Declined', MERGED:'Merged'})[value] || value,
  ({OPEN:'green', DECLINED:'red', MERGED:'purple', CLOSED:'red'})[value] || 'muted') : null
const back = ctx => el('a', {class:'back', title:'Назад', 'aria-label':'Назад', href:route('tasks', ctx.ws)},
  icon('M20 12H4 M11 5l-7 7 7 7'))
const sectionName = name => name.replace(/^(?:\p{Extended_Pictographic}\uFE0F?\s*)+/u, '')
const groupColor = group => ({
  review:'purple', todo:'blue', tasks:'blue', prs:'red', simple:'red', build:'orange', fixes:'orange', demo:'green',
  reply:'purple', move:'green', close:'muted', ai_review_wait:'sky',
})[group] || 'muted'

function contour(provider) {
  const title = ({jira:'Jira', github:'GitHub', bitbucket:'Bitbucket',git:'Git', local:'Локально'})[provider]
  return title ? el('span', {class:'contour', title, 'aria-label':title}, brand(provider)) : null
}

function issueStatus(value) {
  if (!value) return null
  const color = /ревью|review/i.test(value) ? 'purple' : /возврат|reopen|blocked/i.test(value) ? 'red'
    : /done|closed|resolved|stand|готов|заверш/i.test(value) ? 'green'
    : /progress|в работе|open/i.test(value) ? 'blue' : 'muted'
  return el('span', {class:`pill issueStatus ${color}`, title:'Статус задачи'}, value)
}

function priority(value) {
  if (!value) return null
  const title = `Приоритет: ${value}`
  const [color, path] = /high|critical|blocker|высок|критич|сроч/i.test(value)
    ? ['red','M5 12l7-6 7 6 M5 19l7-6 7 6'] : /low|minor|низк/i.test(value)
      ? ['blue','M5 5l7 6 7-6 M5 12l7 6 7-6'] : ['orange','M5 9h14M5 15h14']
  return el('span', {class:`priority pill ${color}`, title, role:'img', 'aria-label':title}, icon(path))
}

function avatar(name, reviewer = false, photo, variant) {
  const k = variant ?? Array.from(name).reduce((n, c) => (n * 31 + c.codePointAt(0)) % 4, 0)
  const size = reviewer ? 36 : 32
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
  svg.setAttribute('viewBox', `0 0 ${size} ${size}`)
  svg.setAttribute('aria-hidden', 'true')
  svg.setAttribute('data-profile', name)
  function add(tag, attrs) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag)
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value)
    svg.append(node)
  }
  if (typeof photo === 'string' && /^data:image\/(?:png|jpeg|webp);base64,[0-9a-z+/]+=*$/i.test(photo)) {
    add('image',{width:size,height:size,href:photo,preserveAspectRatio:'xMidYMid slice'})
  } else if (reviewer) {
    const alt = k % 2
    add('rect', {width:36,height:36,fill:['#e5ceff','#add9f5','#bfe8d7','#f8dcb7'][k]})
    add('path', {fill:'#493234',d:alt?'M8 16Q5 2 19 4Q32 2 28 19Z':'M5 29Q3 3 18 3Q32 2 31 29Z'})
    add('circle', {cx:18,cy:38,r:14,fill:['#7a4ab6','#25517f','#38735a','#ae581e'][k]})
    add('rect', {x:9,y:8,width:18,height:19,rx:9,fill:alt?'#e6a479':'#ffcdac'})
    add('path', {fill:'#493234',d:alt?'M8 14V8Q20 0 28 10L27 14L22 9Z':'M7 16Q6 4 19 5Q29 5 29 17L19 9Z'})
    for (const cx of [14,22]) add('circle', {cx,cy:17,r:1})
    add('path', {d:'M15 21q3 3 6 0',fill:'none',stroke:'#843e37'})
  } else {
    add('rect', {width:32,height:32,fill:['#e5ceff','#bfe8d7','#f8dcb7','#bed5fa'][k]})
    add('circle', {cx:16,cy:34,r:12,fill:['#7a4ab6','#38735a','#ae581e','#284782'][k]})
    add('rect', {x:8,y:5,width:16,height:19,rx:8,fill:'#efb88f'})
    add('path', {fill:['#493234','#533821','#b65a34','#27282c'][k],d:'M7 15Q5 2 16 3Q27 2 25 14L20 9Q15 13 7 12Z'})
    for (const cx of [13,19]) add('circle', {cx,cy:15,r:1})
    add('path', {d:'M13 19q3 3 6 0',fill:'none',stroke:'#79391f'})
    if (k === 1) add('path', {d:'M9 14h6v3H9zM17 14h6v3h-6zM15 15h2',fill:'none',stroke:'#333'})
  }
  return svg
}

export function showPhotos(root, photos) {
  for (const node of root.querySelectorAll('svg[data-profile]')) {
    const name = node.getAttribute('data-profile')
    if (Object.hasOwn(photos,name)) node.replaceWith(avatar(name,node.parentElement.classList.contains('face'),photos[name]))
  }
}

const owner = (name, role, photo, avatars = true) => span('owner', avatars && avatar(name, false, photo), span('', small(role), name))
function assignee(ctx,c) {
  const author = c.group === 'review' && c.prs[0]?.author
  const name = author || c.assignee
  if (!name) return null
  const role = author ? 'Автор PR' : 'Исполнитель'
  const title = `${role}: ${name}`
  return el('span', {title, role:'img', 'aria-label':title}, owner(name, role, ctx.data.photos?.[name], ctx.preferences.avatars))
}

function outcome(state, ai = false) {
  switch (state) {
    case 'SUCCESSFUL': return [ai ? 'sky' : 'green', '✓', 'Пройдена']
    case 'FAILED': return [ai ? 'scarlet' : 'red', '×', 'Сбой']
    case 'INPROGRESS': return ['blue', '◷', 'В работе']
    default: return ['muted', '?', 'Нет результата']
  }
}

function hasChecks(p) {
  return p.ci.length || p.ai || p.warning || p.queued || p.tests
}

function reviewDescription(value) {
  const text = typeof value === 'string' ? value.trim() : JSON.stringify(value ?? '')
  if (/rate[ _-]?limit|quota|usage limit|hit (?:your |the )?.*limit|limit (?:reached|exceeded)|\b429\b|лимит/i.test(text))
    return 'Исчерпан лимит нейроревью. Повторите позже.'
  if (/infra[ _-]?error|\{\s*["']|^\s*\[/i.test(text)) return 'Сервис нейроревью недоступен.'
  return text
}

export function verdict(ai) {
  if (!ai) return null
  const [color,sign,label]=outcome(ai.state,true)
  const entries=[['minor','Minor','green'],['major','Major','yellow'],['critical','Critical','red'],['blocking','Blocker','red']]
  const counts=new Map()
  const description=reviewDescription(ai.description)
  if (/^verdict:\s*/i.test(description)) {
    for (const m of description.matchAll(/\b(minor|major|critical|blocking|blocker)\s*=\s*(\d+)\b/gi)) {
      const key=m[1].toLowerCase()
      counts.set(key==='blocker'?'blocking':key,m[2])
    }
  }
  const badge=external(`Нейроревью ${sign}`,ai.url,`mini-ai pill ${color}`)
  badge.setAttribute('title',`Нейроревью: ${label}`)
  badge.setAttribute('aria-label',`Нейроревью: ${label}`)
  return div('ai-verdict',badge,counts.size ? div('ai-counts',entries.map(([key,name,tint])=>
    counts.has(key) ? span(`pill ${tint}`,name,' ',el('b',{},counts.get(key))) : null)) :
    description ? small(description) : null)
}

function checks(p) {
  const row = b => {
    const [color, sign, label] = outcome(b.state)
    return div(`build ${color}`, el('b', {title:label,'aria-label':label}, sign),
      span('grow', external(b.name || 'CI', b.url),
        b.description ? small(b.description) : null))
  }
  return div('check-list', p.warning ? div('orange', p.warning) : null,
    p.queued ? small('Сборка в очереди') : null, p.tests && p.tests!=='тесты не запускали' ? small(p.tests) : null,
    p.ci.map(row))
}

function summary(p, dense) {
  const passed = p.ci.filter(b => b.state === 'SUCCESSFUL').length
  const color = p.ci.some(b => b.state === 'FAILED') ? 'red'
    : p.ci.some(b => b.state === 'INPROGRESS') ? 'blue'
      : passed === p.ci.length && !p.warning && !p.queued ? 'green' : 'muted'
  const count = `${passed}/${p.ci.length}`
  return [
    dense ? (p.ci.length ? span(color, count) : null) :
      span('flex', p.ci.length ? el('b', {}, 'CI') : null,
        p.ci.length ? el('b', {class:`end ${color}`}, count) : null),
    !p.ci.length && (p.warning || p.queued || p.tests) ? span('muted',p.queued?'◷':'—') : null,
  ]
}

function reviewers(ctx, p, compact) {
  return p.reviewers.map((r,index) => {
    const name = r.name || 'Ревьюер'
    const [color, sign, label] = r.status === 'APPROVED' ? ['green', '✓', 'Одобрено']
      : ['NEEDS_WORK','CHANGES_REQUESTED'].includes(r.status) ? ['red', '!', 'Нужны правки']
        : ['UNAPPROVED','PENDING','',null,undefined].includes(r.status) ? ['muted','◷','Ожидается']
          : ['muted','◷','Нет решения']
    const avatars = ctx.page !== 'tasks' || ctx.preferences.avatars !== false
    const show = () => ctx.dialog('Ревью', div('flex',owner(name,'Ревьюер',ctx.data.photos?.[name],avatars),pill(label,color)))
    if (!avatars) return el('button',{class:`textlink ${color}`,title:label,onclick:show},name,' ',sign)
    return span('person',
      el('span', {class:'face', title:`${name} · ${label}`, 'aria-label':`${name}: ${label}`, role:'button',
        tabindex:0, onclick:show, onkeydown:e=>{if (e.key==='Enter'||e.key===' ') {e.preventDefault();show()}}},
        avatar(name, true, ctx.data.photos?.[name],index%4), el('b', {class:color}, sign)),
      compact ? null : [name, span(color, label)])
  })
}

function branches(p) {
  return p.source || p.target ? div('branch-pair',
    el('code', {}, p.source || '—'), ' → ', el('code', {}, p.target || '—')) : null
}

function indicators(ctx, pr, dense = false) {
  const {ci = true, ai = true, track = true, failures = ctx.page!=='tasks'} = ctx.preferences || {}
  const p = {...pr, ci:ci ? pr.ci : [], ai:null,
    warning:ci && pr.warning, queued:ci && pr.queued, tests:ci && pr.tests!=='тесты не запускали' && pr.tests}
  const report=ai ? verdict(pr.ai) : null
  if (!hasChecks(p)) return report
  const hint = `Проверки ${p.id}`
  const bar = track && p.ci.length ? span('track',
    p.ci.map(b => el('i', {title:b.name, class:outcome(b.state)[0]}))) : null
  const failed = failures ? p.ci.filter(b => b.state === 'FAILED' && b.name).map(b => span('result red', b.name)) : null
  if (dense) return div('dense-checks', report,el('button', {class:'check-count', title:hint, 'aria-label':hint,
    onclick:() => ctx.dialog(`Проверки · ${p.id}`, checks(p))}, summary(p, true)),bar,failed)
  return div('pr-checks',report,el('details', {class:'ci-fold'},
    el('summary', {class:'ci', title:hint}, summary(p, false),bar,failed),
    checks(p)))
}

function review(ctx, p, dense = false) {
  const compact = ctx.page === 'tasks'
  const view = compact ? ctx.preferences : {}
  const id = `PR #${p.id.split('#').at(-1)}`
  const indicator = indicators(ctx, p, dense)
  return [
    div(compact ? 'compact-pr' : 'review-line',
      el('a', {class:'textlink', href:route('pr',ctx.ws,p.id), title:p.id}, contour(prProvider(ctx)), id),
      view.prStatus !== false && status(p), view.reviewers !== false && span('mini-reviewers', reviewers(ctx, p, true))),
    !compact || view.branches ? branches(p) : null,
    indicator,
  ]
}

const open = j => !['done', 'cancelled'].includes(j.status)
function jobs(ctx, list) {
  return list.length ? div('compact-jobs', icon('M3 7h18v13H3z M8 7V4h8v3 M3 12h18'), list.map(j => {
    const label = ({ active: 'В работе', paused: 'Пауза', done: 'Завершена', cancelled: 'Отменена' })[j.status]
    const color = ({active:'blue',paused:'orange',done:'green'})[j.status] || 'muted'
    const number = el('a', {class:`pill ${color}`, href:route('job',ctx.ws,j.id),
      title:`${j.title || '#'+j.id} · ${label || j.status}`, 'aria-label':`Работа #${j.id} · ${label || j.status}`},
    `#${j.id}`)
    const chat = j.status==='active' && ctx.boardChats?.get(String(j.id))
    if (!chat) return number
    return span('board-chat-row',number,el('button',{class:'board-chat',title:chat.title,
      'aria-label':`Открыть чат работы #${j.id}: ${chat.title}`,onclick:()=>ctx.openJobChat(j,chat.sessionId)},
      span('board-chat-dot'),span('board-chat-title',chat.title),'↗'))
  })) : null
}

function launchDirectory(paths, preview, repos) {
  if (!preview.prs?.includes(preview.key)) return paths.length===1 ? paths[0] : ''
  const matches = paths.filter(path => repos?.[preview.key]?.includes(path))
  return matches.length === 1 ? matches[0] : ''
}

function confirm(ctx, preview) {
  const paths = ctx.writable && Array.isArray(ctx.data.launchPaths) ? ctx.data.launchPaths : []
  const batch=preview.reviews
  let picker, launch, model
  function lock() {
    submit.disabled = true
    if (launch) launch.disabled = true
    picker?.lock()
  }
  const submit = el('button', { class: paths.length ? 'manual-job' : 'take', onclick: async () => {
    if (submit.disabled) return
    lock()
    try {
      const result = await ctx.post('take', { preview, confirmed: true })
      submit.closest('dialog')?.close()
      ctx.go('job', ctx.ws, result.job_id)
    } catch (error) {
      submit.closest('dialog')?.close()
      ctx.notify(error.message)
      ctx.refresh()
    }
  } }, paths.length ? 'Создать без запуска' : 'Создать работу')
  if (paths.length) {
    const suggested=batch ? paths.length===1 ? paths[0] : '' : launchDirectory(paths,preview,ctx.data.launchRepos)
    picker=launchPicker(ctx,paths,suggested,
      path=>ctx.launchModels(preview,path),value=>{model=value;launch.disabled=!value},()=>submit.disabled)
    launch = el('button', {class:'take', onclick:async () => {
      const directory=picker.directory()
      if (submit.disabled || !paths.includes(directory) || !model) return
      lock()
      try {
        const result = await ctx.launchJob(preview, directory, model)
        if (result !== false) launch.closest('dialog')?.close()
      } catch {
        // launchJob handles notifications. The job may already exist.
      }
    }}, batch ? 'Запустить ревью' : 'Создать и запустить')
    picker.reload()
  }
  if (batch) {
    ctx.dialog('Все свободные ревью',div('action-preview',div('launch-body',
      el('strong',{},`${ctx.current?.name || ctx.ws} · PR: ${batch.length}`),
      div('flex wrap',batch.map(r=>el('code',{},r.key))),
      picker.node,
      div('action-note','Один чат Build возьмёт перечисленные ревью. Публикация требует отдельного согласия. Запуск расходует лимит модели.')),
      div('action-footer',launch)))
    return
  }
  const parts = splitTitle(preview.title || '')
  const refs = [...new Set([preview.task,preview.key,...preview.prs].filter(Boolean))]
  ctx.dialog('Новая работа', div('action-preview',div('launch-body',
    div('flex wrap',pill(ctx.current?.name || preview.workspace,'muted'),refs.map(id=>el('code',{},id))),
    el('strong',{},parts.keys.includes(preview.task) ? parts.title : preview.title),
    preview.goal && preview.goal!==preview.title ? div('',preview.goal) : null,
    small(`Снимок: ${localTime(preview.synced)}`),
    launch ? [
      picker.node,
      div('launch-prompt',`Поручение: разбери ${preview.key}, согласуй план и цель в форме клиента и поставь цель. Пуш — после отдельного подтверждения.`),
      div('action-note','Jwu создаст новый чат Build. Он сам проверит и возьмёт пункт с доски. До взятия работы нет. Запуск расходует лимит модели.'),
    ] : div('action-note',ctx.data.manualJobs ? 'Работа появится в разделе «Работы» без назначения чату. Новый чат не создаётся, агент не запускается.' :
      `Назначить работу чату OpenCode для ${ctx.data.target}. Сообщение в чат не отправится.`)),
    div('action-footer',submit,launch)))
}

function assignment(ctx, card) {
  const existing = card.jobs.filter(open)
  if (ctx.cardPreview) {
    if (!existing.length && (!ctx.writable || ['close','ai_review_wait'].includes(card.group))) return null
    return div('assignment',el('button',{class:'take',disabled:true},icon('M6 4l13 8-13 8z'),
      existing.length > 1 ? 'Выберите работу' : existing.length ? 'Продолжить работу' :
        card.jobs.length ? 'Новая работа' : 'Взять в работу'))
  }
  if (existing.length) {
    if (!layouts.get(ctx.ws)?.table || ctx.page !== 'tasks') {
      const first = existing[0]
      return div('assignment', el('button', {class:'take', onclick:() => existing.length === 1
        ? ctx.go('job', ctx.ws, first.id)
        : ctx.dialog('Выберите работу', div('stack', existing.map(j =>
          link(`#${j.id} · ${j.title}`, 'job', ctx.ws, j.id, 'row'))))},
      icon('M6 4l13 8-13 8z'), existing.length === 1 ? 'Продолжить работу' : 'Выберите работу'))
    }
    return div('assignment', small(existing.length === 1 ? 'Продолжить работу' : 'Выберите работу'),
      existing.map(j => link(`#${j.id} · ${j.title}`, 'job', ctx.ws, j.id, 'internal')))
  }
  if (['close','ai_review_wait'].includes(card.group)) return null
  if (!ctx.writable) return null
  const reason = !card.preview && ctx.data.stale ? 'Обновите доску перед созданием работы.' :
    !card.preview && !ctx.data.target && !ctx.data.manualJobs ? 'Укажите назначенный чат компонента при запуске Dashboard.' :
    !card.preview && ctx.data.pendingRefresh ? 'Синхронизируйте доску, чтобы проверить этот пункт.' :
    !card.preview ? 'Карточка изменилась или уже занята. Обновите доску.' : ''
  const action = card.jobs.length ? 'Новая работа' : 'Взять в работу'
  return div('assignment', el('button', {class:'take', title:reason || action,
    'aria-disabled':String(Boolean(reason)), onclick:() => reason ? ctx.notify(reason) : confirm(ctx,card.preview)},
    icon('M6 4l13 8-13 8z'), ctx.page === 'task' && ctx.data.cards.length > 1 ? `${action} · ${card.key}` : action))
}

function splitTitle(value) {
  const prefix = value.match(/^([A-Z][A-Z0-9_]*-\d+(?:\s*(?:&|,|\/|\+)\s*[A-Z][A-Z0-9_]*-\d+)*)\s*:\s*(?=\S)/u)
  return prefix ? {keys:prefix[1].split(/\s*[&,/+]\s*/), title:value.slice(prefix[0].length)} :
    {keys:[], title:value}
}

const blocks = {heading:'Шапка', title:'Название', prs:'PR и проверки', jobs:'Работы', action:'Кнопка работы'}
const options = [
  ['Поля карточки', {key:'Ключ',title:'Название',assignee:'Исполнитель или автор PR',priority:'Приоритет',
    status:'Статус задачи',avatars:'Аватары',jobs:'Связанные работы',action:'Кнопка работы'}],
  ['Pull requests', {prs:'Блок PR и проверок',prStatus:'Статус PR',branches:'Ветки',reviewers:'Ревьюеры'}],
  ['Проверки', {ci:'CI',ai:'Нейроревью',track:'Полоса проверок',failures:'Названия упавших проверок'}],
]
const defaults = {dense:false,branches:false,failures:false}
for (const [,fields] of options) for (const key of Object.keys(fields)) defaults[key] ??= true

function blockOrder(order) {
  const known = Object.keys(blocks)
  return [...new Set([...(Array.isArray(order) ? order.filter(key=>known.includes(key)) : []), ...known])]
}

function taskCard(ctx, c, dense) {
  const view = {...defaults,...ctx.preferences}
  const page = c.task ? 'task' : c.prs.length ? 'pr' : ''
  const id = c.task || c.prs[0]?.id || c.key
  const parts = splitTitle(c.title)
  const title = parts.keys.includes(c.task) ? parts.title : c.title
  const key = [contour(!c.task && c.prs.length ? prProvider(ctx) : ctx.providerKey),
    page === 'pr' ? `PR #${id.split('#').at(-1)}` : id]
  const meta = [view.assignee && assignee(ctx,c), view.priority && priority(c.priority), view.status && issueStatus(c.status)].filter(Boolean)
  const showKey = view.key || !view.title || !title
  const content = {
    heading: (showKey || meta.length > 0) && div('board-heading',
      showKey && div('compact-heading', page ? link(key, page, ctx.ws, id, 'internal') : span('internal', key)),
      meta.length > 0 && div('compact-meta',meta)),
    title: view.title && el(page ? 'a' : 'span', {class:'tasktitle board-title', title:c.title, href:page ? route(page,ctx.ws,id) : null}, title),
    prs: view.prs && c.prs.map(p => review(ctx, p, dense)),
    jobs: view.jobs && jobs(ctx, c.jobs),
    action: view.action && !(view.jobs && c.jobs.some(j=>j.status==='active' && ctx.boardChats?.has(String(j.id)))) && assignment(ctx, c),
  }
  return el('article', { class: `card ${dense ? 'compact-task' : 'full-task'}` },blockOrder(view.order).map(key=>content[key]))
}

function previewCard(cards) {
  const score = c => (c.prs.length ? 16 : 0) + (c.prs.some(p=>p.ci.length) ? 8 : 0) +
    (c.prs.some(p=>p.ai) ? 4 : 0) + (c.prs.some(p=>p.reviewers.length) ? 2 : 0) + Number(Boolean(c.jobs.length))
  return cards.reduce((best,c)=>!best || score(c)>score(best) ? c : best,null)
}

const example = {
  task:'DEMO-1',title:'Поиск по задачам',assignee:'Ирина',priority:'High',status:'В работе',
  jobs:[{id:1,status:'done'}],prs:[{id:'demo#42',status:'OPEN',source:'search',target:'main',
    reviewers:[{name:'Алексей',status:'APPROVED'}],ai:{state:'SUCCESSFUL'},
    ci:[{state:'SUCCESSFUL',name:'Build'},{state:'FAILED',name:'Tests'}]}],
}

const layouts = new Map()
function board(ctx) {
  const prefs = layouts.get(ctx.ws) || { section: '', filter: '', order: [], hidden: new Set(), table:false }
  const view = ctx.preferences ??= {}
  const save = changes => {
    Object.assign(view,changes)
    ctx.savePreferences?.(ctx.preferences)
  }
  layouts.set(ctx.ws, prefs)
  const cards = ctx.data.cards.filter(c=>c.group!=='reply').flatMap(c =>
    (c.sections?.length ? c.sections : [sectionName(c.section)]).map(section=>({...c,section})))
  const rendered = new Map()
  function renderCard(card) {
    const node=taskCard(ctx,card,view.dense)
    rendered.set(card,node)
    return node
  }
  function updateCard(card) {
    const node=rendered.get(card)
    if (node) node.replaceWith(renderCard(card))
  }
  ctx.boardChats=new Map()
  ctx.setBoardChat=(item,chat)=>{
    if (chat) ctx.boardChats.set(item,chat)
    else ctx.boardChats.delete(item)
    for (const card of cards) if (card.jobs.some(j=>String(j.id)===item)) updateCard(card)
  }
  ctx.updateBoardJobs=(preview,fresh)=>{
    const target=fresh.find(c=>c.key===preview.key && c.task===preview.task && c.jobs.some(j=>j.status==='active'))
    if (!target) return false
    const ids=new Set(target.jobs.filter(j=>j.status==='active').map(j=>j.id))
    for (const card of cards) {
      const next=fresh.find(c=>c.key===card.key && c.task===card.task && c.jobs.some(j=>ids.has(j.id)))
      if (!next) continue
      card.jobs=next.jobs
      card.preview=null
      updateCard(card)
    }
    if (prefs.filter==='none' || prefs.table || preview.group==='review') {
      const scroller=()=>root.querySelector('.board,.board-table')
      const left=scroller()?.scrollLeft
      draw()
      if (scroller()) scroller().scrollLeft=left || 0
    }
    ctx.lookupBoardChats?.([...ids].map(String))
    return true
  }
  const colors = new Map(cards.map(c => [c.section, groupColor(c.group)]))
  const layout=ctx.data.groupSettings
  const names=new Set(cards.map(c=>c.section))
  const order = ctx.data.sections || (layout?.custom ? layout.groups.map(g=>g.name) : [])
  const sections = order.length ? order.filter(name=>names.has(name)) : [...names]
  if(layout && prefs.version!==layout.version){
    Object.assign(prefs,{version:layout.version,section:'',order:[],hidden:new Set()})
  }
  for (const name of order.length ? order : sections) if (!prefs.order.includes(name)) prefs.order.push(name)
  if (!sections.includes(prefs.section)) prefs.section = ''
  const root = div('')
  function choose(name, title, options) {
    const section = name === 'section'
    const current = options.find(([value]) => prefs[name] === value)[1]
    return el('details', {class:`switch ${section ? 'section' : 'work'}-filter`,
      ontoggle:event => {
        const menu = event.currentTarget
        if (menu.open) for (const other of root.querySelectorAll('.switch[open]')) {
          if (other !== menu) other.open = false
        }
      }}, el('summary', {'aria-label':title,title}, span('',current)),
    div('panel', options.map(([value,label,count], index) => {
      const active = prefs[name] === value
      return [section && index === 1 ? el('hr', {}) : null,
        el('button', {class:active ? 'active' : '', onclick:() => {
          prefs[name] = value
          draw()
        }}, section ? span(colors.get(value) || 'muted', '●') : null, label,
        section ? el('small', {class:'end'}, String(count)) : null,
        active ? (section ? '✓' : span('end','✓')) : null)]
    })))
  }
  function customize() {
    const rows = box()
    const update = () => {
      rows.replaceChildren(...prefs.order.filter(s => sections.includes(s)).map((s,i,visible) => {
        const move = delta => {
          const a = prefs.order.indexOf(s), b = prefs.order.indexOf(visible[i+delta])
          ;[prefs.order[a], prefs.order[b]] = [prefs.order[b], prefs.order[a]]
          update()
        }
        return div('row layout-row', el('label',{class:'grow check'}, el('input',{type:'checkbox',checked:!prefs.hidden.has(s),
          onchange:e => {
            if (e.target.checked) prefs.hidden.delete(s)
            else prefs.hidden.add(s)
            if (prefs.section === s) prefs.section = ''
          }}), s),
        el('button',{'aria-label':`Выше: ${s}`,disabled:i === 0,onclick:()=>move(-1)},'↑'),
        el('button',{'aria-label':`Ниже: ${s}`,disabled:i === visible.length-1,onclick:()=>move(1)},'↓'))
      }))
    }
    update()
    const sample = previewCard(cards)
    const stage = div('preview-stage')
    const refresh = () => stage.replaceChildren(el('div',{class:view.dense ? 'dense' : '',inert:true},
      taskCard({...ctx,cardPreview:true},sample || example,view.dense)))
    const order = div('card-order')
    function reorder() {
      order.replaceChildren(...blockOrder(view.order).map((key,i,list)=>{
        const move = delta => {
          const next = [...list]
          ;[next[i],next[i+delta]] = [next[i+delta],next[i]]
          save({order:next})
          reorder()
          refresh()
        }
        return div('row layout-row',span('grow',blocks[key]),
          el('button',{'aria-label':`Выше: ${blocks[key]}`,disabled:i===0,onclick:()=>move(-1)},'↑'),
          el('button',{'aria-label':`Ниже: ${blocks[key]}`,disabled:i===list.length-1,onclick:()=>move(1)},'↓'))
      }))
    }
    reorder()
    refresh()
    const check = ([name,title]) => el('label',{class:'check'},
      el('input',{type:'checkbox',checked:view[name] ?? defaults[name],onchange:e=>{
        save({[name]:e.target.checked})
        refresh()
      }}),title)
    root.replaceChildren(div('flex space tools',link('К доске','tasks',ctx.ws,'','textlink'),
      el('button',{onclick:()=>{
        Object.assign(prefs,{table:false,filter:'',section:'',order:[...sections]})
        save({...defaults,order:Object.keys(blocks)})
        prefs.hidden.clear()
        customize()
      }},'Сбросить вид')),
    groupEditor(ctx),
    div('board-settings',
      div('card-controls',check(['dense','Компактные карточки']),
        options.map(([title,fields])=>div('card-options',heading(title),Object.entries(fields).map(check))),
        heading('Порядок блоков'),order,heading('Разделы и порядок'),
        small('Таблица и настройки разделов действуют до перезагрузки.'),
        el('label',{class:'check'},el('input',{type:'checkbox',checked:prefs.table,onchange:e=>{prefs.table=e.target.checked}}),'Таблица'),
        rows),
      div('card-preview',heading('Предпросмотр'),small(sample ? 'Карточка с доски' : 'Пример карточки'),stage)))
  }
  function reviewsButton(items) {
    if (!ctx.writable || !ctx.data.launchPaths?.length || ctx.data.stale) return null
    const reviews=items.filter(c=>c.group==='review' && c.preview && !c.jobs.some(open)).map(c=>c.preview)
    if(!reviews.length) return null
    const prefix=prefs.table ? `${items[0].section}: ` : ''
    return el('button',{class:'take review-batch',onclick:()=>confirm(ctx,{workspace:ctx.ws,reviews})},
      `${prefix}Взять все ревью · ${reviews.length}`)
  }
  function draw() {
    rendered.clear()
    const visible = prefs.order.filter(s => sections.includes(s) && !prefs.hidden.has(s))
    const available = cards.filter(c => !prefs.hidden.has(c.section))
    const filtered = available.filter(c => !prefs.filter || (prefs.filter === 'none' ? !c.jobs.length : c.jobs.some(open)))
    const lists = visible.map(section => filtered.filter(c => c.section === section))
    const groups = lists.filter(items => items.length && (!prefs.section || items[0].section === prefs.section))
    const count = new Set(groups.flat().map(c=>c.key)).size
    root.replaceChildren(div('queueTools',
      small(`${count} из ${new Set(available.map(c=>c.key)).size}`),
      link('Вид','tasks',ctx.ws,'settings','textlink'),
      el('button', { class: 'density-toggle', 'aria-label': 'Компактный вид', disabled:prefs.table,
        title:view.dense ? 'Обычный вид' : 'Компактный вид',
        'aria-pressed': String(!!view.dense), onclick: () => { save({dense:!view.dense}); draw() } },
      icon(view.dense ? 'M3 4h18v6H3z M3 14h18v6H3z' : 'M3 5h18 M3 10h18 M3 15h18 M3 20h18')),
      choose('filter', 'Фильтр по работам', [['', 'Все'], ['none', 'Без работ'], ['open', 'С незавершёнными']]),
      choose('section', 'Раздел доски', [['', 'Все разделы', new Set(filtered.map(c=>c.key)).size], ...visible.map((s,i) => [s,s,lists[i].length])])),
    !count ? div('empty-board panel',icon('M3 4h18l-7 8v7l-4 2v-9Z'),heading('Нет задач по этим фильтрам'),
      el('button',{onclick:()=>{prefs.filter='';prefs.section='';prefs.hidden.clear();draw()}},'Показать все')) :
    prefs.table ? div('board-table', groups.map(reviewsButton),el('table', {}, el('thead', {}, el('tr', {},
      ['Раздел','Задача','Статус','Приоритет','Исполнитель','Работа'].map(label => el('th',{},label)))),
      el('tbody', {}, groups.flat().map(c => el('tr', {},
        [c.section, c.task ? link(`${c.task} · ${c.title}`, 'task',ctx.ws,c.task) : c.title,
          c.status, [priority(c.priority), ' ', c.priority], c.assignee, assignment(ctx,c)].map(v => el('td',{},v))))))) :
    div(`board ${view.dense ? 'dense' : ''} ${prefs.section ? 'single' : ''}`,
      groups.map(items => div('lane', el('h2', {}, span(colors.get(items[0].section),'●'), items[0].section, small(String(items.length))),
        reviewsButton(items), div('items', items.map(renderCard))))))
  }
  if (ctx.item === 'settings') customize()
  else draw()
  return root
}

function richText(source) {
  const out = []
  const inline = line => line.replace(/\{color(?::[^}\n]*)?\}/gi,'').split(
    /(\[~[^\]\n]+\]|\[(?:[^|\]\n]+\|)?https:\/\/[^\]\s]+\]|\{\{[^}\n]+\}\}|\*[^*\n]+\*)/g
  ).map((s,i)=>{
    if (!(i%2)) return s
    if (s.startsWith('[~')) return span('blue','@'+s.slice(2,-1))
    if (s.startsWith('{{')) return el('code',{},s.slice(2,-2))
    if (s.startsWith('*')) return el('strong',{},s.slice(1,-1))
    const parts = s.slice(1,-1).split('|')
    return external(parts[0],parts.at(-1))
  })
  let pos = 0
  for (const m of source.matchAll(/\{(code|noformat|quote)(?::[^}\n]*)?\}([\s\S]*?)\{\1\}/gi)) {
    out.push(inline(source.slice(pos,m.index)), m[1].toLowerCase()==='quote' ?
      el('blockquote',{},inline(m[2].trim())) : el('pre',{},el('code',{},m[2].trim())))
    pos = m.index+m[0].length
  }
  return div('issue-description',out,inline(source.slice(pos)))
}

function task(ctx) {
  const d = ctx.data
  const busy = d.jobs.some(open)
  function field([label,value]) {
    if (label === 'Приоритет' && value && value!=='—') return [label,div('flex',priority(value),value)]
    if (label === 'Обновлено') return [label,localTime(value)]
    if (!value || value === '—' || !['Автор','Исполнитель'].includes(label)) return [label,value]
    const person = d.people?.[label==='Автор'?'reporter':'assignee']
    return [label,owner(value,label,person?.name===value ? person.image : d.photos?.[value])]
  }
  const load = async ({currentTarget:button}) => {
    button.disabled=true
    try {
      const {people}=await ctx.post('avatars',{task:d.key})
      if (!Object.keys(people).length) return ctx.notify('В Jira нет доступных аватаров для этой версии задачи')
      ctx.savePeople(people)
    } catch(error) {ctx.notify(error.message)}
    finally {button.disabled=false}
  }
  return div('issue',
    el('section', { class: 'issueTitle' }, div('flex wrap detail-key',back(ctx),
      external([contour(ctx.providerKey),d.key], d.url, 'internal'), issueStatus(d.status)),
    el('h1', {}, d.title || d.key)),
    el('aside', { class: 'panel issueProps' }, sheet(d.fields.map(field)),
      !d.autoPhotos && d.canFetchJiraPhotos && !d.people ? el('button',{class:'textlink',onclick:load},'Загрузить аватары из Jira') : null,
      jobs(ctx, d.jobs),
      busy ? assignment(ctx, d) : d.cards.length ? d.cards.map(c => assignment(ctx, c)) :
        small('В текущем снимке нет доступного пункта доски для этой задачи.')),
    el('section', { class: 'issueBody' },
      heading('Описание'), richText(d.description || 'Нет описания в снимке'),
      d.links.length ? [heading('Связанные задачи'), box(d.links.map(i => i.available
        ? link([el('code',{},i.key),span('grow',i.title)], 'task', ctx.ws, i.key, 'issueLink')
        : div('issueLink', i.key, i.title)))] : null,
      heading('Комментарии'), d.comments.length ? d.comments.map(c =>
        el('article', { class: 'comment' }, c.author ? owner(c.author,'Автор',d.photos?.[c.author]) : span(''),
          div('', div('flex wrap', el('b', {}, c.author), small(localTime(c.date))), richText(c.body || '')))) : small('В снимке нет комментариев')),
    d.prs.length || d.branches.length ? el('aside', { class: 'panel issueDev' },
      el('b', {}, 'Ревью и сборки'), d.branches.map(b => div('branch-pair', el('code', {}, b))),
      d.prs.map(p => [el('hr', {}), review(ctx, p)])) : null)
}

function pullRequest(ctx) {
  const { pr: p, description, jobs: related } = ctx.data
  const {title,keys} = splitTitle(p.title)
  const tasks = [...new Set([p.task,...keys].filter(Boolean))]
  const chars = Array.from(title)
  const short = chars.length > 80 ? chars.slice(0,79).join('').trimEnd()+'…' : title
  const panel = div('')
  function load(section, label) {
    if (!ctx.data.details) return null
    return el('button', {onclick:async ({currentTarget:button}) => {
      button.disabled = true
      try {
        const data = await ctx.post('details', {id:p.id, head:p.head, section})
        const rows = data.commits?.map(c => [c.id, `${c.author} · ${c.message}`]) ??
          data.failures.map(([group, name, state]) => [group, `${name} · ${state}`])
        button.replaceWith(box(data.name || '', rows.length ? sheet(rows) : 'Источник не вернул подробностей.'))
      } catch {
        button.disabled = false
        ctx.notify('Нет подтверждённых данных для этой ревизии. Проверьте права и обновите снимок.')
      }
    }}, label)
  }
  const tabs = [
    ['Обзор', () => el('section',{class:'panel'},el('b', {}, 'Описание'), el('p', {}, description || 'Нет описания в снимке'),
      jobs(ctx, related), branches(p), el('hr',{}), reviewers(ctx, p, false).map(person => div('flex space', person)),
      p.unresolved ? pill(`Открытые замечания: ${p.unresolved}`, 'orange') : null,
      p.conflicted === null ? small('Конфликт не проверен') : null)],
    ['Коммиты', () => box(p.head ? ['Последний коммит: ', el('code', {}, p.head)] : 'Нет данных в снимке',
      load('commits','Запросить до 25 коммитов у провайдера'))],
  ]
  if (hasChecks(p)) tabs.push(['Сборки', () => div('', box(
    p.ci.map(check=>{
      const [color,sign,label]=outcome(check.state)
      return el('details',{class:'fold'},el('summary',{title:label},span(color,sign,' ',check.name || 'CI')),
        div('',check.state!=='SUCCESSFUL' && small(label), check.description && el('p',{},check.description),
          check.url && external('Открыть у провайдера',check.url)))
    }),p.warning && small(p.warning),p.tests && small(p.tests),p.queued && small('Сборка в очереди')),
    p.ci.some(b => b.state === 'FAILED' && b.url) ? load('ci','Запросить у CI подробности первого сбоя') : null)])
  function show(index) {
    panel.replaceChildren(el('nav', { class: 'pr-tabs' }, tabs.map(([label], i) =>
      el('button', { class: i === index ? 'active' : '', onclick: () => show(i) }, label))), tabs[index][1]())
  }
  show(0)
  return el('section', { class: 'pr-page' },
    div('flex wrap detail-key', back(ctx), contour(prProvider(ctx)), el('code', {title:p.id}, `PR #${p.id.split('#').at(-1)}`), status(p),
      p.url ? external('Открыть PR', p.url, 'end textlink') : null),
    el('h1', { class: 'title-back' },
      el('button', {class:'pr-heading',title:p.title,'aria-label':`Полное название: ${p.title}`,
        onclick:()=>ctx.dialog('Название PR',el('p',{class:'pr-original'},p.title))},el('span',{},short))),
    div('flex wrap', p.author ? small(`Автор: ${p.author}`) : null,
      tasks.map(key => key === p.task || ctx.data.linkedTasks?.includes(key) ?
        link(key, 'task', ctx.ws, key, 'internal') : el('code',{},key)), summary(p, false)), verdict(p.ai),panel)
}

function prProvider(ctx) {
  return ctx.providerKey==='jira'?'bitbucket':ctx.providerKey==='github'?'github':'git'
}

export function render(ctx) {
  if (ctx.page==='tasks' && ctx.item!=='settings' && !ctx.data.cards.some(c=>c.group!=='reply')) {
    const local=ctx.providerKey==='local'
    const stale=!local && !ctx.data.synced && !ctx.current?.success
    return div('empty-board panel',
      icon('M3 5h18v14H3z M7 12l3 3 7-7'),
      heading(stale?'Нет свежего снимка':'На доске пока пусто'),
      small(local?'К этому воркспейсу не подключён внешний трекер.':stale?
        'Проверьте синхронизацию вверху страницы.':'Сейчас нет задач и PR, требующих внимания.'),
      div('flex wrap',link('Вид','tasks',ctx.ws,'settings','textlink'),!local && link('Контуры','overview',ctx.ws,'','textlink'),
        link('Работы','jobs',ctx.ws,'','textlink'),link('Планы','plans',ctx.ws,'','textlink')))
  }
  const refs = [...new Set((ctx.data.cards || []).flatMap(c=>c.prs.filter(p=>p.reviewers.length).map(p=>p.id)))]
  return div('',
  ctx.data.stale ? el('p', { class: 'orange' }, 'Снимок устарел или обновляется.') : null,
  ctx.page === 'tasks' ? board(ctx) : ctx.page === 'task' ? task(ctx) : pullRequest(ctx),
  !ctx.data.autoPhotos && ctx.data.canFetchPhotos && refs.length && ctx.item !== 'settings' ? el('button',{class:'textlink',
    onclick:async ({currentTarget:button})=>{
      button.disabled=true
      try {
        const result=await ctx.post('avatars',{prs:refs.slice(0,12)})
        if (!Object.keys(result.photos).length) return ctx.notify('В Bitbucket нет доступных аватаров')
        ctx.savePhotos(result.photos)
      } catch(e) {ctx.notify(e.message)}
      finally {button.disabled=false}
    }},'Загрузить аватары ревьюеров из Bitbucket') : null)
}
