const states = new Map([
  ['running',['Индексируется','blue']], ['ready',['Актуально','green']],
  ['partial',['Неполные данные','orange']], ['stale',['Устарело','orange']],
  ['error',['Ошибка','red']], ['empty',['Нет индекса','muted']],
  ['forbidden',['Нет доступа','orange']], ['offline',['Нет связи','orange']],
  ['unknown',['Нет данных','muted']],
])

function text(value) {
  return String(value ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;')
}

export function progress(rows) {
  if (!rows.length || rows.some(({files,total,state}) =>
    !['ready','running'].includes(state) || !Number.isSafeInteger(total) ||
    !Number.isSafeInteger(files) || files < 0 || total < files)) return null
  const {files, total} = rows.reduce((r, item) => ({
    files:r.files + item.files, total:r.total + item.total,
  }), {files:0,total:0})
  if (!total) return null
  return {files,total,percent:Math.floor(100 * files / total)}
}

function badge(state) {
  const [label,color] = states.get(state) ?? states.get('unknown')
  return `<span class="pill ${color}">${label}</span>`
}

function meter(rows) {
  const value=progress(rows)
  if (!value) return ''
  const {files,total,percent}=value
  return `<div class="index-meter">
    <progress aria-label="Проиндексировано файлов" value="${files}" max="${total}"></progress>
    <small>${files} из ${total} файлов</small><b>${percent}%</b>
  </div>`
}

export function indexPanel(snapshot) {
  const {state,updated,folders=[]}=snapshot ?? {}
  const canShow=['ready','running','partial','stale','error'].includes(state)
  const visible=canShow && Array.isArray(folders) ? folders : []
  const heading=`<div class="flex wrap"><b>Индексация</b>${badge(state)}
    ${canShow && updated ? `<small class="end">Обновлено ${text(updated)}</small>`:''}</div>`
  if (!visible.length) {
    return `<section class="panel index-panel">${heading}
      ${state==='empty'?'<small>Воркспейс ещё не индексировали.</small>':''}</section>`
  }
  return `<section class="panel index-panel">${heading}
    ${['ready','running'].includes(state)?meter(visible):''}
    <details ${state==='partial'||state==='error'?'open':''}>
      <summary>По папкам <small>${visible.length}</small></summary>
      <div>${visible.map(row=>`<section class="index-folder">
        <div class="flex wrap"><code>${text(row.name)}</code>${badge(row.state)}
          <small class="end">${text(row.updated)}</small></div>
        ${meter([row])}${row.message?`<small>${text(row.message)}</small>`:''}
      </section>`).join('')}</div>
    </details></section>`
}
