import { el, icon } from './dom.js'

const div=(cls,...children)=>el('div',{class:cls},children)
const text=(cls,label)=>el('span',{class:cls},label)
const key=m=>`${m.providerID}/${m.id}`
const provider=id=>({openai:'OpenAI',opencode:'OpenCode',anthropic:'Anthropic',google:'Google'})[id] || id
const mode=id=>id==='xhigh'?'XHigh':id.charAt(0).toUpperCase()+id.slice(1)
const fold=s=>s.toLowerCase().replace(/[\s./_-]+/g,'')
const arrow=()=>icon('M6 9l6 6 6-6')

export function launchPicker(ctx,paths,initial,load,choose,locked) {
  const prefs=ctx.preferences || {}
  const disk=ctx.data.launchDisk
  const space=disk ? `Копии: ${disk.path}. Свободно ${disk.free.toFixed(2)} ГиБ. Пороги: жёсткий ${disk.hard}, мягкий ${disk.soft} ГиБ. `+
    (!disk.hardOk ? 'Новая копия недоступна. Анализ и повторное использование доступны.' :
      !disk.ok ? 'Новая копия требует отдельного согласия.' : 'Места для новой копии достаточно.') :
    'Место для новой копии не проверено.'
  let folder=initial, revision=0, catalog=[], selected, variant, cursor=0, rows=[]
  const options=[]
  const current=text('launch-directory',folder || 'Выберите папку')
  const selection=text('launch-model','Выберите модель')
  const variants=el('div',{class:'model-modes',role:'group','aria-label':'Режим модели'})
  const list=el('div',{class:'model-list',role:'group','aria-label':'Модель нового чата'})
  const filter=el('input',{type:'search',placeholder:'Поиск моделей','aria-label':'Поиск моделей',
    oninput:()=>{cursor=0;render()},onkeydown:event=>{
      if(event.key==='Escape'){
        event.preventDefault()
        if(filter.value){filter.value='';render()} else models.open=false
      }
      if(!rows.length) return
      if(event.key==='Enter'){event.preventDefault();rows[cursor].click()}
      if(!['ArrowDown','ArrowUp'].includes(event.key)) return
      event.preventDefault()
      cursor=(cursor+(event.key==='ArrowDown'?1:-1)+rows.length)%rows.length
      highlight()
      rows[cursor].scrollIntoView({block:'nearest'})
    }})
  const models=el('details',{class:'launch-field',ontoggle:()=>{
    if(models.open){folders.open=false;filter.focus();filter.select()}
  }},el('summary',{},icon('M12 2l9 5v10l-9 5-9-5V7z M3 7l9 5 9-5 M12 12v10'),selection,arrow()),
  div('model-picker',filter,list))
  const children=new Map()
  for(const path of [...paths].sort((a,b)=>a.localeCompare(b))){
    const parent=paths.filter(p=>path.startsWith(p+'/')).sort((a,b)=>b.length-a.length)[0] || ''
    if(!children.has(parent)) children.set(parent,[])
    children.get(parent).push(path)
  }
  function tree(parent){
    return (children.get(parent)||[]).map(path=>{
      const name=parent ? path.slice(parent.length+1) : path.split('/').at(-1) || path
      const group=children.has(path)?div('folder-children',tree(path)):null
      const toggle=group && el('button',{class:'folder-toggle','aria-label':`Подпапки ${name}`,
        'aria-expanded':'true',onclick:()=>{
          group.hidden=!group.hidden
          toggle.setAttribute('aria-expanded',String(!group.hidden))
        }},arrow())
      const option=el('button',{class:'launch-option',title:path,'aria-label':path,
        'aria-pressed':String(path===folder),onclick:()=>{
          if(locked()) return
          folders.open=false
          if(folder===path) return
          folder=path
          current.replaceChildren(path)
          for(const node of options) node.setAttribute('aria-pressed',String(node===option))
          reload()
        }},icon('M3 6h7l2 2h9v12H3z'),text('grow',name),text('folder-mark','✓'))
      options.push(option)
      return div('folder-node',div('folder-row',toggle || text('folder-space',''),option),group)
    })
  }
  const folders=el('details',{class:'launch-field',open:!folder,ontoggle:()=>{if(folders.open) models.open=false}},
    el('summary',{},icon('M3 6h7l2 2h9v12H3z'),current,arrow()),
    el('div',{class:'folder-tree',role:'group','aria-label':'Папка нового чата'},tree('')))
  function remember(field,id,limit,remove=false){
    const rest=(prefs[field]||[]).filter(k=>k!==id)
    prefs[field]=(remove?rest:[id,...rest]).slice(0,limit)
    ctx.savePreferences?.(prefs)
  }
  function highlight(){
    rows.forEach((button,i)=>button.setAttribute('data-cursor',String(i===cursor)))
  }
  function pick(m,v){
    if(locked() || !catalog.includes(m)) return
    selected=m
    variant=v
    choose({providerID:m.providerID,id:m.id,...(v?{variant:v}:{})})
    selection.replaceChildren(m.name || m.id, text('model-sub',provider(m.providerID)))
    variants.replaceChildren()
    for(const id of m.variants||[]){
      variants.append(el('button',{'aria-pressed':String(v===id),onclick:()=>pick(m,id)},mode(id)))
    }
    models.open=false
    remember('recentModels',key(m),5)
    filter.value=''
    render()
  }
  function render(){
    list.replaceChildren()
    rows=[]
    const query=fold(filter.value)
    const matches=catalog.filter(m=>fold(`${m.name || ''} ${key(m)}`).includes(query))
    function group(label,items){
      if(!items.length) return
      list.append(el('small',{},label))
      for(const m of items){
        const variants=m.variants || []
        const v=selected===m ? variant : variants.includes(m.defaultVariant)?m.defaultVariant:
          variants.includes('medium')?'medium':variants[0]
        const fav=prefs.favoriteModels?.includes(key(m))
        const button=el('button',{class:'model-choice',title:`${m.name || m.id} · ${key(m)}`,
          'aria-pressed':String(selected===m),onclick:()=>pick(m,v)},
          text('model-logo',provider(m.providerID).slice(0,1)),text('model-name',m.name || m.id),
          v && text('model-sub',mode(v)),selected===m && text('folder-mark','✓'))
        rows.push(button)
        list.append(div('model-row',button,el('button',{class:'model-star',
          'aria-label':`${fav?'Убрать из избранного':'В избранное'}: ${m.name || m.id}`,
          'aria-pressed':String(!!fav),onclick:()=>{
            if(locked()) return
            remember('favoriteModels',key(m),30,fav)
            render()
            filter.focus()
          }},fav?'★':'☆')))
      }
    }
    const saved=field=>(prefs[field]||[]).map(id=>matches.find(m=>key(m)===id)).filter(Boolean)
    if(!query){group('Избранное',saved('favoriteModels'));group('Недавние',saved('recentModels'))}
    for(const id of [...new Set(matches.map(m=>m.providerID))].sort())
      group(provider(id),matches.filter(m=>m.providerID===id))
    if(!rows.length) list.append(div('model-empty','Модели не найдены'))
    cursor=Math.max(0,Math.min(cursor,rows.length-1))
    highlight()
    list.scrollTop=0
  }
  async function reload(){
    const rev=++revision
    selected=undefined
    choose(null)
    catalog=[]
    cursor=0
    filter.value=''
    variants.replaceChildren()
    list.replaceChildren()
    selection.replaceChildren(folder?'Загрузка моделей…':'Сначала выберите папку')
    if(!folder) return
    let result
    try {result=await load(folder)} catch {}
    if(rev!==revision || locked()) return
    if(!result?.length){
      selection.replaceChildren('Модели недоступны')
      list.append(el('button',{onclick:reload},'Загрузить заново'))
      return
    }
    catalog=result
    selection.replaceChildren('Выберите модель')
    render()
  }
  return {node:div('launch-folder',el('small',{},'Папка нового чата'),folders,
    el('small',{},space),
    el('small',{},'Модель нового чата'),models,variants),reload,
    directory:()=>folder,lock:()=>{for(const node of options) node.disabled=true}}
}
