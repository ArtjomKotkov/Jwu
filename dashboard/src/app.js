import { demo } from './demo.js'
import { indexPanel } from './indexing.js'
import { readRoute } from './routes.js'
import { bindControls } from './controls.js'
import { createOperations } from './operations.js'
import { createPlanning } from './planning.js'
import { createReview, branchPair } from './review.js'
const {
  spaces,
  people,
  stages,
  queues,
  queueFor,
  queueNote,
  syncTimes,
  requests,
  shared,
  builds,
  allJobs,
  taskId,
  jobName,
  planIds,
  jobStatus,
  jobColor,
  marks,
} = demo
const pending = new Map()
const $ = (s) => document.querySelector(s),
  approval = $('#approval'),
  main = $('main')
const git =
  '<svg class="brand" aria-hidden="true" viewBox="0 0 24 24"><rect x="3.5" y="3.5" width="17" height="17" rx="2" transform="rotate(45 12 12)" fill="#f05032"/><path stroke="white" stroke-width="1.7" d="M7 4l10 10M12 9v9"/><g fill="white"><circle cx="12" cy="9" r="2"/><circle cx="12" cy="18" r="2"/><circle cx="17" cy="14" r="2"/></g></svg>'
const jira =
  '<svg class="brand" aria-hidden="true" viewBox="0 0 24 24"><path fill="#2684ff" d="M9 2h13v13c-3 0-5-2-5-5V7h-3Q9 7 9 2"/><path fill="#1868db" d="M5 6h11v13q-5 0-5-5v-3h-1Q5 11 5 6"/><path fill="#0752bc" d="M1 10h9v13q-5 0-5-5v-3Q1 15 1 10"/></svg>'
const icon = (d) =>
  `<svg class="brand" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${d}"/></svg>`
const tiles = icon('M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z')
function contour(i, full = false) {
  const name = ['Jira', 'Git', 'Локально'][i]
  return `<span class="contour" title="${name}" aria-label="${name}">${[jira, git, icon('M3 4h18v13H3z M12 17v4 M8 21h8')][i]}${full ? name : ''}</span>`
}
const tabs = {
  overview: tiles + 'Обзор',
  tasks: icon('M3 4h18v16H3z M9 4v16 M15 4v16') + 'Доска',
  jobs: icon('M3 7h18v13H3z M8 7V4h8v3 M3 12h18 M12 11v3') + 'Работы',
  plans: icon('M3 4h6v5H3z M6 9v10h6 M6 12h6 M12 10h9v4h-9z M12 17h9v4h-9z') + 'Планы',
  config: git + 'Подключения и Git',
}
tabs.rules = icon('M5 3h14v18H5z M9 8h6 M9 12h6 M9 16h4') + 'Правила'
tabs.addons = icon('M3 6h18 M3 12h18 M3 18h18 M8 4v4 M16 10v4 M10 16v4') + 'Аддоны'
tabs.policies = icon('M12 2l9 4v6q-1 7-9 10Q4 19 3 12V6z M8 12l3 3 5-6')+'Политики'
tabs.settings = icon('M3 5h18v14H3z M9 5v14 M15 5v14')+'Вид доски'
const preferences = spaces.map(() => ({ ci: true, ai: true, track: true, failures: true }))
function addons() {
  const prefs = preferences[w]
  const options = [
    ['ci', 'CI', 'Сводка по сборкам и список проверок по нажатию.'],
    ['ai', 'Нейроревью', 'Отдельный результат аддона. В сводке CI учитывается один раз.'],
    ['track', 'Полоса проверок', 'Один сегмент на каждую проверку.'],
    ['failures', 'Названия упавших сборок', 'Показывать под сводкой CI.'],
  ]
  return `<h2>Отображение проверок · ${s[0]}</h2><p class="muted">Для доски и карточек задач. Настройки макета действуют до перезагрузки.</p>${box(options.map(([id, title, desc]) => `<label class="addon"><span class="grow"><b>${title}</b><small>${desc}</small></span><input type="checkbox" id="${id}" ${prefs[id] ? 'checked' : ''} data-change="preference"></label>`).join(''))}<h2>Предпросмотр</h2><div class="panel preview"></div>`
}
function updatePreview() {
  const p = preferences[w]
  $('#track').disabled = $('#failures').disabled = !p.ci
  $('.preview').innerHTML =
    p.ci || p.ai
      ? [0, 8].map((i) => `<code>PR #${prId(i)}</code>${ci(i)}`).join('<hr>')
      : '<small>Проверки скрыты</small>'
}
let w = 0,
  s = spaces[0],
  page = 'home',
  item = 0,
  historyMode = false,
  timer
const pill = (t, c = 'blue') => `<span class="pill ${c}">${t}</span>`,
  bar = (n, c = 'blue') => `<div class="bar"><i class="${c}" style="width:${n}%"></i></div>`
const row = (label, value) =>
  `<div class="row"><span class="muted label">${label}</span><span class="grow">${value}</span></div>`
const box = (html) => `<div class="panel compact">${html}</div>`
const link = (p, i = 0) => `#${p}/${w}/${i}`,
  key = (i) => s[0].slice(0, 2).toUpperCase() + '-' + (42 + w * 10 - i),
  job = (i,workspace=w) => '#' + (i>=10 ? 1000 + i*3 + workspace : 218 + workspace * 20 - i),
  plan = (i) => 'PLAN-' + (11 + w * 2 + i)
function notify(t) {
  clearTimeout(timer)
  $('#toast').textContent = t
  $('#toast').hidden = false
  timer = setTimeout(() => ($('#toast').hidden = true), 2600)
}
let clock
function sync(i) {
  if (i === undefined ? pending.size : pending.has(i)) return
  const ids = i === undefined ? [0, 1, 2] : [i]
  ids.forEach((n) => pending.set(n, Date.now()))
  updateSync()
  clock ??= setInterval(updateSync, 500)
  setTimeout(() => {
    ids.forEach((n) => {
      pending.delete(n)
      syncTimes[n] = new Date().toLocaleTimeString('ru', { hour: '2-digit', minute: '2-digit' })
      ops.recordSync(n,syncTimes[n])
    })
    updateSync()
    if(['system','events','inbox'].includes(page))render()
    if (!pending.size) {
      clearInterval(clock)
      clock = null
    }
    notify('Демо · синхронизация завершена')
  }, 15000)
}
function updateSync() {
  document.querySelectorAll('.sync').forEach((b) => {
    const i = +b.dataset.index,
      start = i < 0 ? Math.min(...pending.values()) : pending.get(i),
      busy = Number.isFinite(start)
    b.setAttribute('aria-busy', busy)
    b.setAttribute('aria-disabled', busy)
    b.dataset.tip = busy ? `Синхронизация · ${Math.floor((Date.now() - start) / 1000)} с` : b.dataset.label
    b.setAttribute('aria-label', b.dataset.tip)
    if (busy) b.removeAttribute('title')
    else b.title = b.dataset.label
  })
  document.querySelectorAll('[data-time]').forEach((el) => {
    el.textContent = syncTimes[+el.dataset.time]
  })
}
function syncButton(i) {
  const label = i === undefined ? 'Синхронизировать всё' : 'Синхронизировать ' + spaces[i][0]
  return `<button class="sync" data-index="${i ?? -1}" data-label="${label}" data-click="sync:${i ?? ''}">${icon('M20 4v6h-6 M4 20v-6h6 M20 10a8 8 0 0 0-15-2 M4 14a8 8 0 0 0 15 2')}</button>`
}
function home() {
  return `<h2>Воркспейсы ${pill('3', 'muted')}</h2><div class="grid ws">${spaces
    .map(
      ([name], i) => `<section class="panel">
<a href="#overview/${i}"><h3>${contour(i)}${name}</h3><small title="Последняя синхронизация">Обновлено <time data-time="${i}"></time></small></a>${syncButton(i)}</section>`,
    )
    .join('')}</div>
${storage(false)}
<h2>Система <a href="#system" class="end muted">Диагностика и место ›</a></h2><div class="grid systems">
<section class="panel"><div class="flex space"><b>Демон Jwu</b>${pill('● Работает', 'green')}</div><div class="chart" aria-label="Активность демона за час">${[7, 9, 8, 14, 15, 11, 5, 7, 16, 20, 17, 13, 12, 19, 10, 16, 21, 24, 18, 15, 8, 11, 17, 22, 19, 12, 9, 14, 18, 16].map((n, i) => `<i style="height:${n * 4}%" title="${n} событий за 2 мин"></i>`).join('')}</div><div class="flex space"><small>−60 мин</small><small>События / 2 мин</small><small>Сейчас</small></div><hr><div class="flex space"><small>Без перезапуска 3 д 4 ч</small><small class="green">Отклик 18 мс</small></div></section>
<section class="panel"><div class="flex space"><b><svg width="18" height="18" style="vertical-align:-4px" viewBox="0 0 24 24"><circle cx="12" cy="12" r="12" fill="#239edb"/><path fill="white" d="M4 11L19 5Q20 5 19 8L17 18Q17 20 15 18L10 15L16 9L8 14L4 13Q2 12 4 11"/></svg> @jwu_demo_bot</b>${pill('● 8 с назад', 'green')}</div><div class="chart" aria-label="Ответы бота за последний час">${[1, 0, 3, 1, 4, 2, 3, 0, 0, 1, 2, 5, 1, 1, 2, 0, 3, 2, 2, 3, 1, 1, 2, 5, 1, 3, 2, 0, 1, 4].map((n) => `<i style="height:${n * 20}%;background:var(--blue)" title="${n}"></i>`).join('')}</div><div class="flex space"><small>−60 мин</small><small>Ответы / 2 мин</small><small>Сейчас</small></div><hr><div class="flex space"><small>В очереди 0</small><small class="green">Ошибок нет</small></div></section></div>`
}
const sheet = (items) =>
  `<dl class="sheet">${items.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>`
const localRules = () => [planning.summary(w), `Для ${s[0]} запускать тесты в отдельной рабочей копии.`]
const hosts = () => [
  [w === 2 ? 'studio-dev' : s[4], 'Разработка', s[5]],
  [s[0].toLowerCase() + '-qa', 'Тестовый стенд', 'qa-reader'],
]
function rules(global = false) {
  const entries = global ? shared : localRules()
  const titles = global
    ? ['Секреты в журналах', 'Защита основной ветки', 'Публикация и согласования']
    : ['Политика Git', 'Изоляция тестов']
  const descriptions = global
    ? [
        [
          'Перед сохранением результата проверьте заголовки авторизации, параметры ссылок и вывод команд. Замените чувствительные значения на маску.',
          'В журнале оставьте имя профиля, источник ошибки и время проверки. Для воспроизведения используйте синтетические данные.',
        ],
        [
          'Изменения направляйте через отдельную ветку и PR. Правило распространяется на все подключённые репозитории.',
          'Проверьте имя ветки и целевой репозиторий перед отправкой.',
        ],
        [
          'В превью укажите адресата, место публикации и итоговый текст. Если есть вложения, перечислите их отдельно.',
          'Решение относится к показанной версии. После правок снова покажите изменения.',
          'Если подтверждение получено в Telegram, проверьте статус запроса перед исполнением. Если связь прервалась, сначала выясните результат предыдущей попытки.',
        ],
      ]
    : [
        ['Перед операцией проверьте ветку и рабочую копию.', shared[1]],
        [
          'Используйте свободные порты и синтетические данные.',
          'После проверки укажите результат и причину остановки в журнале работы.',
        ],
      ]
  return `<div class="ruleHeading"><h2>${global ? 'Все воркспейсы' : 'Правила ' + s[0]}</h2>${pill(entries.length, 'muted')}${global ? '' : `<a class="textlink" href="#global">Общие правила · ${shared.length}</a>`}</div><div class="tools flex"><input type="search" class="grow" aria-label="Поиск по правилам" placeholder="Поиск по правилам" data-input="search"><small id="ruleCount" aria-live="polite"></small></div>${box(entries.map((v, i) => `<details class="rule"><summary><b>${titles[i]}</b></summary><div><div class="rulebody">${[v, ...descriptions[i]].map((t) => `<p>${t}</p>`).join('')}</div></div></details>`).join(''))}<p id="noRules" hidden>Правила не найдены</p>`
}
function searchRules(value) {
  const q = value.trim().toLowerCase(),
    list = [...document.querySelectorAll('.rule')]
  let count = 0
  for (const d of list) {
    d.hidden = !d.textContent.toLowerCase().includes(q)
    if (!d.hidden) count++
    d.open = !!q && !d.hidden
    for (const el of d.querySelectorAll('b,p')) {
      const text = el.textContent,
        lower = text.toLowerCase()
      el.replaceChildren()
      let start = 0,
        index
      while (q && (index = lower.indexOf(q, start)) !== -1) {
        const m = document.createElement('mark')
        m.textContent = text.slice(index, index + q.length)
        el.append(text.slice(start, index), m)
        start = index + q.length
      }
      el.append(text.slice(start))
    }
  }
  $('#ruleCount').textContent = q ? `${count} из ${list.length}` : ''
  $('#noRules').hidden = count > 0
}
function workspace() {
  const folder = icon('M3 6h7l2 2h9v12H3z')
  return `<section class="panel"><p class="about">${['Поиск и индексация истории сообщений. Здесь собраны API, веб-клиент и тесты поиска.', 'Клиентское приложение и сервис авторизации.', 'Редактор отчётов, импорт данных и печать.'][w]}</p>${sheet(
    [
      ['Основной контур', `<a href="${link('config')}">${contour(w, true)} · ${s[1]}</a>`],
      [
        'Правила',
        `<a href="${link('rules')}">${localRules().length} для ${s[0]}</a> · <a href="#global">${shared.length} общих</a>`,
      ],
      ['Подключения', `<a href="${link('config')}">${hosts().length} SSH-профиля · ${s[5]}</a>`],
      ['Обновлено', `Сегодня в <time data-time="${w}"></time>`],
    ],
  )}</section>
 ${indexPanel(demo.workspaces[w].index)}<h2>Привязанные папки</h2><section class="panel folders"><details open><summary>${folder}<code>${s[3]}</code></summary><div>${['api', 'web', 'tests'].map((name, i) => `<details ${i ? '' : 'open'}><summary>${folder}${name}<small class="end">${['Сервер', 'Клиент', 'Тесты'][i]}</small></summary><div>${(i === 2 ? ['unit', 'e2e'] : ['src', 'tests']).map((t) => `<div class="leaf">${folder}${t}</div>`).join('')}</div></details>`).join('')}</div></details></section>`
}
function config() {
  return `<section class="panel">${sheet([
    ['Основной контур', contour(w, true) + ' · ' + s[1]],
    ['Учётная запись', `<code>${s[5]}</code>`],
    ['Синхронизация', `Сегодня в <time data-time="${w}"></time>`],
  ])}</section><h2>SSH-профили</h2><div class="grid two">${hosts()
    .map(
      ([name, role, user]) =>
        `<section class="panel"><b>${name}</b><p class="muted">${role}</p><code>${user}@${name}.example.org</code></section>`,
    )
    .join('')}</div><h2>${git}Git</h2><section class="panel">${sheet([
    [`<a href="${link('policies')}">${s[0]}</a>`, planning.summary(w)],
    ['<a href="#global">Общие правила</a>', shared[1]],
  ])}</section>`
}
const prId = (i) => 84 + w * 10 - i
const external = (i, pr = false) =>
  !pr && w === 2
    ? `href="${link('task', i)}"`
    : `target="_blank" rel="noopener noreferrer" title="${pr ? 'Bitbucket' : w ? 'Git' : 'Jira'} · демонстрационная ссылка" href="https://${pr ? 'bitbucket.example.org/projects/' + s[0].toUpperCase() + '/repos/' + s[0].toLowerCase() + '/pull-requests/' + prId(i) : w ? 'git.example.org/orbit/issues/' + key(i) : 'jira.example.org/browse/' + key(i)}"`
function owner(i) {
  const k = i % 4,
    name = people[k]
  return `<span class="owner"><svg aria-hidden="true" viewBox="0 0 32 32"><rect width="32" height="32" fill="${['#e5ceff', '#bfe8d7', '#f8dcb7', '#bed5fa'][k]}"/><circle cx="16" cy="34" r="12" fill="${['#7a4ab6', '#38735a', '#ae581e', '#284782'][k]}"/><rect x="8" y="5" width="16" height="19" rx="8" fill="#efb88f"/><path fill="${['#493234', '#533821', '#b65a34', '#27282c'][k]}" d="M7 15Q5 2 16 3Q27 2 25 14L20 9Q15 13 7 12Z"/><circle cx="13" cy="15" r="1"/><circle cx="19" cy="15" r="1"/><path d="M13 19q3 3 6 0" fill="none" stroke="#79391f"/>${k === 1 ? '<path d="M9 14h6v3H9zM17 14h6v3h-6zM15 15h2" fill="none" stroke="#333"/>' : ''}</svg><span><small>Исполнитель</small>${name}</span></span>`
}
const ciColor = ['green', 'red', 'blue']
const buildColor = (x) => (x.ai ? (x.v === 1 ? 'scarlet' : 'sky') : ciColor[x.v])
function compactChecks(i) {
  const p=preferences[w]
  if(i===1||(!p.ci&&!p.ai))return ''
  const checks=builds(i).filter(x=>p.ci||x.ai)
  if(!checks.length)return ''
  const failed=checks.filter(x=>x.v===1)
  const active=checks.filter(x=>x.v===2)
  const count=`${checks.length-failed.length-active.length}/${checks.length}`
  const color=failed.length?(p.ai&&failed.some(x=>x.ai)?'scarlet':'red'):active.length?'blue':p.ci?'green':'sky'
  const hint=[p.ci?`CI · ${count}`:'Нейроревью',...failed.map(x=>`Сбой: ${x.name}`),...active.map(x=>`В работе: ${x.name}`)].join(' · ')
  const ai=p.ai&&checks.find(x=>x.ai)
  const aiStatus=ai?`Нейроревью: ${['пройдено','сбой','в работе'][ai.v]}`:''
  return `<button class="check-count" title="${hint} ${aiStatus}" aria-label="${hint} ${aiStatus}" data-click="builds:${i}">
    ${p.ci?`<span class="${color}">${count}</span>`:''}
    ${ai?`<span class="mini-ai ${buildColor(ai)}">AI ${['✓','×','◷'][ai.v]}</span>`:''}
  </button>`
}
function ci(i) {
  const p = preferences[w]
  if (!p.ci && !p.ai) return ''
  const a = builds(i),
    failed = a.filter((x) => x.v === 1),
    running = a.filter((x) => x.v === 2)
  const ai = a.find((x) => x.ai),
    highlight = (x) => (x.ai && !p.ai ? ciColor[x.v] : buildColor(x))
  const summary = p.ci
    ? `<span class="flex"><b>CI</b><b class="end ${failed.length ? 'red' : running.length ? 'blue' : 'green'}">${a.length - failed.length - running.length}/${a.length}</b></span>`
    : ai?`<b class="${buildColor(ai)}">${['✓','✕','◷'][ai.v]} Нейроревью</b>`:''
  const track =
    p.ci && p.track
      ? `<span class="track">${a.map((x) => `<i title="${x.name}" class="${highlight(x)}"></i>`).join('')}</span>`
      : ''
  const errors =
    p.ci && p.failures
      ? failed
          .filter((x) => !x.ai)
          .map((x) => `<span class="result red">${x.name}</span>`)
          .join('')
      : ''
  return `<details class="ci-fold"><summary class="ci" title="Проверки PR #${prId(i)}">${summary}${track}${errors}</summary><div class="check-list">${buildRows(i)}</div></details>`
}
function buildRows(i) {
  const a = builds(i)
    .filter((x) => preferences[w].ci || x.ai)
    .sort((a, b) => Number(!a.v) - Number(!b.v))
  return a.map(x=>{
    const ai=x.ai&&preferences[w].ai
    const color=ai?buildColor(x):ciColor[x.v]
    return `<div class="build ${color}"><b>${['✓','!','◷'][x.v]}</b><span class="grow" style="${ai?'':'color:var(--fg)'}">${x.name}${!x.ai&&x.v===1?'<br><code class="red">test_date_range</code>':''}</span><small class="${color}">${['Пройдена','Сбой','В работе'][x.v]}</small></div>`
  }).join('')
}
function showBuilds(i) {
  approval.innerHTML = `<div class="flex space"><b>Сборки · PR #${prId(i)}</b><button data-click="close" aria-label="Закрыть">×</button></div>${buildRows(i)}`
  approval.showModal()
}
const pullRequests = (i) => (!stages[i] || w === 2 ? [] : i === 0 ? [0, 8] : [i])
function review(i) {
  return pullRequests(i).map(prBlock).join('')
}
function prBlock(i) {
  const fail = i === 0 || i === 8,
    wait = i === 2 || i === 1
  const reviewers = ['Анна', 'Игорь']
    .map((name, k) => {
      const v = k === 0 ? 0 : fail ? 1 : wait ? 2 : 0,
        status = ['Одобрено', 'Нужны правки', 'Ожидается'][v],
        c = ['green', 'red', 'muted'][v]
      return `<span class="person"><span class="face" role="img" title="${name} · ${status}" aria-label="${name}: ${status}"><svg viewBox="0 0 36 36"><rect width="36" height="36" fill="${k ? '#add9f5' : '#e5ceff'}"/><path fill="#493234" d="${k ? 'M8 16Q5 2 19 4Q32 2 28 19Z' : 'M5 29Q3 3 18 3Q32 2 31 29Z'}"/><circle cx="18" cy="38" r="14" fill="${k ? '#25517f' : '#7a4ab6'}"/><rect x="9" y="8" width="18" height="19" rx="9" fill="${k ? '#e6a479' : '#ffcdac'}"/><path fill="#493234" d="${k ? 'M8 14V8Q20 0 28 10L27 14L22 9Z' : 'M7 16Q6 4 19 5Q29 5 29 17L19 9Z'}"/><circle cx="14" cy="17" r="1"/><circle cx="22" cy="17" r="1"/><path d="M15 21q3 3 6 0" fill="none" stroke="#843e37"/></svg><b class="${c}">${['✓', '!', '◷'][v]}</b></span>${page === 'task' ? `${name} <span class="${c}">${status}</span>` : ''}</span>`
    })
    .join('')
  const status=i===5?pill('Merged','purple'):i===8?pill('Declined','red'):pill('Open','green')
  if(page==='tasks'){
    const dense=planning.layouts[w].dense
    return `<div class="compact-pr"><a class="textlink" href="${link('pr',i)}">PR #${prId(i)}</a>${status}<span class="mini-reviewers">${reviewers}</span>${dense?compactChecks(i):''}</div>${dense||i===1?'':ci(i)}`
  }
  return `<hr><div class="flex"><a class="textlink" href="${link('pr',i)}">${git}PR #${prId(i)}</a>${status}</div><div class="flex wrap" style="margin:8px 0">${reviewers}</div>${branchPair(i,key)}${i === 1 ? '' : ci(i)}`
}
const created = spaces.map(() => new Set())
const resumed = spaces.map(() => new Set())
const currentJobs = (workspace=w) => [...created[workspace]].reverse().concat(allJobs)
function statusOf(i){return (resumed[w].has(i)&&jobStatus[i]==='Пауза')||i>=10?'В работе':jobStatus[i]}
const related = (i) => currentJobs().filter((j) => taskId(j) === i)
const openJobs = i => related(i).filter(j=>['В работе','Пауза','Проверка'].includes(statusOf(j)))
function jobSummary(j) {
  const [stamp,,,action]=entries(j)[0]
  const state=statusOf(j)
  return `<a class="linked-job" href="${link('job',j)}">
    <span class="flex space"><code>${job(j)}</code>${pill(state,state==='В работе'?'blue':jobColor[j])}</span>
    <b>${jobName(j)}</b><small>${stamp} · ${action}</small>
    ${page==='task'&&blocker(j)?`<small class="orange">${blocker(j)}</small>`:''}</a>`
}
function assignment(i) {
  const history=related(i),open=openJobs(i)
  const closed=history.filter(j=>!open.includes(j))
  const visible=page==='task'?[...open,...closed]:[...open,...closed.slice(0,1)]
  const rest=closed.slice(1)
  return `<div class="assignment stack-actions">
    ${history.length?`<div class="flex space"><b>Работы · ${history.length}</b><small>Открыто: ${open.length}</small></div>
    ${visible.map(jobSummary).join('')}
    ${page!=='task'&&rest.length?`<details><summary>Ещё завершённых: ${rest.length}</summary>${rest.map(jobSummary).join('')}</details>`:''}`:''}
    <button class="take" data-click="takeJob:${i}">${icon('M6 4l13 8-13 8z')}Взять в работу</button></div>`
}
function previewJob(i) {
  const open=openJobs(i)
  if(open.length===1)return showChat(open[0],true)
  if(open.length>1){
    approval.innerHTML=`<div class="flex space"><b>${key(i)} · Какую работу продолжить?</b><button data-click="close">×</button></div>
      ${open.map(j=>`<button class="row" data-click="continueJob:${j}">${job(j)} · ${jobName(j)} ${pill(statusOf(j))}</button>`).join('')}`
    approval.showModal()
    return
  }
  const scope = w
  const q = queueFor(i), j = 10*(created[w].size+1)+i
  approval.innerHTML = `<div class="flex space"><b>Новая работа · ${q[0]}</b><button data-click="close">×</button></div><h2>${contour(w)}${key(i)} · ${s[8 + i]}</h2>${sheet(
    [
      ['Воркспейс', s[0]],
      ['Объект', pullRequests(i).length ? `PR #${prId(i)}` : key(i)],
      ['Исполнитель', 'Новый чат OpenCode'],
      ['Первый шаг', q[3]],
    ],
  )}<p class="brief">Демо · предыдущие работы сохранятся. Модель и внешний чат не запускаются.</p><div class="flex space"><button data-click="close">Отмена</button><button class="primary" id="startJob">Создать в демо</button></div>`
  $('#startJob').onclick = () => {
    if (w !== scope || created[w].has(j) || openJobs(i).length) return
    created[w].add(j)
    approval.close()
    location.hash=link('job',j)
    notify(`Демо · ${key(i)} → работа ${job(j)}`)
  }
  approval.showModal()
}
function issueStatus(i) {
  const [text, color] = {
    0: ['На ревью', 'purple'],
    1: ['В работе', 'blue'],
    2: ['На ревью', 'purple'],
    3: ['В работе', 'blue'],
    4: ['Не начата', 'muted'],
    5: ['Dev at stand', 'green'],
    6: ['В работе', 'blue'],
    9: ['Возврат QA', 'red'],
  }[i]
  return `<span class="pill issueStatus ${color}" title="Статус задачи">${text}</span>`
}
function taskCard(i) {
  const label = 'Приоритет: ' + (i % 3 ? 'средний' : 'высокий')
  const dense=planning.layouts[w].dense
    const role=i===2?'Автор PR':'Исполнитель'
    const who=`${role}: ${people[i%4]}`
    const jobs=related(i)
    return `<article class="card ${dense?'compact-task':'full-task'}">
      <div class="board-heading">
      <div class="compact-heading">
        <a class="internal" href="${link('task',i)}">${contour(w)}${key(i)}</a>
        <a class="tasktitle" title="${s[8+i]}" ${external(i)}>${s[8+i]}</a>
      </div>
      <div class="compact-meta">
        <span title="${who}" role="img" aria-label="${who}">${owner(i).replace('Исполнитель',role)}</span>
        <span class="priority pill ${i%3?'orange':'red'}" title="${label}" role="img" aria-label="${label}">${icon(i%3?'M5 9h14M5 15h14':'M5 12l7-6 7 6 M5 19l7-6 7 6')}</span>
        ${issueStatus(i)}
      </div>
      </div>
      ${review(i)}
      ${jobs.length?`<div class="compact-jobs">${icon('M3 7h18v13H3z M8 7V4h8v3 M3 12h18')}${jobs.map(j=>`<a class="internal" href="${link('job',j)}" aria-label="Работа ${job(j)} · ${statusOf(j)}" title="${jobName(j)} · ${statusOf(j)}">${job(j)}${dense?'':pill(statusOf(j),statusOf(j)==='В работе'?'blue':jobColor[j])}</a>`).join('')}</div>`:''}
      <div class="assignment"><button class="take" data-click="takeJob:${i}">${icon('M6 4l13 8-13 8z')}Взять в работу</button></div>
    </article>`
}
const selectedSections = spaces.map(() => -1)
function board() {
  const prefs=planning.layouts[w]
  const available = queues.map((q,n)=>q[2].filter(i=>!prefs.hidden.has(n)&&(w!==2||[3,4,9,5].includes(i))))
  const lists = available.map(ids=>ids.filter(i=>prefs.filter==='all'||(prefs.filter==='none'?!related(i).length:openJobs(i).length)))
  if(!available[selectedSections[w]]?.length)selectedSections[w]=-1
  const k = selectedSections[w],
    total = available.flat().length,
    count = k < 0 ? lists.flat().length : lists[k].length
  const option = (n, title, num, color) =>
    `<button class="${n === k ? 'active' : ''}" data-click="section:${n}"><span class="${color}">●</span>${title}<small class="end">${num}</small>${n === k ? '✓' : ''}</button>`
  const toggle=prefs.dense?'Обычный вид':'Компактный вид'
  return `<div class="queueTools"><small>${count} из ${total}</small><a class="textlink" href="${link('settings')}">Вид</a>
  <button class="density-toggle" data-click="toggleDensity" title="${toggle}" aria-label="Компактный вид" aria-pressed="${prefs.dense}">${icon(prefs.dense?'M3 4h18v6H3z M3 14h18v6H3z':'M3 5h18 M3 10h18 M3 15h18 M3 20h18')}</button>
  ${planning.filter(w)}<details class="switch section-filter"><summary aria-label="Раздел доски"><span>${k < 0 ? 'Все разделы' : queues[k][0]}</span></summary><div class="panel">${option(-1, 'Все разделы', lists.flat().length, 'muted')}<hr>${prefs.order.map(n => available[n].length ? option(n, queues[n][0], lists[n].length, queues[n][1]) : '').join('')}</div></details></div>
  <div class="board ${prefs.dense?'dense':''} ${k < 0 ? '' : 'single'}">${prefs.order.map(n=> !lists[n].length || (k >= 0 && k !== n) ? '' : `<div class="lane"><h2><span class="${queues[n][1]}">●</span>${queues[n][0]}<small>${lists[n].length}</small></h2><div class="items">${lists[n].map(taskCard).join('')}</div></div>`).join('')||'<p>Нет задач по выбранным условиям.</p>'}</div>`
}
function task(i) {
  const prs = review(i),
    q = queueFor(i),
    author = (i + 1) % 4
  const copy = [
    [
      'Добавить поиск по тексту сообщений в истории диалогов.',
      'Искать по всем доступным диалогам.',
      'Сохранять выбранный период при переходе в диалог.',
    ],
    [
      'Добавить выбор периода для поиска по истории.',
      'Включать в выдачу оба дня выбранного периода.',
      'При сбросе показывать всю историю.',
    ],
    [
      'Обновлять поисковый индекс при изменении сообщений.',
      'Добавлять новые сообщения без полной переиндексации.',
      'Исключать удалённые сообщения из выдачи.',
    ],
    [
      'Выводить найденные сообщения с контекстом диалога.',
      'Подсвечивать совпадения в тексте.',
      'Открывать диалог на выбранном сообщении.',
    ],
    [
      'Добавить версию схемы в ответ сервиса поиска.',
      'Сохранить совместимость со старым клиентом.',
      'Описать формат ответа в документации.',
    ],
    [
      'Объединить строку поиска, фильтры и результаты на одной странице.',
      'Показать состояние загрузки.',
      'Объяснить, как изменить запрос при пустой выдаче.',
    ],
    [
      'Сохранять последние поисковые запросы, чтобы оператор мог повторить поиск без ручного ввода.',
      'Показывать до 10 последних запросов без повторов.',
      'При выборе восстанавливать текст и фильтры. Разрешить очистку истории.',
    ],
  ]
  const [description, ...criteria] =
    i === 9
      ? [
          queueNote(i)[1],
          'Воспроизвести дефект на тестовом стенде.',
          'Проверить исправление и передать результат в QA.',
        ]
      : w === 0
        ? copy[i]
        : [
            `Реализовать сценарий «${s[8 + i]}» в ${s[0]}.`,
            'Проверить основной сценарий на тестовых данных.',
            'Обработать отсутствие данных и ошибку соединения.',
          ]
  const relatedIds = {
    0: [1, 6],
    1: [0, 9],
    2: [0, 4],
    3: [5, 0],
    4: [2, 0],
    5: [3, 6],
    6: [0, 5],
    9: [1, 0],
  }[i]
  const comments =
    w === 0 && i === 6
      ? [
          'Повторный запрос поднимаем в начало списка. Вторую копию не создаём.',
          'Добавила восстановление фильтров. После обновления main нужно разрешить конфликт и повторить проверку в Chromium.',
        ]
      : [criteria[0], queueNote(i)[1]]
  const fields = [
    ['Исполнитель', owner(i)],
    ['Автор', owner(author)],
    ['Приоритет', i % 3 ? 'Средний' : 'Высокий'],
    ['Раздел доски', q[0]],
    ['Обновлено', 'Сегодня, 14:31'],
  ]
  return `<div class="issue">
 <section class="issueTitle"><div class="flex wrap"><a class="internal" ${external(i)}>${contour(w)}${key(i)}</a>${issueStatus(i)}<small>${i === 9 ? 'Дефект' : 'Задача'}</small></div><h1 class="title-back">${backButton()}<a ${external(i)}>${s[8 + i]}</a></h1></section>
 <aside class="panel issueProps">${sheet(fields)}${assignment(i)}</aside>
 <section class="issueBody"><h2>Описание</h2><p>${description}</p><small>Критерии приёмки</small><ul>${criteria.map((t) => `<li>${t}</li>`).join('')}</ul>
 <h2>Связанные задачи ${pill(relatedIds.length, 'muted')}</h2>${box(relatedIds.map((j) => `<a class="issueLink" href="${link('task', j)}"><code>${key(j)}</code><span class="grow">${s[8 + j]}</span>${issueStatus(j)}</a>`).join(''))}
 <h2>Комментарии ${pill(comments.length, 'muted')}</h2>${comments
   .map((text, k) => {
     const u = k ? i : author
     return `<article class="comment">${owner(u)}<div><div class="flex wrap"><b>${people[u % 4]}</b><small>${k ? 'Сегодня, 14:31' : 'Вчера, 16:08'}</small></div><p>${text}</p></div></article>`
   })
   .join('')}</section>
 ${prs ? `<aside class="panel issueDev"><b>Ревью и сборки</b>${prs}</aside>` : ''}</div>`
}
function workRow(i) {
  const latest=entries(i)[0]
  return `<a class="row work" href="${link('job', i)}"><code>${job(i)}</code><span class="grow">${jobName(i)}<small>${latest[3]}${blocker(i)?' · '+blocker(i):''}</small></span><code class="hide">${key(taskId(i))}</code>${pill(statusOf(i), statusOf(i)==='В работе'?'blue':jobColor[i])}<time>${latest[0]}</time> ›</a>`
}
function filterJobs() {
  const q = $('input').value.toLowerCase().trim(),
    f = $('#filter').value
  $('#list').innerHTML =
    currentJobs()
      .filter(
        (i) =>
          (!f || f === statusOf(i)) &&
          [job(i), key(taskId(i)), jobName(i),blocker(i),entries(i)[0][3],people[taskId(i)%4]]
            .join(' ')
            .toLowerCase()
            .includes(q),
      )
      .map(workRow)
      .join('') || '<div class="row">Работ не найдено</div>'
}
function jobs() {
  return `<div class="flex tools"><input class="grow" type="search" aria-label="Поиск работ" placeholder="Название, номер, задача или исполнитель" data-input="jobs"><select id="filter" data-change="jobs"><option value="">Все статусы</option>${['В работе', 'Проверка', 'Пауза', 'Завершена'].map((t) => `<option>${t}</option>`).join('')}</select></div><div class="panel compact" id="list"></div>`
}
const planLink = (i) => `<a class="blue" href="${link('plan', i)}">${plan(i)} · ${s[8 + i]}</a>`
function entries(i) {
  const log=baseEntries(i)
  if(resumed[w].has(i))log.unshift(['14:34','В работе','blue','Работа продолжена','Сводка подготовлена. Дальше: '+(blocker(i)||queueFor(taskId(i))[3])])
  return log
}
function baseEntries(i) {
  if (created[w].has(i))
    return [
      ['14:33', 'В работе', 'blue', 'Подготовлена сводка', queueFor(taskId(i))[3]],
      ['14:32', 'Старт', 'green', 'Пункт взят с доски', `${s[0]} · ${key(taskId(i))} · ${job(i)}`],
    ]
  const t = taskId(i),
    pr = 'PR #' + prId(t)
  const latest =
    i === 0
      ? [
          'Ошибка',
          'red',
          'Jenkins · 8 из 9 проверок прошли',
          `${builds(t)[1].name}: test_date_range пропустил записи за последний день.`,
        ]
      : i === 2
        ? ['Ожидание', 'orange', 'Работа приостановлена', 'Ожидается подтверждение формата данных.']
        : jobStatus[i] === 'Завершена'
          ? [
              'Готово',
              'green',
              'Проверка завершена',
              'Все проверки прошли. Результат передан в задачу ' + key(t) + '.',
            ]
          : ['В работе', 'blue', 'Запущены проверки', 'Семь проверок прошли, ещё две выполняются.']
  return [
    ['14:' + (31 - 3 * i), ...latest],
    [
      '13:54',
      'Публикация',
      'blue',
      i === 7 ? 'Тестовые данные готовы' : w === 2 ? 'Подготовлены изменения' : pr + ' · Open',
      `${people[i % 4]}: ${jobName(i)}.`,
    ],
    [
      '13:42',
      'Тесты',
      'green',
      'Локальные тесты прошли',
      '24 проверки, 0 ошибок. Проверены пустые и неполные данные.',
    ],
    [
      '13:21',
      'Старт',
      'muted',
      'Создана рабочая копия',
      `Ветка work/${key(t)}-${job(i).slice(1)} · база main.`,
    ],
  ]
}
function journal() {
  const q = $('#query').value.trim().toLowerCase(),
    f = $('#status').value
  $('#journal').innerHTML =
    entries(item)
      .filter((e) => (!f || e[1] === f) && e.join(' ').toLowerCase().includes(q))
      .map(
        ([time, t, c, title, text]) =>
          `<div class="entry"><time>${time}</time><div><div class="flex"><b>${title}</b>${pill(t, c)}</div><p>${text}</p></div></div>`,
      )
      .join('') || '<div class="row">Нет подходящих записей</div>'
}
function workReviews(i) {
  if (w === 2 || i === 7 || created[w].has(i)) return ''
  const notes = [
    [
      '14:04',
      'Игорь',
      i === 0 ? 'Нужны правки' : stages[i] === 1 ? 'Ожидается' : 'Одобрено',
      i === 0
        ? 'Добавьте проверку последнего дня диапазона.'
        : stages[i] === 1
          ? 'Ревью запрошено.'
          : 'Проверил изменения, замечаний нет.',
    ],
    ['13:59', 'Анна', 'Одобрено', 'Проверила основной сценарий и пустую выдачу.'],
  ]
  return `<h2>Ревью <a class="end textlink" href="${link('pr',i)}">${git}PR #${prId(i)}</a></h2>${box(notes.map(([time, name, status, text]) => `<div class="entry"><time>${time}</time><div><div class="flex"><b>${name}</b>${pill(status, status === 'Одобрено' ? 'green' : status === 'Ожидается' ? 'muted' : 'red')}</div><p>${text}</p></div></div>`).join(''))}`
}
function blocker(i) {
  if(i===2)return 'Нужен формат данных'
  if(i===0)return 'Не прошёл test_date_range'
  if(i===6)return 'Конфликт в двух файлах'
  return ''
}
function showChat(i,resume=false) {
  const t=taskId(i)
  const next=blocker(i)||queueFor(t)[3]
  approval.innerHTML=`<div class="flex space"><b>${resume?'Продолжить работу':'Чат OpenCode'} · ${job(i)}</b><button data-click="close">×</button></div>
    <h2>${jobName(i)}</h2>${sheet([['Воркспейс',s[0]],['Задача',key(t)],['Последнее',entries(i)[0][3]],['Дальше',statusOf(i)==='Завершена'?'Работа завершена':next]])}
    <p class="brief">Демо · ${resume?'Продолжение сохранит номер и журнал работы. Перед записью нужно проверить права и состояние копии.':'Показана сводка связанной сессии. Переход в OpenCode будет доступен после интеграции.'}</p>
    ${resume?`<button class="primary" data-click="resume:${i}">Продолжить в демо</button>`:''}`
  approval.showModal()
}
function work(i) {
  if (i >= 10 && !created[w].has(i))
    return '<p>Демонстрационная работа сброшена.</p><a href="' + link('tasks') + '">К доске</a>'
  const t = taskId(i),
    summary =
      i === 0 ? 'Осталось исправить границу периода и повторить проверку в Chromium.' : entries(i)[0][4]
  const description =
    i === 7
      ? 'Подготовить синтетические примеры для пограничных случаев.'
      : w === 0 && i === 0
        ? 'Добавить поиск по тексту сообщений и фильтр по датам. Включать в выдачу оба дня выбранного периода.'
        : `Проверить сценарий «${jobName(i)}» в ${s[0]} на полных и неполных данных. Добавить автоматические проверки.`
  return `<section class="panel"><div class="flex space wrap"><code>${job(i)}</code>${pill(statusOf(i),statusOf(i)==='В работе'?'blue':jobColor[i])}</div><h3 style="margin:8px 0">${jobName(i)}</h3><p class="about">${i>=10?queueFor(t)[3]:description}</p><div class="flex space wrap">${owner(t)}<a class="internal" href="${link('task', t)}">${contour(w)}${key(t)}</a></div><div class="brief"><small>Краткий итог</small>${summary}</div>${sheet(
    [
      ...(blocker(i)?[['Блокер',`<span class="orange">${blocker(i)}</span>`]]:[]),
      ['Планы', planIds(i).map(planLink).join('<br>')||'Нет привязки'],
      ['Рабочая копия', i>=10?'Ещё не создана':`<code>${s[3]}/work/${key(t)}-${job(i).slice(1)}</code>`],
      ['Последнее',`${entries(i)[0][0]} · ${entries(i)[0][3]}`],
    ],
  )}<div class="flex wrap tools"><button data-click="chat:${i}">Перейти в чат</button>${statusOf(i)!=='Завершена'&&!resumed[w].has(i)?`<button class="primary" data-click="continueJob:${i}">Продолжить</button>`:''}</div></section>
 ${ops.workAssets(w,i)}
 <h2>Журнал ${pill(entries(i).length, 'muted')}</h2><div class="flex tools"><input id="query" type="search" class="grow" placeholder="Поиск по журналу" aria-label="Поиск по журналу" data-input="journal"><select id="status" aria-label="Статус записи" data-change="journal"><option value="">Все статусы</option>${entries(
   i,
 )
   .map((e) => `<option>${e[1]}</option>`)
   .join('')}</select></div><section class="panel compact" id="journal"></section>${workReviews(i)}`
}
function mark(i, j, input) {
  if(input.checked&&planning.depends(w,i,j).some(r=>!r.done)){
    input.checked=false
    return notify('Сначала завершите зависимые шаги')
  }
  if(!input.checked&&marks[w].some((flags,p)=>flags.some((done,k)=>done&&planning.depends(w,p,k).some(r=>r.p===i&&r.k===j)))){
    input.checked=true
    return notify('Сначала снимите отметку с последующих шагов')
  }
  marks[w][i][j] = input.checked
  for(const el of document.querySelectorAll('.plan')){
    const n=Number(el.dataset.plan)
    const opened=[...el.querySelectorAll('.branch details')].map(d=>d.open)
    el.outerHTML=tree(n,el.open??true)
    $(`[data-plan="${n}"]`).querySelectorAll('.branch details').forEach((d,k)=>d.open=opened[k])
  }
  const root = $(`[data-plan="${i}"]`)
  root.querySelectorAll('input')[j].focus({ preventScroll: true })
}
function tree(i, open) {
  const flags = marks[w][i],
    done = flags.filter(Boolean).length,
    detail = page === 'plan'
  const title = `<span class="grow planname"><code>${plan(i)}</code><b>${s[8 + i]}</b></span>`
  const progress = Math.round((100 * done) / flags.length)
  const heading = `${detail ? title : `<a class="grow" href="${link('plan', i)}">${title}</a>`}${pill(`${done} из ${flags.length} · ${progress}%`, s[2])}`
  function step(j, id, name) {
    return planning.step(w,i,j,id,name)
  }
  function group(id, name, start, end, children) {
    const count = flags.slice(start, end).filter(Boolean).length
    return `<details ${open ? 'open' : ''}><summary><code>${id}</code><b class="grow">${name}</b><small class="${count === end - start ? 'green' : ''}">${count} / ${end - start}</small></summary><div>${children}</div></details>`
  }
  const cases = group(
    '1.1.2',
    'Граничные случаи',
    1,
    3,
    step(1, '1.1.2.a', 'Пустая выборка') + step(2, '1.1.2.b', 'Последний день периода'),
  )
  const branches =
    group(
      '1',
      'Подготовка',
      0,
      3,
      group('1.1', 'Сценарии', 0, 3, step(0, '1.1.1', 'Основной сценарий') + cases),
    ) +
    group(
      '2',
      'Реализация и проверка',
      3,
      5,
      step(3, '2.1', 'Внести изменения') + step(4, '2.2', 'Проверить сборку'),
    )
  const body = `${bar(progress, s[2])}<div class="branch">${branches}</div>`
  return detail
    ? `<section class="panel plan" data-plan="${i}"><div class="flex planhead">${heading}</div>${body}</section>`
    : `<details class="panel plan" data-plan="${i}" ${open ? 'open' : ''}><summary>${heading}</summary>${body}</details>`
}
function plans() {
  return `<div class="flex tools wrap"><button data-click="expand">Развернуть всё</button><button data-click="collapse">Свернуть всё</button><button data-click="waiting">Ждут решения</button></div>${tree(0, true) + tree(1, false)}`
}
function planPage(i) {
  return `${tree(i, true)}<h2>Связанные работы</h2>${box(
    currentJobs()
      .filter((j) => planIds(j).includes(i))
      .map(workRow)
      .join(''),
  )}`
}
function inbox() {
  const cards = requests
    .map((r, i) => ({ r, i }))
    .filter(({ r }) => !!r.decision === historyMode)
    .sort((a, b) => a.r.time.localeCompare(b.r.time))
  return `<nav>${['Активные', 'История'].map((t, i) => `<button class="${+historyMode === i ? 'active' : ''}" data-click="history:${i}">${t} · ${requests.filter((r) => +!!r.decision === i).length}</button>`).join('')}</nav><div class="stack">${cards.map(({ r, i }) => `<article class="panel request"><div class="flex wrap"><a href="#overview/${r.w}">${contour(r.w)}${spaces[r.w][0]}</a><time>${r.time}</time><span class="end">${r.decision ? pill(r.decision, r.decision === 'Отклонено' ? 'red' : 'green') : pill('До ' + r.until, 'orange')}</span></div><h3>${r.t}</h3><p>${r.body}</p>${r.decision ? `<small>${r.via} · ${r.result}</small>` : `<div class="flex controls wrap"><small style="margin-right:auto">Демо · Jwu и Telegram</small><button class="red" data-click="reject:${i}">Отклонить</button><button class="primary" data-click="accept:${i}">Разрешить</button></div>`}</article>`).join('') || 'Нет ожидающих запросов'}</div>`
}
function decide(i, yes) {
  const r = requests[i]
  if (r.decision) return
  Object.assign(r, {
    decision: yes ? 'Разрешено' : 'Отклонено',
    via: 'Jwu · демо',
    result: yes ? 'Симуляция · не запускалось' : 'Отменено',
  })
  approval.close()
  render()
  notify('Перенесено в историю · демо')
}
function storage(expand) {
  const data = [
      [24, 19, 9, 4],
      [11, 8, 5, 2],
      [6, 3, 2, 1],
    ],
    labels = ['Рабочие копии', 'Стенды', 'Кеши и сборки', 'Временные файлы'],
    colors = ['blue', 'purple', 'green', 'orange']
  const totals = labels.map((_, j) => data.reduce((sum, a) => sum + a[j], 0)),
    total = totals.reduce((a, b) => a + b)
  const segments = (a) =>
    `<div class="bar">${a.map((v, j) => `<i class="${colors[j]}" style="flex-grow:${v}" title="${labels[j]} · ${v} ГБ"></i>`).join('')}</div>`
  const legend = (a) =>
    `<div class="usage">${a.map((v, j) => `<span><i class="${colors[j]}">●</i> ${labels[j]}<b>${v} ГБ</b></span>`).join('')}</div>`
  return `<section class="panel drive"><details ${expand ? 'open' : ''}><summary title="Показать или скрыть распределение места"><div class="flex space wrap"><b>Диск Mac mini</b><small>380 из 500 ГБ занято · 76% ⌄</small></div>
 <div class="bar"><i class="blue" style="flex-grow:${total}"></i><i class="muted" style="flex-grow:286"></i><i style="flex-grow:120;background:transparent"></i></div>
 <div class="flex wrap space"><small class="blue">Jwu · ${total} ГБ</small><small>Вне Jwu · 286 ГБ</small><small>Свободно · 120 ГБ</small></div>
 </summary><div>${segments(totals)}${legend(totals)}
 ${spaces.map(([name, , , , , , size], i) => `<details ${expand && i === 0 ? 'open' : ''}><summary><b>${name}</b><small class="end">${size} ГБ</small></summary><div>${legend(data[i])}</div></details>`).join('')}
 <small>Временные файлы — старые логи и остатки сборок. Перед удалением нужна проверка.</small></div></details></section>`
}
function system() {return ops.diagnostics()+storage(false)}
function inboxIcon() {
  const n = requests.filter((r) => !r.decision).length
  return `<a class="inbox-icon" title="Согласования · ${n}" aria-label="Согласования: ${n}" href="#inbox" data-click="inbox">${icon('M4 3h16v18H4z M8 11l3 3 5-6')}${n ? `<b>${n}</b>` : ''}</a>`
}
const globalNames = { home: 'Главная', global: 'Общие правила', system: 'Система', inbox: 'Согласования',resources:'Ресурсы',events:'Уведомления',access:'Политики' }
const house = icon('M3 11l9-8 9 8 M5 10v11h5v-7h4v7h5V10')
function globalNav() {
  const icons = {
    home: house,
    system: icon('M3 12h5l3-7 4 14 2-7h4'),
    global: icon('M5 3h14v18H5z M9 8h6 M9 12h6 M9 16h4'),
    inbox: icon('M4 3h16v18H4z M8 11l3 3 5-6'),
  }
  icons.resources=icon('M3 4h18v7H3z M3 14h18v7H3z M6 8h2 M6 18h2')
  icons.events=icon('M5 16v-6a7 7 0 0 1 14 0v6l2 2H3z M10 21h4')
  icons.access=icon('M4 10h16v11H4z M7 10V7a5 5 0 0 1 10 0v3')
  return `<div class="local"><h1>Jwu</h1>${page === 'home' ? syncButton() : ''}${inboxIcon()}<details class="switch"><summary><span>${icons[page]}${globalNames[page]}</span></summary><div class="panel">${['home','resources','system','global','access'].map((n) => `<a href="#${n}" class="${n === page ? 'active' : ''}">${icons[n]}${globalNames[n]}${n === page ? '<span class="end">✓</span>' : ''}</a>`).join('')}<hr><small style="padding:8px">Воркспейсы</small>${spaces.map(([name], i) => `<a href="#overview/${i}">${contour(i)}${name}</a>`).join('')}</div></details></div>`
}
const context={demo,job,currentJobs,link,pill,box,row,sheet,notify,render,approval,queues,preferences,workspace:()=>w}
const ops=createOperations(context)
const planning=createPlanning(context)
const initialCompact=location.hash.match(/^#tasks\/(\d+)\/compact$/)
if(initialCompact&&planning.layouts[+initialCompact[1]])planning.layouts[+initialCompact[1]].dense=true
const backButton=()=>`<button class="back" data-click="back" title="Назад" aria-label="Назад">${icon('M20 12H4 M11 5l-7 7 7 7')}</button>`
const reviews=createReview({...context,backButton,key,external,prId,related,buildColor})
const trail=[]
let restore
document.addEventListener('click',event=>{
  const a=event.target.closest('a[href^="#"]')
  if(!a||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey||a.hash===location.hash)return
  if(/^#(task|pr)\//.test(a.hash)){
    trail.push({from:location.hash,to:a.hash,y:window.scrollY,x:$('.board')?.scrollLeft||0})
  }else trail.length=0
})
function render() {
  const route = readRoute(location.hash, demo.workspaces)
  page = route.page
  w = route.workspace
  s = spaces[w]
  item = route.item
  demo.select(w)

  const views = {
      overview: workspace,
      tasks: board,
      task,
      pr:reviews.page,
      jobs,
      job: work,
      plans,
      plan: planPage,
      config,
      addons,
      settings:()=>planning.settings(w),
      policies:()=>planning.policies(w),
      rules: () => rules(),
    },
    parent = { task: 'tasks',pr:'tasks', job: 'jobs', plan: 'plans' }[page] || page
  const top = { home, inbox, system, global: () => rules(true),resources:ops.resources,events:ops.events,access:()=>planning.policies(-1) }
  if (Object.hasOwn(top, page)) main.innerHTML = globalNav() + top[page]()
  else if (Object.hasOwn(views, page))
    main.innerHTML = `<div class="local"><h1><a class="workspace-title" href="#overview/${w}" title="Обзор воркспейса ${s[0]}">${contour(w)}${s[0]}</a></h1>${syncButton(w)}${inboxIcon()}<details class="switch"><summary aria-label="Раздел воркспейса"><span>${tabs[parent]}</span></summary><div class="panel"><a href="#home">${house}Главная</a><hr>${Object.entries(
      tabs,
    )
      .map(
        ([k, n]) =>
          `<a class="${k === parent ? 'active' : ''}" href="${link(k)}">${n}${k === parent ? `<span class="end">${parent === page ? '✓' : 'К списку'}</span>` : ''}</a>`,
      )
      .join('')}</div></details></div>${views[page](item)}`
  else main.innerHTML = home()
  if (page === 'jobs') filterJobs()
  if(page==='inbox')$('nav').insertAdjacentHTML('beforeend',`<a href="#events">Уведомления · ${ops.unread()}</a>`)
  if(page==='events')$('.local').insertAdjacentHTML('afterend',`<nav><a href="#inbox" data-click="inbox">Активные · ${requests.filter(r=>!r.decision).length}</a><a href="#inbox" data-click="goHistory">История · ${requests.filter(r=>r.decision).length}</a><a class="active" href="#events">Уведомления · ${ops.unread()}</a></nav>`)
  if(page==='config')main.insertAdjacentHTML('beforeend',`<p><a class="textlink" href="${link('policies')}">Действующие права и политики</a></p>`)
  if(page==='addons')$('.local').insertAdjacentHTML('afterend',`<div id="installed">${planning.addons(w)}</div>`)
  if (page === 'addons') updatePreview()
  if (page === 'job' && $('#journal')) journal()
  updateSync()
  document.title =
    'Jwu · ' + (tabs[parent] ? s[0] + ' / ' + $('.switch summary').textContent : globalNames[page])
}
document.addEventListener('click', (e) => {
  document.querySelectorAll('.switch[open]').forEach((d) => {
    if (!d.contains(e.target) || e.target.closest('a')) d.open = false
  })
})
document.addEventListener('keydown', (e) => {
  const d = $('.switch[open]')
  if (d && e.key === 'Escape') {
    d.open = false
    d.querySelector('summary').focus()
  }
})
bindControls({
  ...reviews.actions,
  back:()=>{
    if(trail.at(-1)?.to===location.hash){
      restore=trail.pop()
      location.hash=restore.from
    }else location.hash=page==='pr'?link('task',item===8?0:item):link('tasks')
  },
  ...ops.actions,
  ...planning.actions,
  close: () => approval.close(),
  accept: (_, i) => decide(i, true),
  reject: (_, i) => decide(i, false),
  expand: () => togglePlans(true),
  collapse: () => togglePlans(false),
  jobs: filterJobs,
  history: (_, i) => {
    historyMode = !!i
    render()
  },
  inbox: () => {
    historyMode = false
    if (page === 'inbox') render()
  },
  journal,
  goHistory:()=>{historyMode=true},
  step: (el, i, j) => mark(i, j, el),
  diagnose: () => notify('Демо · демон и бот доступны, CI отвечает с задержкой'),
  preference: (el) => {
    preferences[w][el.id] = el.checked
    $('#installed').innerHTML=planning.addons(w)
    updatePreview()
  },
  takeJob: (_, i) => previewJob(i),
  chat:(_,i)=>showChat(i),
  continueJob:(_,i)=>showChat(i,true),
  resume:(_,i)=>{
    if(!openJobs(taskId(i)).includes(i))return
    resumed[w].add(i)
    approval.close()
    if(page==='job'&&item===i)render()
    else location.hash=link('job',i)
    notify(`Демо · продолжена работа ${job(i)}`)
  },
  search: (el) => searchRules(el.value),
  toggleDensity:()=>{
    const x=$('.board').scrollLeft
    const prefs=planning.layouts[w]
    prefs.dense=!prefs.dense
    render()
    $('.board').scrollLeft=x
    $('.density-toggle').focus({preventScroll:true})
  },
  section: (_, n) => {
    selectedSections[w] = n
    render()
  },
  builds: (_, i) => showBuilds(i),
  sync: (_, i) => sync(i),
})
function togglePlans(open) {
  document.querySelectorAll('.plan,.branch details').forEach((d) => (d.open = open))
}
window.addEventListener('hashchange', () => {
  approval.close()
  render()
  if($('.board'))$('.board').scrollLeft=restore?.x||0
  window.scrollTo(0,restore?.y||0)
  restore=undefined
})
render()
