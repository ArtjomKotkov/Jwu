export function localTime(value) {
  if (!value) return 'Нет данных'
  const date = new Date(String(value).replace(/([+-]\d\d)(\d\d)$/, '$1:$2'))
  if (!Number.isFinite(+date)) return 'Нет данных'
  const offset = -date.getTimezoneOffset()
  const pad = n => String(n).padStart(2,'0')
  const zone = `UTC${offset < 0 ? '−' : '+'}${pad(Math.floor(Math.abs(offset)/60))}:${pad(Math.abs(offset)%60)}`
  return `${date.toLocaleString('ru-RU',{day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit'})} (${zone})`
}

export function el(tag, attrs, ...children) {
  const node = document.createElement(tag)
  for (const [name, value] of Object.entries(attrs ?? {})) {
    if (value == null || value === false) continue
    if (name.startsWith('on')) node.addEventListener(name.slice(2), value)
    else {
      if (name === 'href' && !/^(#|https:\/\/)/i.test(value)) continue
      node.setAttribute(name, value === true ? '' : String(value))
    }
  }
  for (const child of children.flat(Infinity)) {
    if (child != null && child !== false) node.append(child)
  }
  return node
}

export const route = (page, ws = '', item = '') => '#' + [page, ws, item].map(encodeURIComponent).join('/')
export const link = (label, page, ws, item = '', className = '') =>
  el('a', {href: route(page, ws, item), class: className}, label)
export const pill = (label, color = 'blue') => el('span', {class: `pill ${color}`}, label)
export const box = (...nodes) => el('section', {class: 'panel compact'}, nodes)
export const sheet = rows => el('dl', {class: 'sheet'}, rows.map(([name, value]) =>
  [el('dt', {}, name), el('dd', {}, value)]))

function svg(tag, attrs, ...nodes) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag)
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value)
  for (const child of nodes) node.append(child)
  return node
}

const base = {class:'brand', 'aria-hidden':'true', viewBox:'0 0 24 24'}
export const icon = d => svg('svg', {...base, fill:'none', stroke:'currentColor',
  'stroke-width':1.8, 'stroke-linecap':'round', 'stroke-linejoin':'round'}, svg('path', {d}))

export function brand(provider) {
  if (provider === 'bitbucket') return svg('svg',base,
    svg('path',{fill:'#2684ff','fill-rule':'evenodd',d:'M2 3h20q1 0 .8 1l-3 16q-.2 1-1.2 1H5.4q-1 0-1.2-1l-3-16Q1 3 2 3ZM8.5 9l1.1 6h4.8l1.1-6Z'}),
    svg('path',{fill:'#0052cc',d:'M15.5 9h6.4l-2.1 11q-.2 1-1.2 1h-3L9.6 15h4.8Z'}))
  if (provider === 'jira') return svg('svg', base,
    svg('path', {fill:'#2684ff', d:'M9 2h13v13c-3 0-5-2-5-5V7h-3Q9 7 9 2'}),
    svg('path', {fill:'#1868db', d:'M5 6h11v13q-5 0-5-5v-3h-1Q5 11 5 6'}),
    svg('path', {fill:'#0752bc', d:'M1 10h9v13q-5 0-5-5v-3Q1 15 1 10'}))
  if (provider === 'github') return svg('svg',base,
    svg('path',{fill:'currentColor',d:'M12 .7A11.6 11.6 0 0 0 8.33 23.3c.58.1.79-.25.79-.56v-2.16c-3.23.7-3.91-1.38-3.91-1.38-.53-1.34-1.29-1.7-1.29-1.7-1.05-.72.08-.7.08-.7 1.17.08 1.78 1.2 1.78 1.2 1.04 1.78 2.72 1.27 3.39.97.1-.75.4-1.27.74-1.56-2.58-.29-5.29-1.29-5.29-5.73 0-1.27.45-2.3 1.2-3.11-.12-.3-.52-1.48.11-3.07 0 0 .98-.31 3.19 1.19a11 11 0 0 1 5.8 0C17.13 5.19 18.1 5.5 18.1 5.5c.64 1.59.24 2.77.12 3.07.75.81 1.19 1.84 1.19 3.11 0 4.45-2.71 5.43-5.3 5.72.42.36.79 1.07.79 2.16v3.18c0 .31.21.67.8.56A11.6 11.6 0 0 0 12 .7Z'}))
  if (provider === 'local' || provider === 'git') return svg('svg', base,
    svg('rect', {x:3.5,y:3.5,width:17,height:17,rx:2,transform:'rotate(45 12 12)',fill:'#f05032'}),
    svg('path', {stroke:'white','stroke-width':1.7,d:'M7 4l10 10M12 9v9'}),
    svg('g', {fill:'white'}, ...[[12,9],[12,18],[17,14]].map(([cx,cy]) => svg('circle',{cx,cy,r:2}))))
  return icon('M3 4h18v13H3z M12 17v4 M8 21h8')
}
