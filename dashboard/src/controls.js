// Event delegation keeps controls working after navigation without inline scripts.
export function bindControls(actions) {
  for (const type of ['click', 'input', 'change']) {
    document.addEventListener(type, event => {
      const element = event.target.closest(`[data-${type}]`)
      if (!element) return
      const [name, ...params] = element.dataset[type].split(':')
      if (!Object.hasOwn(actions, name)) return
      actions[name](element, ...params.map(p => p === '' ? undefined : Number(p)))
    })
  }
}
