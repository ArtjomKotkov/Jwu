import { el } from './dom.js'

const button = (text, onclick, attrs) => el('button', {type:'button', onclick, ...attrs}, text)
const field = (label, control) => el('label', {}, label, control)

function values(text) {
  const unique = new Map()
  for (const item of text.split(',')) {
    const value = item.trim()
    if (value && !unique.has(value.toLowerCase())) unique.set(value.toLowerCase(), value)
  }
  return [...unique.values()]
}

export function groupEditor(ctx) {
  const settings = ctx.data.groupSettings
  // replaceChildren converts null to visible text.
  if (!ctx.writable || !settings) return ''
  const title = 'Группы доски'
  let editor
  return button(title, () => ctx.dialog(title, editor ??= buildEditor(ctx, settings)),
    {class:'group-editor-open', 'aria-haspopup':'dialog'})
}

function buildEditor(ctx, {groups, sources, statuses = [], version, custom}) {
  const options = Object.entries(sources)
  const rows = []
  const list = el('div', {class:'group-list'})
  const error = el('div', {class:'red', role:'alert'})
  const add = button('Добавить группу', () => {
    const row = makeGroup({name:'', rules:[{source:options[0][0]}]})
    rows.push(row)
    draw()
    row.node.open = true
    row.name.focus()
  })

  function draw() {
    add.disabled = rows.length >= 20 || !options.length
    rows.forEach((row, index) => {
      row.up.disabled = index === 0
      row.down.disabled = index === rows.length - 1
      row.remove.disabled = rows.length === 1
    })
    list.replaceChildren(...rows.map(row => row.node))
  }

  function makeGroup(group) {
    const title = el('b', {class:'grow'}, group.name || 'Новая группа')
    const count = el('small')
    const summary = el('summary', {}, title, count)
    const name = el('input', {value:group.name, maxlength:60, required:true,
      oninput:() => { title.textContent = name.value.trim() || 'Новая группа' }})
    const move = delta => {
      const index = rows.indexOf(row)
      rows.splice(index, 1)
      rows.splice(index + delta, 0, row)
      draw()
      summary.focus()
    }
    const up = button('↑ Выше', () => move(-1))
    const down = button('↓ Ниже', () => move(1))
    const remove = button('Удалить группу', () => {
      const index = rows.indexOf(row)
      rows.splice(index, 1)
      draw()
      ;(rows[index] || rows[index-1]).summary.focus()
    }, {class:'red'})
    const rules = []
    const ruleList = el('div', {class:'stack'})
    const addRule = button('Добавить правило', () => {
      const rule = makeRule({source:options[0][0]})
      rules.push(rule)
      drawRules()
      rule.source.focus()
    })
    function drawRules() {
      count.textContent = `Правил: ${rules.length}`
      addRule.disabled = rules.length >= 12 || !options.length
      rules.forEach((rule, i) => {
        rule.legend.textContent = i ? `Или правило ${i+1}` : 'Правило 1'
        rule.remove.disabled = rules.length === 1
      })
      ruleList.replaceChildren(...rules.map(rule => rule.node))
    }
    function makeRule(data) {
      const legend = el('legend')
      const source = el('select', {}, !Object.hasOwn(sources, data.source) &&
        el('option', {value:'', disabled:true, selected:true}, 'Выберите источник'), options.map(([value, label]) =>
        el('option', {value, selected:value === data.source}, label)))
      const status = el('input', {value:data.statuses?.join(', ') || '', placeholder:'Любые'})
      const prefix = el('input', {value:data.prefixes?.join(', ') || '', placeholder:'APP, DEMO'})
      const pick = statuses.length > 0 && el('select', {'aria-label':'Добавить статус', onchange:() => {
        status.value = values(`${status.value},${pick.value}`).join(', ')
        pick.value = ''
      }}, el('option', {value:''}, 'Добавить статус…'), statuses.map(value => el('option', {value}, value)))
      const remove = button('Удалить правило', () => {
        const index = rules.indexOf(rule)
        rules.splice(index, 1)
        drawRules()
        ;(rules[index] || rules[index-1]).source.focus()
      }, {class:'red'})
      const node = el('fieldset', {class:'group-rule'}, legend, field('Источник', source),
        field('Статусы задач', status), pick, field('Префиксы ключей', prefix), remove)
      const rule = {node, legend, source, status, prefix, remove}
      return rule
    }
    rules.push(...group.rules.map(makeRule))
    drawRules()
    const node = el('details', {}, summary, el('div', {class:'stack'},
      el('div', {class:'flex wrap'}, up, down, remove), field('Название группы', name), ruleList, addRule))
    const row = {node, summary, name, up, down, remove, rules}
    return row
  }

  function invalid(row, input, message) {
    row.node.open = true
    error.textContent = message
    input.focus()
  }
  function save() {
    if (!rows.length || rows.length > 20) {
      error.textContent = 'Нужно от 1 до 20 групп.'
      return
    }
    const draft = []
    const names = new Set()
    for (const row of rows) {
      const name = row.name.value.trim()
      if (!/^[\p{L}\p{N}_][\p{L}\p{N}_ .,:()/+&—–-]{0,59}$/u.test(name))
        return invalid(row, row.name, 'Введите от 1 до 60 символов без разметки и эмодзи. Начните с буквы или цифры.')
      if (names.has(name.toLowerCase())) return invalid(row, row.name, 'Такое название уже есть. Выберите другое.')
      names.add(name.toLowerCase())
      const rules = []
      if (!row.rules.length || row.rules.length > 12)
        return invalid(row, row.name, 'В группе должно быть от 1 до 12 правил.')
      for (const {source, status, prefix} of row.rules) {
        if (!Object.hasOwn(sources, source.value)) return invalid(row, source, 'Выберите источник.')
        const prefixes = values(prefix.value)
        if (prefixes.some(value => !/^[\p{L}\p{N}_]+-?$/u.test(value)))
          return invalid(row, prefix, 'Укажите префиксы без номера задачи, например APP, DEMO.')
        rules.push({source:source.value, statuses:values(status.value), prefixes})
      }
      draft.push({name, rules})
    }
    return submit(draft)
  }
  async function submit(groups) {
    if (editor.inert) return
    editor.inert = true
    error.textContent = ''
    try {
      const result = await ctx.post('board-groups', {groups, version})
      if (!result?.ok) throw Error(result?.error || 'Не удалось сохранить группы.')
    } catch (e) {
      editor.inert = false
      error.textContent = e.message
      return
    }
    editor.closest('dialog')?.close()
    ctx.refresh()
  }

  rows.push(...groups.map(makeGroup))
  draw()
  const reset = custom && el('details', {class:'group-reset'}, el('summary', {}, 'Вернуть стандартные группы'),
    el('div', {class:'stack'}, 'Свои группы и несохранённые изменения будут удалены.',
      button('Сбросить группы', () => submit(null), {class:'red'})))
  const editor = el('div', {class:'group-editor', role:'group', 'aria-label':'Группы доски'},
    el('div', {class:'group-body stack'},
      el('small', {}, 'Карточка попадёт во все подходящие группы. Достаточно одного правила, в котором выполнены все условия.'),
      el('small', {}, 'Статусы и префиксы — через запятую, регистр не важен. Оставьте поле пустым, чтобы выбрать все значения.'),
      list, add, reset),
    error, button('Сохранить группы', save, {class:'group-save', disabled:!options.length}))
  return editor
}
