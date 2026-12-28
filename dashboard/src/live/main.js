import {el, route, link, box, pill, icon, brand, localTime} from './dom.js'
import {render as board, showPhotos} from './board.js'
import {render as work} from './work.js'
import {render as access} from './access.js'
import {pickWorkspace, readInbox, watchInbox} from './inbox.js'
import {render as overview, home, sync, sshProfiles, freshness, sourcesPanel, telegramPanel, watchSync} from './overview.js'

const main = document.querySelector('main')
const loading = document.querySelector('#loading')
const caption = document.querySelector('#loading-stage')
let busyTimer, busyClock
function stopLoading() {
  clearTimeout(busyTimer)
  clearInterval(busyClock)
  loading.hidden=true
  main.removeAttribute('aria-busy')
}
function startLoading(stage,delay) {
  stopLoading()
  const start=performance.now()
  main.setAttribute('aria-busy','true')
  const show=()=>{
    loading.hidden=false
    const update=()=>{
      const seconds=(performance.now()-start)/1000
      caption.textContent=seconds<1 ? stage() : `${stage()} · ${seconds.toFixed(1)} с`
    }
    update()
    busyClock=setInterval(update,300)
  }
  if (delay) busyTimer=setTimeout(show,delay)
  else show()
}
const modal = document.querySelector('dialog')
const toast = document.querySelector('#toast')
const screens = {tasks:board, task:board, pr:board, jobs:work, job:work, plans:work, plan:work,
  inbox:access, policies:access, access, overview, resources:overview, rules:overview, system:overview,
  config:connections, addons:installed, events:events}
const preferences = new Map()
const photos = new Map()
const jiraPhotos = new Map()
const tabs = {
  home:['Главная','M3 11l9-8 9 8 M5 10v11h5v-7h4v7h5V10'],
  overview:['Обзор','M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z'],
  tasks:['Доска','M3 4h18v16H3z M9 4v16 M15 4v16'],
  jobs:['Работы','M3 7h18v13H3z M8 7V4h8v3 M3 12h18 M12 11v3'],
  plans:['Планы','M3 4h6v5H3z M6 9v10h6 M6 12h6 M12 10h9v4h-9z M12 17h9v4h-9z'],
  config:['Подключения','M8 3v6 M16 3v6 M5 9h14v2a7 7 0 0 1-14 0z M12 18v4'],
  settings:['Вид доски','M3 5h18v14H3z M9 5v14 M15 5v14'],
  global:['Общие правила','M5 3h14v18H5z M9 8h6 M9 12h6 M9 16h4'],
  rules:['Правила','M5 3h14v18H5z M9 8h6 M9 12h6 M9 16h4'],
  addons:['Аддоны','M3 6h18 M3 12h18 M3 18h18 M8 4v4 M16 10v4 M10 16v4'],
  policies:['Политики','M12 2l9 4v6q-1 7-9 10Q4 19 3 12V6z M8 12l3 3 5-6'],
  resources:['Ресурсы','M3 4h18v7H3z M3 14h18v7H3z M6 8h2 M6 18h2'],
  system:['Система','M3 12h5l3-7 4 14 2-7h4'],
  inbox:['Согласования','M4 3h16v18H4z M8 11l3 3 5-6'],
  events:['Уведомления','M5 16v-6a7 7 0 0 1 14 0v6l2 2H3z M10 21h4'],
}
let key = '', generation = 0, timer, directory = ''
const embedded = location.protocol === 'about:'
let embeddedRoute = ''
let boardChatView

async function watchTakenCard(ctx,preview,rev) {
  let pending=preview.reviews || [preview]
  for (const delay of [3000,7000,15000,30000,60000]) {
    await new Promise(resolve=>setTimeout(resolve,delay))
    if (rev!==generation) return
    try {
      const fresh=await ctx.read('tasks','')
      if (rev!==generation) return
      pending=pending.filter(row=>!ctx.updateBoardJobs(row,fresh.cards))
      if (!pending.length) return
    } catch { /* The launch was delivered; a later snapshot can still show the job. */ }
  }
}
let restorePosition, displayedRoute, scrollFrame
function rememberPosition() {
  if(!embedded || !displayedRoute || main.hasAttribute('aria-busy')) return
  window.opencode?.postMessage({type:'jwu.position',route:displayedRoute,
    x:Math.max(0,main.querySelector('.board,.board-table')?.scrollLeft || 0),y:Math.max(0,window.scrollY)})
}
if(embedded) window.addEventListener('scroll',()=>{
  if(scrollFrame) return
  scrollFrame=requestAnimationFrame(()=>{scrollFrame=0;rememberPosition()})
},{capture:true,passive:true})
const currentRoute = () => embedded ? embeddedRoute : location.hash
let startupTime=''
function timingHint() {
  const button=main.querySelector('.local .sync')
  if (button && startupTime) button.title += ` · ${startupTime}`
}
let connected = false
let cachedHome
let stopInbox

function notify(message, duration=6000) {
  toast.textContent = message
  toast.hidden = false
  clearTimeout(timer)
  if(duration) timer = setTimeout(() => toast.hidden = true, duration)
}

function dialog(title, content) {
  modal.replaceChildren(el('h2', {}, title, el('button', {class:'end', onclick:() => modal.close()}, 'Закрыть')), content)
  if (!modal.open) modal.showModal()
}

function login(message = '') {
  stopInbox?.()
  stopLoading()
  generation++
  cachedHome = undefined
  preferences.clear()
  photos.clear()
  jiraPhotos.clear()
  key = ''
  modal.close()
  modal.replaceChildren()
  toast.hidden = true
  main.removeAttribute('aria-busy')
  const input = el('input', {type:'password', required:true, autocomplete:'off', 'aria-label':'Ключ'})
  main.replaceChildren(el('h1', {}, 'Jwu Dashboard'), box(el('form', {onsubmit:event => {
    event.preventDefault()
    key = input.value.trim()
    input.value = ''
    refresh()
  }}, el('p', {}, 'Введите ключ из терминала владельца. Ключ действует один час.'),
  input, ' ', el('button', {}, 'Открыть'), el('p', {role:'alert'}, message))))
  input.focus()
}

let serial = 0
let lastTiming
function remoteRequest(action, body) {
  return new Promise((resolve,reject)=>{
    const id=++serial
    const start=Date.now()
    function finish(value) {
      clearTimeout(timeout)
      window.removeEventListener('opencode:message',receive)
      if (!value) return reject(Error('Соединение с OpenCode прервано'))
      if (action==='view' && value.received && value.sent) lastTiming={
        start, received:value.received, sent:value.sent, delivered:Date.now()
      }
      resolve(new Response(value.body,{status:value.status}))
    }
    function receive({detail}) {
      if (detail?.type==='jwu.response' && detail.id===id) finish(detail)
    }
    const timeout=setTimeout(()=>finish(null),65000)
    window.addEventListener('opencode:message',receive)
    window.opencode.postMessage({type:'jwu.request',id,action,body:JSON.stringify(body)})
  })
}

async function loadPhotos(ctx, root, rev) {
  const {ws, data, page} = ctx
  const images = data.photos ||= Object.create(null)
  photos.set(ws,images)
  const cards = data.cards || []
  const prs = data.pr ? [data.pr] : data.prs || cards.flatMap(c=>c.prs)
  const refs = [...new Set(prs.filter(p=>[p.author,...p.reviewers.map(r=>r.name)].some(n=>n && !images[n])).map(p=>p.id))]
  async function fetchPhotos(payload) {
    try {
      const result = await request('avatars',{ws,payload})
      if (generation !== rev) return
      const found = result.photos || Object.fromEntries(Object.values(result.people).map(p=>[p.name,p.image]))
      Object.assign(images,found)
      showPhotos(root,found)
    } catch { /* A missing profile must not interrupt navigation. */ }
  }
  if (data.canFetchJiraPhotos) await fetchPhotos({task:data.key})
  if (data.canFetchPhotos) {
    for (let i=0; i<refs.length && generation===rev; i+=6) await fetchPhotos({prs:refs.slice(i,i+6)})
  }
  if (page==='tasks' && data.jiraProfiles) {
    const tasks = new Map(cards.filter(c=>c.task && c.assignee).map(c=>[c.assignee,c.task]))
    for (const [name,task] of tasks) {
      if (generation!==rev) return
      if (!images[name]) await fetchPhotos({task})
    }
  }
}

async function request(action, body) {
  const auth = key
  const response = embedded ? await remoteRequest(action,body) :
    await fetch('./api/' + action, {method:'POST', credentials:'omit', redirect:'error',
    headers:{Authorization:`Bearer ${auth}`, 'Content-Type':'application/json'}, body:JSON.stringify(body)})
  if (auth !== key) throw Error('Сеанс изменился.')
  if (response.status === 401 && !embedded) login('Проверьте ключ и срок его действия.')
  if (!response.ok) throw Error(response.status === 403 ? 'Нет доступа.' :
    'Не удалось подтвердить результат. Обновите данные перед повторным действием.')
  return response.json()
}

function transferHelp(ws,item,missing=false) {
  if(!/^[a-z0-9][a-z0-9._-]*$/.test(ws) || !/^[1-9]\d{0,17}$/.test(item)) return
  const command=`jwu -W ${ws} job transfer ${item} --choose`
  const help=()=>dialog(`Назначить чат · ${ws} №${item}`,el('div',{class:'action-preview'},
    el('p',{},'Откройте отдельный терминал владельца на Mac mini. Выберите чат в папке этого воркспейса.'),
    el('input',{readonly:true,value:command,'aria-label':'Команда для терминала',onfocus:e=>e.target.select()}),
    el('div',{class:'action-note'},'Подтверждайте только после остановки прежней записи. Журнал, ветка и ресурсы останутся у работы.'),
    el('p',{},`Затем в выбранном чате: «Продолжи работу №${item} в ${ws}».`)))
  if(!missing) return help()
  dialog(`Чат работы №${item} недоступен`,el('div',{class:'action-preview'},
    el('p',{},'Не удалось найти или открыть чат на этом сервере. Назначение, журнал и ресурсы сохранены.'),
    el('button',{onclick:help},'Как передать другому чату')))
}

function roleRequest(ws,op,sessionId,version) {
  const seq=++serial
  return new Promise(resolve=>{
    const finish=chats=>{
      clearTimeout(timeout)
      window.removeEventListener('opencode:message',receive)
      resolve(chats)
    }
    const receive=({detail})=>{
      if(detail?.type==='jwu.roleResult' && detail.seq===seq) finish(detail.chats)
    }
    const timeout=setTimeout(()=>finish([]),12000)
    window.addEventListener('opencode:message',receive)
    window.opencode.postMessage({type:'jwu.role',op,ws,seq,sessionId,version})
  })
}

function rolePanel(ctx,ws) {
  if(!embedded || !ctx.writable || !ctx.data.role) return null
  const role=ctx.data.role
  const title=ws?'Оркестратор задач':'Очистка места'
  const selected=el('button',{class:'role-link',onclick:async()=>{
    if(!(await roleRequest(ws,'open',role.id,role.version)).length) notify('Чат недоступен. Выберите другой чат.')
  }},'Открыть чат ↗')
  const root=el('section',{class:'panel role-panel'})
  function confirm(chat) {
    const submit=el('button',{class:'primary',onclick:async()=>{
      submit.disabled=true
      try {
        await ctx.post('chat-role',{id:chat?.id ?? null,directory:chat?.directory || '',version:role.version,confirmed:true},ws)
        modal.close()
        await ctx.refresh()
      } catch {submit.disabled=false;notify('Не удалось сохранить выбор. Обновите страницу и проверьте чат.')}
    }},chat?'Выбрать чат':'Снять привязку')
    dialog(title,el('div',{class:'action-preview'},
      el('b',{title:chat?.directory},chat?.title || 'Снять привязку чата?'),
      el('small',{},ws?'Изменится только ссылка на чат. Никакие команды и сообщения не отправятся.':
        chat?'Выбранный чат получит роль очистки и доступ к чтению и изменению общей памятки. Прежний чат потеряет доступ. Очистка не запустится.':
          'Чат потеряет роль и доступ к общей памятке. Инструкции сохранятся.'),divFooter(submit)))
  }
  const divFooter=button=>el('div',{class:'action-footer'},button)
  async function choose(){
    const list=box()
    const input=el('input',{type:'search',placeholder:'Найти чат по названию','aria-label':'Поиск чата'})
    dialog(title,el('div',{class:'role-picker'},input,list,
      role.id && el('button',{class:'role-clear',onclick:()=>confirm(null)},'Снять привязку')))
    input.focus()
    list.append('Загружаем чаты…')
    const chats=await roleRequest(ws,'list')
    if(!list.isConnected) return
    const draw=()=>{
      const query=input.value.trim().toLowerCase()
      const rows=chats.filter(c=>(c.title+' '+c.directory).toLowerCase().includes(query)).map(c=>
        el('button',{class:'row',title:`Папка чата: ${c.directory}`,onclick:()=>confirm(c)},
          el('span',{class:'grow'},el('b',{},c.title),chats.some(other=>other.id!==c.id && other.title===c.title) &&
            el('small',{},`${c.directory.split('/').filter(Boolean).at(-1) || '/'} · ${c.id.slice(-6)}`)),
          c.id===role.id?'✓':null))
      list.replaceChildren(...(rows.length?rows:[el('p',{},chats.length?'Нет совпадений':'Нет доступных чатов. Откройте чат в OpenCode и повторите.')]))
    }
    input.addEventListener('input',draw)
    draw()
  }
  const change=role.id?'Сменить чат':'Выбрать чат'
  root.append(el('span',{class:'role-icon'},icon(ws?'M5 4h14v11H9l-4 4z M9 9h6':'M3 13l3-8h12l3 8v6H3z M3 13h18 M16 16h1')),
    el('div',{class:'role-info'},el('small',{},title),role.id?selected:
      el('button',{class:'role-link',onclick:choose},change)),
    role.id?el('button',{class:'role-change',title:change,'aria-label':change,onclick:choose},
      icon('M4 7h16l-4-4 M20 17H4l4 4')):el('span',{}))
  const requestButton=el('button',{class:'cleanup-request',disabled:true},'Запросить очистку')
  if(!ws && role.id) root.append(requestButton)
  if(role.id) roleRequest(ws,'get',role.id).then(([chat])=>{
    selected.replaceChildren(el('span',{},chat?.title || 'Чат недоступен'))
    if(chat) selected.append(icon('M6 18L18 6 M7 6h11v11'))
    selected.disabled=!chat
    selected.title=chat?.directory || ''
    if(ws || chat?.id!==role.id) return
    requestButton.disabled=false
    requestButton.addEventListener('click',()=>{
      const submit=el('button',{onclick:async()=>{
        if(submit.disabled || requestButton.disabled) return
        submit.disabled=requestButton.disabled=true
        let message
        try {
          const result=await ctx.post('request-cleanup',{id:role.id,version:role.version,directory:chat.directory,confirmed:true},'')
          message=result.sent?'Запрос отправлен. Ответ появится в чате очистки.':result.error
        } catch { /* An interrupted response does not prove that the request failed. */ }
        if(submit.isConnected) modal.close()
        requestButton.disabled=false
        notify(message || 'Доставка не подтверждена. Проверьте чат перед повтором.')
      }},'Отправить запрос')
      dialog('Запросить очистку',el('div',{class:'action-preview'},
        el('b',{},chat.title),
        el('p',{},'Чат проверит диск с учётом ваших инструкций и предложит, что можно убрать и сколько места освободится.'),
        el('small',{},'Будет использован лимит модели этого чата. Ничего не удалится и не остановится.'),divFooter(submit)))
    })
  })
  if(!ws && typeof ctx.data.cleanupInstructions==='string'){
    let previous=ctx.data.cleanupInstructions
    const content=el('p',{},previous || 'Инструкций пока нет.')
    const edit=el('button',{onclick:()=>{
      const field=el('textarea',{class:'cleanup-editor',maxlength:4000,'aria-label':'Инструкции по очистке',
        placeholder:'Что не трогать, какие папки и ресурсы проверять в первую очередь'})
      field.value=previous
      const error=el('small',{role:'alert'})
      const save=el('button',{onclick:async()=>{
        if(save.disabled) return
        save.disabled=field.disabled=true
        try {
          const result=await ctx.post('chat-role',{role:'cleanup',instructions:field.value,previous},'')
          if(result.instructions!==field.value) throw Error()
          previous=ctx.data.cleanupInstructions=result.instructions
          content.replaceChildren(previous || 'Инструкций пока нет.')
          if(field.isConnected) modal.close()
        } catch {
          save.disabled=field.disabled=false
          error.replaceChildren('Не удалось сохранить. Скопируйте текст и обновите страницу: памятка могла измениться в чате.')
        }
      }},'Сохранить')
      dialog('Инструкции по очистке',el('div',{class:'action-preview'},
        el('small',{},'Общие для всех воркспейсов. Сохраняются при смене чата. Не указывайте секреты.'),
        field,error,divFooter(save)))
      field.focus()
    }},'Изменить инструкции')
    root.append(el('details',{class:'cleanup-notes'},el('summary',{},'Инструкции по очистке'),
      content,edit,el('p',{},'В выбранном чате можно попросить запомнить исключения и приоритеты. Удаление требует отдельного согласия.')))
  }
  return root
}

function connections({data}) {
  return el('div',{},sourcesPanel(data),telegramPanel(data),
    el('h2',{},'Стенды SSH'),sshProfiles(data.servers))
}

function installed({data}) {
  const descriptions=new Map([
    ['claude-workers','Запуск и контроль внешних сессий Claude Code через Remote Control по команде пользователя.'],
    ['graphify','Индексация исходного кода и поиск связей между файлами.'],
    ['matrix','Работа с чатами и вложениями Matrix.'],
    ['telegram','Уведомления и согласования через Telegram.'],
  ])
  return el('div',{id:'installed'},el('h2',{},'Аддоны Jwu'),el('p',{class:'muted'},'Общие для всех воркспейсов этого сервера.'),
    box(data.addons.map(a=>el('div',{class:'row'},el('span',{class:'grow'},el('b',{},a.name),
      el('small',{},descriptions.get(a.name) || '')),el('small',{},a.version),
      pill(a.active?'Включён':a.state,a.active?'green':'muted')))))
}

function events(ctx) {
  const {ws,data,current,spaces} = ctx
  let onlyNew = false
  const list = box()
  const toggle = el('button',{onclick:()=>{onlyNew=!onlyNew;draw()}})
  function draw() {
    toggle.textContent = onlyNew ? 'Показать все' : `Новые · ${current.unread}`
    const rows = data.events.filter(m=>!onlyNew || !m.seen)
    list.replaceChildren(...(rows.length ? rows.map(m => el('div',{class:'row'},
      el('time',{},m.date.slice(11,16)),el('span',{class:'grow'},el('b',{class:m.seen?'':'blue'},m.title || m.source),
        el('small',{},m.author)),m.seen ? null : pill('Новое'))) : ['Нет уведомлений']))
  }
  draw()
  return el('div',{},el('nav',{class:'inbox-tabs'},link('Активные','inbox',ws,'','events-active'),link('История','inbox',ws,'history'),
    link(`Уведомления · ${current.unread}`,'events',ws,'','active')),
  el('div',{class:'flex wrap'},el('small',{},`Уведомления только для ${current.name} · ${ws}`),
    spaces.length > 1 && el('button',{onclick:()=>pickWorkspace(ctx,'events',spaces)},'Сменить воркспейс')),
  el('div',{class:'flex wrap tools'},toggle,el('small',{class:'end'},'Последние 100 упоминаний')),list)
}

function header(spaces, current, ctx) {
  const {page, writable} = ctx
  const parent = page === 'tasks' && ctx.item === 'settings' ? 'settings' :
    page === 'rules' && ctx.item === 'global' ? 'global' :
    ({task:'tasks',pr:'tasks',job:'jobs',plan:'plans',access:'policies'})[page] || page
  const global = ['home','addons','resources','system','global','inbox','events','access'].includes(parent) || page === 'access'
  const contour = s => el('span',{class:'contour',title:s.provider,'aria-label':s.provider},brand(s.providerKey))
  const choices = current ? [current] : spaces
  const errors=choices.filter(s=>s.failed?.length)
  const warning=errors.length ? el('button',{class:'sync-alert',title:'Ошибки синхронизации',
    'aria-label':'Ошибки синхронизации',onclick:()=>dialog('Ошибки синхронизации',box(errors.map(s=>
      link([el('b',{},s.name),el('span',{class:'grow'},s.failed.join(', ')),el('small',{},localTime(s.attempt))],
        'system',s.slug,'','row'))))},icon('M12 7v6 M12 17v.1 M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0')) : null
  const tab = p => [icon(tabs[p][1]), tabs[p][0]]
  const entry = p => {
    const active = p === parent
    const label = [tab(p), active && el('span',{class:'end'},parent === page ? '✓' : 'К списку')]
    if (p === 'addons') return link(label,'addons','','',active?'active':'')
    if (p === 'settings') return link(label,'tasks',current.slug,'settings',active?'active':'')
    if (p === 'global') return choices.length ? link(label,'rules',choices[0].slug,'global',active?'active':'') : null
    if (p === 'home' || choices.length === 1) {
      return link(label,p,p === 'home' ? '' : choices[0].slug,'',active ? 'active' : '')
    }
    return el('a',{href:'#',onclick:e=>{
      e.preventDefault()
      dialog(tabs[p][0],box(spaces.map(s => link([contour(s),s.name],p,s.slug,'','row'))))
    }},label)
  }
  const inbox = link(icon(tabs.inbox[1]),'inbox',current?.slug || '','','inbox-icon')
  const menu = global ? ['resources','system','addons','global','policies'] :
    ['overview','tasks','jobs','plans','config','rules','policies','settings']
  const title = global ? 'Jwu' : link([contour(current),current.name],'overview',current.slug,'','workspace-title')
  document.title = `Jwu · ${current && (page!=='inbox' || ctx.data.local) ? current.name+' / ' : ''}${tabs[parent][0]}`
  ctx.roleBadge = pill(writable ? 'Владелец' : 'Чтение', writable ? 'orange' : 'muted')
  return el('div',{class:'local'},el('h1',{},title),
    !global ? sync(ctx,current) : page === 'home' && el('button',{class:'sync',title:'Обновить локальные данные',
      'aria-label':'Обновить локальные данные',onclick:refresh},
    icon('M20 4v6h-6 M4 20v-6h6 M20 10a8 8 0 0 0-15-2 M4 14a8 8 0 0 0 15 2')),
    !global && freshness(ctx,current),warning,inbox, el('details',{class:'switch'},el('summary',{'aria-label':current?'Раздел воркспейса':'Раздел'},
      el('span',{},tab(parent))),el('div',{class:'panel'},entry('home'), !global && el('hr'),menu.map(entry),
      global && [el('hr'),el('small',{},'Воркспейсы'),spaces.map(s=>link([contour(s),s.name],'overview',s.slug)),
      el('hr'),ctx.roleBadge,
      !embedded && el('button',{onclick:()=>login()},'Выйти')])))
}

function go(page, ws, item) {
  if (embedded) {
    embeddedRoute=route(page,ws,item)
    return refresh()
  }
  location.hash = route(page, ws, item)
}

let upcomingBoard
let syncTimer
function followSync(ctx,spaces,rev) {
  clearTimeout(syncTimer)
  for (const space of spaces) watchSync(ctx,space)
  const visible=spaces.filter(s=>s.syncable && (ctx.page==='home' || ctx.ws===s.slug))
  async function check() {
    if (generation!==rev) return
    if (!document.hidden) {
      await Promise.allSettled(visible.map(async space=>{
        if (space.syncJob?.state==='running') return
        const job=await ctx.syncStatus(space.slug)
        if (generation!==rev || job.state!=='running') return
        space.syncJob=job
        watchSync(ctx,space)
      }))
    }
    if (generation===rev) syncTimer=setTimeout(check,10000)
  }
  if (visible.length) syncTimer=setTimeout(check,10000)
}

function savePreferences(ws,values) {
  if (embedded) return window.opencode?.postMessage({type:'jwu.cardSettings',ws,values})
  try { localStorage.setItem(`jwu.cards:${ws}`,JSON.stringify(values)) }
  catch { notify('Вид изменён только до закрытия вкладки.') }
}

async function refresh(clicked=Date.now()) {
  if (typeof clicked!=='number') clicked=Date.now()
  if (!embedded && !key) return login()
  stopInbox?.()
  const rev = ++generation
  boardChatView=undefined
  modal.close()
  modal.replaceChildren()
  let stage='Воркспейсы'
  startLoading(()=>stage,main.childElementCount ? 200 : 0)
  try {
    const routeNow = currentRoute()
    const isCurrent = () => rev===generation && routeNow===currentRoute()
    const useCache = embedded && cachedHome && Date.now()-cachedHome.time < 30000 &&
      !routeNow.startsWith('#home') && cachedHome.value.data.spaces.some(s=>routeNow.split('/')[1]===encodeURIComponent(s.slug))
    const summary = useCache ? cachedHome.value : await request('view', {page:'home', directory:routeNow ? '' : directory})
    if (rev !== generation) return
    if (embedded && !useCache) cachedHome = {time:Date.now(),value:summary}
    const {spaces} = summary.data
    if (!currentRoute() && summary.data.context) return go('overview', summary.data.context)
    let [page, ws, item = ''] = currentRoute().slice(1).split('/').map(decodeURIComponent)
    let current = spaces.find(s => s.slug === ws)
    if (page==='addons' || (page==='inbox' && !current)) {
      ws=''
      current=undefined
    } else if (!current || !Object.hasOwn(screens, page)) {
      page = 'home'
      current = undefined
    }
    stage=tabs[page]?.[0] || ({pr:'Ревью',task:'Задача',job:'Работа',plan:'План'})[page] || 'Данные Jwu'
    const prepared=upcomingBoard
    upcomingBoard=undefined
    const reuse=current && page==='tasks' && !item && prepared?.ws===ws && prepared.success===current.success &&
      Date.now()-prepared.start<10000 && prepared.writable===summary.writable
    let view = summary
    if (page==='inbox') {
      try { view = await readInbox(request) }
      catch (error) {
        if (rev!==generation || !spaces.length) throw error
        current ||= spaces[0]
        ws = current.slug
        view = await readInbox(request,current)
      }
    } else if (current || page==='addons') {
      view = (reuse && await prepared.result) || await request('view', {ws, page:page === 'config' ? 'overview' : page,
        item: page === 'tasks' && item === 'settings' ? '' : item})
    }
    const {data, writable} = view
    if (rev !== generation) return
    const post = async (action, payload, slug = ws) => {
      if (!isCurrent() || !(ctx.writable || action==='plan' && data.canManagePlans && slug===ws))
        throw Error('Обновите страницу и проверьте доступ.')
      cachedHome = undefined
      upcomingBoard=undefined
      return request(action, {ws:slug, payload})
    }
    const render = page === 'home' ? home : screens[page]
    if (current && data.syncJob) current.syncJob=data.syncJob
    const read = async (page, item) => (await request('view', {page, item, ws})).data
    if (current && !preferences.has(ws)) {
      let saved
      if (!embedded) {
        try {saved=JSON.parse(localStorage.getItem(`jwu.cards:${ws}`))} catch { /* optional */ }
      }
      preferences.set(ws,{...saved})
    }
    if (current && photos.has(ws)) data.photos = photos.get(ws)
    if (page === 'task' && jiraPhotos.has(ws+':'+item)) data.people = jiraPhotos.get(ws+':'+item)
    const savePeople = people => {
      if (rev !== generation) return
      jiraPhotos.set(ws+':'+item,people)
      refresh()
    }
    const savePhotos = images => {
      if (rev !== generation) return
      photos.set(ws,images)
      refresh()
    }
    const ctx = {page, ws, item, data, writable, spaces, read, post, isCurrent, refresh:()=>{cachedHome=undefined;return refresh()},
      syncStatus:async (slug,id='')=>(await request('view',{page:'sync-status',ws:slug,item:id})).data,
      syncFinished:slug=>{
        cachedHome=undefined
        upcomingBoard=undefined
        const route=currentRoute().split('/')
        if (page!=='inbox' && (route[0]==='#home' || !route[0] || route[1]===encodeURIComponent(slug)) && !modal.open &&
            !main.querySelector('input:focus,textarea:focus,select:focus')) refresh()
      },
      rolePanel,go, notify, dialog, preferences:preferences.get(ws), savePreferences:values=>savePreferences(ws,values),
      launchModels:async(preview,directory)=>(await request('launch-models',{ws,payload:{preview,directory}})).models,
      launchJob:async(preview,directory,model)=>{
        const name=preview.reviews ? `Ревью · ${preview.reviews.length} PR` :
          [...new Set([preview.task,preview.key].filter(Boolean))].join(' · ')
        modal.close()
        notify(`${name} · Передаю задачу воркеру…`,0)
        let result
        try {result=await post('launch',{preview,directory,model,confirmed:true})}
        catch {result={error:'Запуск не подтверждён. Сначала проверьте «Работы» и список чатов.'}}
        const delivered=result?.started===true
        if (delivered && ctx.updateBoardJobs && rev===generation) void watchTakenCard(ctx,preview,rev)
        const detail=delivered ? (preview.reviews ? 'Поручение передано одному воркеру. Он проверит список и возьмёт ревью.' :
          'Задача передана воркеру. Сейчас он проверит карточку и возьмёт её в работу.') :
          result?.error || 'Проверьте «Работы» и список чатов перед повторным запуском.'
        notify(`${name} · ${detail}`,delivered?8000:12000)
        return delivered
      },
      transferHelp:job=>transferHelp(ws,String(job.id)),
      openJobChat:(job,sessionId)=>{
        if(!embedded || !window.opencode || !writable) return transferHelp(ws,String(job.id),true)
        window.opencode.postMessage({type:'jwu.openJobChat',ws,item:String(job.id),sessionId})
      },
      providerKey:current?.providerKey, current, savePhotos, savePeople}
    const body = render(ctx)
    if (embedded && writable && page==='tasks' && !item && ctx.setBoardChat) {
      boardChatView=ctx
      ctx.lookupBoardChats=ids=>{
        const items=[...new Set(ids)]
        for (let i=0;i<items.length;i+=50)
          window.opencode.postMessage({type:'jwu.boardChats',seq:rev,ws,items:items.slice(i,i+50)})
      }
      ctx.lookupBoardChats(data.cards.filter(c=>c.group!=='reply').flatMap(c=>
        c.jobs.filter(j=>j.status==='active').map(j=>String(j.id))))
    }
    main.replaceChildren(header(spaces, current, ctx), body)
    stopInbox = watchInbox(ctx,summary,main,request,isCurrent)
    if(embedded) {
      displayedRoute=page==='home'?route('home'):route(page,ws,item)
      if(restorePosition?.route===displayedRoute) {
        window.scrollTo(0,restorePosition.y)
        const board=main.querySelector('.board,.board-table')
        if(board) board.scrollLeft=restorePosition.x
      }
      restorePosition=undefined
    }
    followSync(ctx,spaces,rev)
    if (embedded && current?.syncable && ['jobs','overview'].includes(page)) {
      const warm=()=>{
        if (rev!==generation || upcomingBoard) return
        upcomingBoard={ws,writable,success:current.success,start:Date.now(),
          result:request('view',{page:'tasks',ws,item:''}).catch(()=>null)}
      }
      body.addEventListener('pointerover',e=>{if(e.target.closest('a[href^="#tasks/"]')) warm()})
      main.querySelector('.local .switch')?.addEventListener('toggle',e=>{if(e.target.open)warm()})
    }
    if (data.autoPhotos && item!=='settings' && !(page==='tasks' && ctx.preferences.avatars===false)) void loadPhotos(ctx,body,rev)
    timingHint()
    if (embedded) {
      window.opencode?.postMessage({type:'jwu.visible'})
      const timing=lastTiming
      requestAnimationFrame(()=>requestAnimationFrame(()=>{
        if (rev!==generation) return
        window.opencode?.postMessage({type:'jwu.drawn'})
        if (!timing || page==='home') return
        const ms = n => `${Math.max(0,Math.round(n))} мс`
        const elapsed=Date.now()-clicked
        const report=`${stage}: ${ms(elapsed)} · до запроса ${ms(timing.start-clicked)} · в OpenCode ${ms(timing.received-timing.start)} · RPC ${ms(timing.sent-timing.received)} · обратно ${ms(timing.delivered-timing.sent)} · кадр ${ms(Date.now()-timing.delivered)}`
        const button=main.querySelector('.local .sync')
        if (button) button.title+=' · '+report
      }))
    }
  } catch (e) {
    cachedHome = undefined
    if (rev === generation) main.replaceChildren(box(el('p', {role:'alert'}, e.message === 'Нет доступа.' ?
      'Нет доступа.' : embedded ? 'Не удалось открыть раздел. Проверьте подключение OpenCode и запуск jwu web --opencode на сервере.' :
        e instanceof TypeError ? 'Нет связи с Dashboard или ошибка отображения.' : 'Не удалось открыть раздел.'),
      link('Главная', 'home'), ' ', el('button', {onclick:refresh}, 'Повторить'),
      !embedded && el('button', {onclick:() => login()}, 'Выйти')))
  } finally {
    if (rev === generation) {
      stopLoading()
      if(main.contains(document.querySelector('.local'))) rememberPosition()
    }
  }
}

window.addEventListener('hashchange', refresh)
document.addEventListener('click', e => {
  const external = e.target.closest('a[href^="https://"]')
  if (embedded && external && !e.defaultPrevented) {
    e.preventDefault()
    if (e.isTrusted) window.opencode.postMessage({type:'jwu.openLink',url:external.href})
  }
  const a = e.target.closest('a[href^="#"]')
  if (embedded && a && !e.defaultPrevented) {
    e.preventDefault()
    embeddedRoute=a.getAttribute('href')
    refresh(performance.timeOrigin+e.timeStamp)
  }
  for (const menu of document.querySelectorAll('.switch[open]')) {
    if (!menu.contains(e.target) || e.target.closest('a')) menu.open = false
  }
})
window.addEventListener('opencode:message', ({detail}) => {
  if (embedded && detail?.type==='jwu.boardChat' && detail.seq===generation && boardChatView?.ws===detail.ws &&
      typeof detail.title==='string' && typeof detail.sessionId==='string') {
    boardChatView?.setBoardChat(detail.item,detail)
    return
  }
  if (embedded && detail?.type==='jwu.roleMissing') return notify('Чат недоступен. Выберите другой чат.')
  if (embedded && detail?.type==='jwu.chatUnavailable') {
    if (boardChatView?.ws===detail.ws) boardChatView?.setBoardChat(detail.item,null)
    if(currentRoute().split('/')[1]===encodeURIComponent(detail.ws)) transferHelp(detail.ws,detail.item,true)
    return
  }
  if (embedded && detail?.type==='jwu.settingsUnavailable') return notify('Вид изменён только до закрытия вкладки.')
  if (embedded && detail?.type==='jwu.linkUnavailable') {
    dialog('Ссылка для браузера',el('input',{readonly:true,value:detail.url,'aria-label':'Адрес',onfocus:e=>e.target.select()}))
    return
  }
  if (embedded && detail?.type==='jwu.timing' && typeof detail.text==='string') {
    startupTime=detail.text
    timingHint()
    return
  }
  if (embedded && detail?.type==='jwu.navigate' && Object.hasOwn(screens,detail.page)) {
    go(detail.page,detail.ws,detail.item)
    return
  }
  if (detail?.type !== 'jwu.context') return
  const initial = !connected
  if(initial && embedded && detail.position?.route) {
    restorePosition=detail.position
    embeddedRoute=restorePosition.route
  }
  if (initial && detail.settings) {
    for (const [slug,values] of Object.entries(detail.settings)) preferences.set(slug,values)
  }
  connected = true
  if (['dark','light'].includes(detail.theme)) document.documentElement.style.colorScheme = detail.theme
  if (typeof detail.directory === 'string' && directory !== detail.directory) {
    directory = detail.directory
    if (!initial && (embedded || key) && !currentRoute()) refresh()
  }
  if (embedded && initial) refresh()
})
window.opencode?.postMessage({type:'jwu.ready'})
if (embedded) {
  if (!connected) startLoading(()=>'Подключение к OpenCode',0)
  setTimeout(()=>{
    if (connected) return
    caption.textContent='Ожидание OpenCode…'
    window.opencode?.postMessage({type:'jwu.ready'})
  },3000)
} else {
  window.addEventListener('pagehide', () => login())
  login()
}
