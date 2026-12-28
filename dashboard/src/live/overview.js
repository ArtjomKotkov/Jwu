import {el, link, box, pill, sheet, brand, icon, localTime} from './dom.js'

const title = (...nodes) => el('h2', {}, nodes)
const div = (cls, ...nodes) => el('div', {class:cls}, nodes)
const small = (value, cls) => el('small', {class:cls}, value)
const bold = value => el('b', {}, value)
const panel = (...nodes) => el('section', {class:'panel'}, nodes)
const row = (name, value) => div('row', el('span', {class:'muted label'}, name), el('span', {class:'grow'}, value))
const date = localTime
function bytes(n) {
  if (n == null) return 'Нет данных'
  const unit = n > 0 ? Math.min(4, Math.floor(Math.log(n)/Math.log(1024))) : 0
  return `${(n / 1024 ** unit).toLocaleString('ru', {maximumFractionDigits:1})} ${['Б','КиБ','МиБ','ГиБ','ТиБ'][unit]}`
}
const telegram = s => s.telegram ? 'Чат настроен' : 'Чат не настроен'
const contour = (s, full = false) => el('span', {class:'contour', title:s.provider, 'aria-label':s.provider},
  brand(s.providerKey), full && s.provider)

export function updatedAgo(value, now=Date.now()) {
  const minutes=Math.max(0,Math.floor((now-Date.parse(value))/60000))
  if (!Number.isFinite(minutes)) return ''
  if (!minutes) return 'Обновлено только что'
  if (minutes<60) return `Обновлено ${minutes} мин назад`
  if (minutes<1440) return `Обновлено ${Math.floor(minutes/60)} ч назад`
  return `Обновлено ${Math.floor(minutes/1440)} дн назад`
}

export function freshness(ctx,space) {
  const stamp=ctx.data.synced || ctx.data.success || space.success
  if (!space.syncable || !stamp) return null
  const node=el('time',{class:'freshness',datetime:stamp,title:date(stamp)},updatedAgo(stamp))
  function tick(){
    if (!node.isConnected) return
    node.textContent=updatedAgo(stamp)
    setTimeout(tick,15000)
  }
  setTimeout(tick,15000)
  return node
}

const syncing=new Set()

function paintSync(slug,busy) {
  for (const button of document.querySelectorAll('.sync[data-workspace]')) {
    if (button.dataset.workspace!==slug) continue
    button.disabled=busy
    button.setAttribute('aria-busy',String(busy))
    button.setAttribute('aria-label',busy?'Синхронизация…':button.title)
    button.querySelector('.sync-caption').hidden=!busy
  }
}

export function watchSync(ctx, space, start) {
  const slug=space.slug
  if (syncing.has(slug)) return paintSync(slug,true)
  if (!start && space.syncJob?.state!=='running') return
  syncing.add(slug)
  paintSync(slug,true)
  async function run(){
    let result,errors=0
    try {
      result=start ? await start() : space.syncJob
      const id=result.id
      while (result.state==='running') {
        await new Promise(resolve=>setTimeout(resolve,2000))
        try {
          result=await ctx.syncStatus(slug,id)
          errors=0
        } catch (error) {
          if (++errors<4) continue
          throw error
        }
        if (!id || id!==result.id) throw Error('Связь с обновлением потеряна. Проверьте время снимка.')
      }
      if (result.state==='error') throw Error(result.error)
      if (start || result.failed.length) ctx.notify(`${space.name}: `+(result.failed.length ? 'не обновились: '+result.failed.join(', ') : 'данные обновлены'))
    } catch(e) {
      ctx.notify(`${space.name}: ${e.message}`)
    } finally {
      syncing.delete(slug)
      paintSync(slug,false)
      ctx.syncFinished(slug)
    }
  }
  void run()
}

export function sync(ctx, space) {
  const disabled = !space.syncable || !ctx.writable
  const label = disabled ? 'Обновить локальные данные' : `Синхронизировать ${space.name}`
  const stamp = (space.slug === ctx.ws && (ctx.data.synced || ctx.data.success)) || space.success
  const hint = space.syncable ? `${label} · Снимок: ${date(stamp)}` : label
  return el('button', {class:'sync', 'aria-label':hint, 'data-label':label, title:hint, 'data-workspace':space.slug, onclick:() => {
    if (disabled) {
      return ctx.refresh()
    }
    const button = el('button', {onclick:() => {
      button.disabled = true
      button.closest('dialog')?.close()
      watchSync(ctx,space,()=>ctx.post('sync',{confirm:space.slug,version:space.version},space.slug))
    }}, 'Синхронизировать')
    ctx.dialog('Синхронизация', div('action-preview',
      div('flex wrap',contour(space),bold(space.name),pill(space.provider,'muted')),
      small(`Последнее обновление: ${date(stamp)}`),
      div('action-note','Обновить задачи и PR в Jwu. Уведомления придут при следующей плановой синхронизации.'),
      div('action-footer',button)))
  }}, icon('M20 4v6h-6 M4 20v-6h6 M20 10a8 8 0 0 0-15-2 M4 14a8 8 0 0 0 15 2'),
    el('span',{class:'sync-caption',hidden:true},'Синхронизация…'))
}

function pathChart(paths,ws) {
  const max=Math.max(1,...paths.map(p=>p.bytes))
  return div('path-chart',paths.map(p=>{
    const bar=el('i',{})
    bar.style.width=`${100*p.bytes/max}%`
    return link([el('code',{title:p.path},p.path),small(`#${p.job}`),bold(bytes(p.bytes)),bar],
      'job',ws,p.job,'path-size')
  }))
}

function storage(ctx, spaces=ctx.data.spaces) {
  function segment(size, cls) {
    const node = el('i', {class:cls})
    node.style.flexGrow = size
    if (!cls) node.style.background = 'transparent'
    return node
  }
  const rows=div('drive-spaces')
  const header=el('summary',{title:'Показать или скрыть распределение места'})
  const refresh=el('button',{class:'drive-refresh','aria-label':'Обновить сведения о диске',onclick:async e=>{
    e.preventDefault()
    e.stopPropagation()
    if(!refresh.disabled) await measure('disk-refresh')
  }})
  function busy(value){
    refresh.disabled=value
    refresh.setAttribute('aria-busy',String(value))
    refresh.replaceChildren(value?'Считаем…':'↻ Обновить')
  }
  async function measure(page){
    busy(true)
    try {
      const data=await ctx.read(page)
      update(data.spaces.filter(s=>spaces.some(old=>old.slug===s.slug)),data)
    } catch {
      busy(false)
      ctx.notify('Не удалось обновить замер диска. Сохранены предыдущие данные.')
    }
  }
  function update(items,{total,free,database}){
    if (!rows.isConnected && rows.childElementCount) return
    const used=total-free
    const other=Math.max(0,used-database)
    const running=items.some(s=>s.usage?.measuring)
    busy(running)
    header.replaceChildren(div('flex space wrap',div('flex',bold('Диск'),ctx.writable && refresh),
      small(`${bytes(used)} из ${bytes(total)} занято · ${Math.round(100 * used / total)}% ⌄`)),
      div('bar',segment(database,'blue'),segment(other,'muted'),segment(free)),
      div('flex wrap space',small(`База Jwu · ${bytes(database)}`,'blue'),
        small(`Остальное · ${bytes(other)}`),small(`Свободно · ${bytes(free)}`)))
    const expanded=new Set([...rows.querySelectorAll('details[open]')].map(n=>n.dataset.ws))
    const shared=items.find(s=>s.usage?.backups?.bytes!=null)?.usage || items[0]?.usage
    const values=items.map(s=>({name:s.name,bytes:s.usage?.bytes}))
    values.push({name:'База',bytes:database},{name:'Копии БД и окружения',bytes:shared?.backups?.bytes})
    const palette=['#3579df','#17947d','#9868d8','#d99826','#cf6b85']
    const parts=values.filter(v=>v.bytes>0)
    const sum=parts.reduce((total,v)=>total+v.bytes,0)
    let at=0
    const stops=parts.map((v,i)=>{
      const start=at
      at+=v.bytes/sum*100
      return `${palette[i%palette.length]} ${start}% ${at}%`
    })
    const ring=div('size-ring',bold(bytes(sum)))
    if (sum) ring.style.background=`conic-gradient(${stops.join(',')})`
    const plot=div('usage-plot',ring,div('size-legend',parts.map((v,i)=>{
      const dot=el('i',{})
      dot.style.background=palette[i%palette.length]
      return div('',dot,v.name,bold(bytes(v.bytes)))
    })))
    rows.replaceChildren(plot,...items.map(s=>{
      const usage=s.usage || {}
      const size=usage.bytes==null ? usage.measuring?'Считаем…':'Ожидает замера' :
        `${usage.partial?'от ':''}${bytes(usage.bytes)}`
      return el('details',{'data-ws':s.slug,open:expanded.has(s.slug)},
        el('summary',{},bold(s.name),small(usage.measuredAt ? date(usage.measuredAt) : ''),bold(size)),
        div('',pathChart(usage.paths || [],s.slug),link('Все ресурсы ›','resources',s.slug,'','drive-link')))
    }),div('shared-paths',[shared?.databasePath,shared?.backups?.path].filter(Boolean).map(path=>el('code',{},path))))
    if (running) setTimeout(()=>{if(rows.isConnected) measure('home')},3000)
  }
  update(spaces,ctx.data)
  return el('section', {class:'panel drive'}, el('details', {},header,
    el('div', {},bold('Измеренные данные Jwu'),rows,small('Рабочие копии, отчёты, база и резервные копии · обновление каждые 15 минут.'))))
}

function telegramIcon() {
  const svg = icon('M4 11L19 5Q20 5 19 8L17 18Q17 20 15 18L10 15L16 9L8 14L4 13Q2 12 4 11')
  svg.setAttribute('width','18')
  svg.setAttribute('height','18')
  Object.assign(svg.style, {verticalAlign:'-4px', background:'#239edb', borderRadius:'50%', fill:'white', stroke:'none'})
  return svg
}

function chart(name, status, unit, footer, values=[]) {
  const max=Math.max(1,...values)
  const total=values.reduce((a,b)=>a+b,0)
  const bars=values.map((v,i)=>{
    const node=el('i',{title:`${(values.length-i)*2}–${(values.length-i-1)*2} мин назад: ${v}`})
    node.style.height=v ? `${v/max*100}%` : '2px'
    if(!v) node.style.background='var(--line)'
    return node
  })
  return panel(div('flex space', bold(name),status),
    div('chart',bars),
    div('flex space', small('За час'), small(`${unit}: ${total}`), small('Сейчас')),
    el('hr'), div('flex space', footer))
}

export function home(ctx) {
  const {spaces, last_pass} = ctx.data
  const {daemon={},telegram:bot={}}=ctx.data.health || {}
  const chats = spaces.filter(s => s.telegram)
  const diagnosticsLink = spaces.length === 1 ?
    link('Диагностика и место ›', 'system', spaces[0].slug, '', 'end muted') :
    spaces.length > 1 && el('a', {class:'end muted', href:'#', onclick:event => {
      event.preventDefault()
      ctx.dialog('Система', box(spaces.map(s => link([contour(s),s.name], 'system', s.slug, '', 'row'))))
    }}, 'Диагностика и место ›')
  return el('div', {}, title('Воркспейсы ', pill(spaces.length,'muted')),
    div('grid ws', spaces.map(s => panel(
      link([el('h3', {}, contour(s), s.name), el('small', {title:'Последняя синхронизация'},
        !s.syncable ? 'Локально' : s.failed.length ? 'Неполные данные' :
          s.success ? ['Обновлено ', el('time', {title:date(s.success)}, new Date(s.success).toDateString()===new Date().toDateString()
            ? new Date(s.success).toLocaleTimeString('ru',{hour:'2-digit',minute:'2-digit'})
            : new Date(s.success).toLocaleDateString('ru',{day:'2-digit',month:'2-digit'}))] : 'Нет данных')], 'overview', s.slug), sync(ctx,s)))),
    storage(ctx),
    ctx.rolePanel?.(ctx,''),
    title('Система ', diagnosticsLink),
    div('grid systems',
      chart('Демон Jwu', daemon.running==null ? pill('Нет статуса','muted') :
        daemon.running ? pill('Работает','green') : pill('Остановлен','red'), 'Синхронизации',
        [small('Последний проход'), small(date(daemon.last || last_pass))],daemon.buckets),
      chart([telegramIcon(), ' Telegram'],chats.length ? pill('Настроен','blue') :
        pill('Не настроен','muted'),'События',
        [small(bot.last?`Последнее событие: ${date(bot.last)}`:'Нет записанных событий'),
          small('Заметки и согласования через бота')],bot.buckets)))
}

function resources(ctx) {
  const root=div('')
  function draw(data) {
    root.replaceChildren(resourceList(data,ctx.ws))
    if (data.measuring) setTimeout(async()=>{
      if(!root.isConnected) return
      try {
        const next=await ctx.read('resources')
        if (root.isConnected) draw(next)
      } catch {root.prepend(small('Не удалось получить свежий замер'))}
    },3000)
  }
  draw(ctx.data)
  return root
}

function resourceList(d,ws) {
  const kinds={path:'Путь',image:'Образ Docker',container:'Контейнер',network:'Сеть Docker',compose:'Compose',
    worktree:'Рабочая копия',report:'Отчёт',port:'Порт'}
  const statuses={done:'Завершена',cancelled:'Отменена',active:'В работе',paused:'Пауза'}
  function info(job){
    const missing=Object.entries(job.excluded || {}).map(([kind,count])=>
      `${kinds[kind] || 'Другой ресурс'}${count>1?' × '+count:''}`)
    return [statuses[job.status] || job.status,missing.length && `Вне замера: ${missing.join(', ')}`].filter(Boolean).join(' · ')
  }
  const size = d.jobs.reduce((sum,j) => sum + j.bytes, 0)
  const count = d.jobs.reduce((sum,j) => sum + j.resources.length, 0)
  const partial = d.jobs.some(j => j.unmeasured.length)
  const installed = d.installation
  return el('div', {}, div('flex wrap tools', pill(d.name,'muted')),
    div('panel flex wrap space', bold(`${d.jobs.some(j=>j.bytes==null)?'':bytes(size)+' · '}Ресурсов: ${count}`),
      d.measuring && small('Измеряем в фоне…'), d.measuredAt && small(date(d.measuredAt)),
      partial && pill('Неполные данные','orange')),
    d.paths?.length ? [title('Размер по папкам'),panel(pathChart(d.paths,ws))] : null,
    title('Ресурсы работ'),
    box(d.jobs.length ? d.jobs.map(j => div('row',
      el('span', {class:'grow'}, bold(`Ресурсов: ${j.resources.length}`),
        small(info(j))),
      link(`Работа №${j.job_id}`, 'job', ws, j.job_id, 'internal'), bold(j.bytes==null?'—':bytes(j.bytes)))) : 'Нет ресурсов работ'),
    title('Общие ресурсы'), box(row('База Jwu',bytes(installed.database_bytes)),
      row('Резервные копии',bytes(installed.backup_bytes)), row('Свободно внутри базы',bytes(installed.reusable_db_bytes))),
    el('p', {class:'muted'}, d.note))
}

function rules({data:d, ws, item}) {
  const global = item === 'global'
  const entries = d.rules.filter(r => (r.scope === 'global') === global)
  const count = el('small', {id:'ruleCount', 'aria-live':'polite'})
  const empty = el('p', {id:'noRules', hidden:entries.length > 0}, 'Правила не найдены')
  const list = entries.map(r => el('details', {class:'rule'},
    el('summary', {}, bold(r.title), r.tag && pill(r.tag)),
    el('div', {}, div('rulebody', r.body.split('\n').map(t => el('p', {}, t))))))
  function search({target}) {
    const q = target.value.trim().toLowerCase()
    let visible = 0
    for (const rule of list) {
      rule.hidden = !rule.textContent.toLowerCase().includes(q)
      if (!rule.hidden) visible++
      rule.open = !!q && !rule.hidden
      for (const part of rule.querySelectorAll('b,p')) {
        const text = part.textContent
        const lower = text.toLowerCase()
        part.replaceChildren()
        let start = 0
        for (let i = lower.indexOf(q); q && i >= 0; i = lower.indexOf(q,start)) {
          part.append(text.slice(start,i), el('mark', {}, text.slice(i,i+q.length)))
          start = i + q.length
        }
        part.append(text.slice(start))
      }
    }
    count.textContent = q ? `${visible} из ${list.length}` : ''
    empty.hidden = visible > 0
  }
  return el('div', {}, div('ruleHeading', title(global ? 'Все воркспейсы' : 'Правила ' + d.name),
    pill(entries.length,'muted'), link(`${global ? d.name : 'Общие правила'} · ${d.rules.length-entries.length}`,
      'rules', ws, global ? '' : 'global', 'textlink')),
    div('tools flex', el('input', {type:'search', class:'grow', 'aria-label':'Поиск по правилам',
      placeholder:'Поиск по правилам', oninput:search}), count), box(list), empty)
}

function diagnostics(ctx) {
  const {data:d, ws} = ctx
  return el('div', {}, panel(sheet([['Jwu',d.jwuVersion], ['Воркспейс',d.name],
    ['Демон','Последний проход · ' + date(d.last_pass)], [[telegramIcon(),' Telegram'],telegram(d)],
    ['Последняя попытка',date(d.attempt)], ['Успешная синхронизация',date(d.success)]])),
    div('flex tools', pill(ctx.writable ? 'Запись разрешена' : d.canManagePlans ? 'Можно изменять планы' : 'Только чтение','muted'), sync(ctx,d)),
    title('Источники ',small('Последний успех','end')),
    box(d.sections.length ? d.sections.map(s => div('row', el('span', {class:'grow'},s.name,small(d.provider)),
      s.ok ? pill('Обновлено','green') : pill('Не обновлено','orange'), el('time', {},date(s.success)))) : 'Нет данных'),
    title('Последние синхронизации'), box(d.runs.length ? d.runs.slice(0,3).map(r => row(date(r),d.name + ' · ' + d.provider)) : 'Нет данных'),
    title(link('Ресурсы', 'resources', ws, '', 'textlink')), storage(ctx,[d]))
}

function indexing(ctx) {
  const status=small('','end')
  const meter=div('index-meter-mini')
  const list=div('')
  const labels={ready:'Актуально',stale:'Устарело',missing:'Нет индекса',error:'Недоступно',unknown:'Не проверено'}
  const tint=s=>({ready:'green',stale:'orange',missing:'muted',error:'red'})[s] || 'muted'
  let timer
  function schedule(){
    clearTimeout(timer)
    timer=setTimeout(async()=>{
      if (!list.isConnected) return
      try {
        const result=await ctx.read('overview','')
        if (list.isConnected) draw(result.paths)
      } catch {status.textContent='Не удалось обновить статус'}
    },2000)
  }
  function folder({path,index:s={}}) {
    const badge=pill(labels[s.status] || labels.unknown,tint(s.status))
    const actions=div('index-actions')
    async function run(op) {
      for (const button of actions.children) button.disabled=true
      badge.textContent=op==='build'?'Индексируем…':'Проверяем…'
      try {
        const result=await ctx.post('index',{path,op})
        if (!result.ok) throw Error(result.error)
      } catch(e) { ctx.notify(e.message) }
      schedule()
    }
    if (s.running) badge.textContent=s.running==='build'?'Индексируем…':'Проверяем…'
    const name=path.split('/').at(-1)
    const action=(op,label,d)=>el('button',{disabled:s.running,onclick:()=>run(op),
      title:label,'aria-label':`${label}: ${name}`},icon(d))
    if (ctx.writable && s.status) actions.append(
      action('check','Проверить индекс','M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6 M7 10l2 2 4-4'),
      action('build',s.indexed_at?'Обновить индекс':'Индексировать','M20 4v6h-6 M4 20v-6h6 M20 10a8 8 0 0 0-15-2 M4 14a8 8 0 0 0 15 2'))
    return div('index-line',el('details',{},el('summary',{title:path},
      el('code',{},name),s.files!=null && small(s.files.toLocaleString('ru')),badge),
      div('index-meta',small(path),small(`Индекс: ${s.indexed_at?date(s.indexed_at):'—'}`),
        small(`Проверка: ${s.checked_at?date(s.checked_at):'—'}`),s.error && !s.running && small(s.error,'orange'))),actions)
  }
  function draw(paths){
    status.textContent=`${paths.filter(p=>p.index?.status==='ready').length} из ${paths.length} актуальны`
    meter.replaceChildren(...paths.map(p=>el('i',{class:tint(p.index?.status),
      title:`${p.path.split('/').at(-1)} · ${labels[p.index?.status] || labels.unknown}`})))
    list.replaceChildren(...paths.map(folder))
    if(paths.some(p=>p.index?.running)) schedule()
  }
  draw(ctx.data.paths)
  return el('section',{class:'panel index-panel'},el('details',{},
    el('summary',{},bold('Индексация'),meter,status),list))
}

export function sshProfiles(servers) {
  if (!servers.length) return small('Нет настроенных стендов')
  return box(servers.map(s=>{
    const label=pill(s.policy==='readonly'?'Только чтение':s.policy,'muted')
    if (!s.host) return row(s.name,label)
    return el('details',{class:'ssh-profile'},el('summary',{},bold(s.name),small(s.host,'grow'),label),
      div('',s.description && el('p',{},s.description),
        sheet([['Сервер',s.host],['Порт',s.port],['Пользователь',s.username],
          ['Файл ключа',s.keyPath?el('code',{},s.keyPath):'Не указан'],['SSH-агент',s.agent?'Настроен':'Нет'],
          ['Транспорт',s.transport],['Тег',s.tag || '—']])))
  }))
}

export function folderTree(paths) {
  const roots=[]
  const nodes=paths.map(p=>({...p,children:[]})).sort((a,b)=>a.path.localeCompare(b.path))
  for (const node of nodes) {
    let parent
    for (const candidate of nodes) {
      if (candidate!==node && node.path.startsWith(candidate.path.replace(/\/$/,'')+'/') &&
          (!parent || candidate.path.length>parent.path.length)) parent=candidate
    }
    node.label=parent ? node.path.slice(parent.path.length).replace(/^\//,'') : node.path
    ;(parent?.children || roots).push(node)
  }
  function entry(n) {
    const label=[icon('M3 6h7l2 2h9v12H3z'),el('code',{title:n.path},n.label),
      n.tags.length ? div('folder-tags',n.tags.map(t=>pill(t))) : null]
    return n.children.length ? el('details',{open:true},el('summary',{},label,small(n.children.length,'end')),
      div('folder-children',n.children.map(entry))) : div('folder-leaf',label)
  }
  return div('panel folder-tree',roots.length?roots.map(entry):'Нет привязанных папок')
}

export function sourcesPanel(d) {
  const sources=d.sources || []
  return sources.length ? el('section',{class:'panel contours','aria-label':'Проекты и репозитории'},
    sources.map(s=>{
      const active=s.href?.startsWith('https://')
      const attrs=active ? {href:s.href,target:'_blank',rel:'noopener noreferrer',
        'aria-label':`Открыть ${s.name} в ${s.provider}`} : {}
      return el(active?'a':'div',{class:'contour-row',...attrs},brand(s.kind),
        div('grow',bold(s.name),s.role && small(s.role)),small(s.provider),
        active && icon('M14 4h6v6 M20 4L9 15 M10 5H4v15h15v-6'))
    })) : null
}

export function telegramPanel(d) {
  const activity=d.telegramActivity
  return el('section',{class:'panel workspace-telegram'},
    div('flex wrap',bold([telegramIcon(),' Telegram']),pill(telegram(d),d.telegram?'blue':'muted')),
    d.telegram && activity && div('flex wrap space',
      small(`Заметки и согласования за час: ${activity.buckets.reduce((n,v)=>n+v,0)}`),
      activity.last && small(`Последнее событие: ${date(activity.last)}`)))
}

export function render(ctx) {
  const {page, data:d, ws} = ctx
  if (page === 'resources') return resources(ctx)
  if (page === 'rules') return rules(ctx)
  if (page === 'system') return diagnostics(ctx)
  return el('div', {},sourcesPanel(d),
  ctx.rolePanel?.(ctx,ws),
  panel(sheet([
    ['Правила', [link(`Воркспейс · ${d.localRules}`,'rules',ws),' · ',link(`Общие · ${d.sharedRules}`,'rules',ws,'global')]],
    ['Подключения',link(`SSH-профили: ${d.servers.length}`,'config',ws)],
    ['Обновлено',link(date(d.success),'system',ws)], ['Ресурсы',link('Посмотреть','resources',ws)]])),
    telegramPanel(d),indexing(ctx), title('Привязанные папки'),
    folderTree(d.paths), d.servers.length > 0 && [title('Стенды SSH'),sshProfiles(d.servers)])
}
