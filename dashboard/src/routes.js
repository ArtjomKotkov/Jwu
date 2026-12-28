const globalPages = new Set(['home', 'inbox', 'global', 'system','resources','events','access'])
const localPages = new Set(['overview', 'jobs', 'plans', 'tasks', 'rules', 'config', 'addons','settings','policies'])
const demoItems = {
  pr: [0,1,2,5,6,8,9],
  task: [0, 1, 2, 3, 4, 5, 6, 9],
  job: [0, 1, 2, 5, 6, 7, 10, 11, 12, 13, 14, 15, 16, 19],
  plan: [0, 1],
}

export function readRoute(hash, workspaces) {
  const home = {page: 'home', workspace: 0, item: 0}
  const [page, id, rawItem = '0'] = hash.replace(/^#/, '').split('/')
  if (globalPages.has(page)) return {...home, page}
  if (page === 'chat') {
    const matches = workspaces.filter(ws => ws.id === id)
    if (matches.length !== 1) return home
    return {...home, page: 'overview', workspace: workspaces.indexOf(matches[0])}
  }
  if (!/^\d+$/.test(id) || !workspaces[Number(id)]) return home
  const workspace = Number(id)
  if (localPages.has(page)) return {...home, page, workspace}
  if (page==='pr' && workspace===2) return {...home,page:'tasks',workspace}
  if (page==='job' && /^\d+$/.test(rawItem) && Number.isSafeInteger(+rawItem) && +rawItem>=10)
    return {page, workspace, item:+rawItem}
  if (!Object.hasOwn(demoItems, page) || !demoItems[page].includes(Number(rawItem))) return home
  return {page, workspace, item: Number(rawItem)}
}
