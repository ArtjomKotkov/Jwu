import {el, link, box} from './dom.js'

const validVersion = data => typeof data?.version === 'string' && data.version.length > 0
const validCount = n => Number.isSafeInteger(n) && n >= 0

export const readInbox = async (request, local) => {
  const result = await request('view', local ? {page:'inbox', ws:local.slug} : {page:'inbox-all'})
  const {data} = result
  if (!Array.isArray(data?.requests)) throw Error('Очередь недоступна.')
  if (local) {
    data.requests = data.requests.map(row => ({...row, ws:local.slug, workspaceName:local.name}))
    data.local = local
  } else {
    const allowed = new Set(data.spaces.map(s => s.slug))
    if (!validVersion(data) || data.requests.some(row => !row.ws || !allowed.has(row.ws)))
      throw Error('Неполная очередь.')
  }
  return result
}

export function pickWorkspace(ctx, page, spaces) {
  ctx.dialog(page === 'events' ? 'Уведомления · выберите воркспейс' : 'Согласования · выберите воркспейс',
    box(spaces.filter(s => page !== ctx.page || ctx.ws !== s.slug).map(s => link([el('span',{class:'grow'},`${s.name} · ${s.slug}`),
      el('small',{},page === 'events' ? s.unread : s.pending)],page,s.slug,page === 'events' ? '' : ctx.item,'row'))))
}

// Keep the last total with the cached home response, never on a single workspace.
export function watchInbox(ctx, summary, root, request, alive) {
  const badge = root.querySelector('.inbox-icon')
  const active = root.querySelector('.events-active')
  const queue = ctx.queue
  let local = queue && ctx.data.local
  const {spaces} = summary.data
  let timer, serial = 0
  function paint(count, failed = false) {
    if (validCount(count)) summary.pending = count
    const total = summary.pending
    summary.stale = failed || !validCount(total)
    const text = summary.stale ? (total ? `${total}!` : '?') : String(total)
    const label = `Согласования: ${text}${summary.stale ? ' · Не удалось обновить общий счётчик' : ''}`
    if (badge.getAttribute('aria-label') === label) return
    badge.setAttribute('aria-label',label)
    badge.title = label
    badge.querySelector('b')?.remove()
    if (text !== '0') badge.append(el('b',{},text))
    if (active) active.textContent = `Активные · ${text}`
  }
  const countRequests = data => validCount(data.pending) ? data.pending : data.requests.filter(r => r.status === 'pending').length
  if (queue && !local) paint(countRequests(ctx.data))
  else paint(summary.pending ?? spaces.reduce((sum,s) => sum + s.pending,0),summary.stale || !!local)

  function schedule() {
    clearTimeout(timer)
    if (alive() && !document.hidden) timer = setTimeout(check,7000)
  }
  // A foreground confirmation supersedes an in-flight poll. Never reuse a
  // response that started before the user pressed the confirmation button.
  async function check(force = false) {
    if (!alive() || document.hidden) return false
    clearTimeout(timer)
    const id = ++serial
    const current = () => alive() && id === serial && !document.hidden
    try {
      if (!force) {
        const {data,writable} = await request('view',{page:'inbox-status'})
        if (!current()) return false
        if (!validVersion(data) || !validCount(data.pending)) throw Error()
        if (!queue || (data.version === ctx.data.version && writable === ctx.writable && !queue.stale)) {
          paint(data.pending)
          return true
        }
      }
      // A valid global status after an initial failure can restore the full queue.
      const fresh = await readInbox(request,force ? local : undefined)
      if (!current()) return false
      queue.update(fresh)
      local = fresh.data.local
      if (!local) paint(countRequests(fresh.data))
      return true
    } catch {
      if (current()) {
        paint(undefined,true)
        if (queue && (!local || force)) queue.error()
      }
      return false
    } finally {
      if (current()) schedule()
    }
  }
  ctx.checkInbox = () => check(true)
  function visibility() {
    serial++
    clearTimeout(timer)
    if (!document.hidden) void check()
  }
  document.addEventListener('visibilitychange',visibility)
  schedule()
  return () => {
    serial++
    clearTimeout(timer)
    document.removeEventListener('visibilitychange',visibility)
  }
}
