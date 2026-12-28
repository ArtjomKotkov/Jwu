const operations=['Commit','Push','Force push','Merge','Публикация комментария','Запуск CI','Удаление рабочей копии']
const levels=['Запрещено','По согласованию','Разрешено']
const colors=['red','orange','green']
const defaults=[1,1,0,1,1,1,1]
const stepIds=['1.1.1','1.1.2.a','1.1.2.b','2.1','2.2']
const descriptions=['Выбрать типовой набор данных и ожидаемый результат.',
  'Проверить пустую выдачу и отсутствие ошибок.',
  'Согласовать включение последнего дня в выборку.',
  'Обновить выборку и добавить регрессионный тест.',
  'Прогнать модульные тесты и Chromium. Приложить отчёт.']

// Simulation only: no authorization decisions should be made by the frontend.
export function resolvePolicy(layers,index,branch){
  if(branch==='main'&&(index===1||index===2))return {level:0,source:'Защита main',locked:true}
  for(const layer of layers){
    if(layer.values[index]!==undefined)return {level:layer.values[index],source:layer.name,locked:false}
  }
  return {level:defaults[index],source:'Базовые правила Jwu',locked:false}
}

export function createPlanning({demo,job,link,pill,box,row,sheet,notify,render,approval,workspace,preferences}){
  const {spaces,queues,marks}=demo
  const layouts=spaces.map(()=>({order:queues.map((_,i)=>i),hidden:new Set(),dense:false,filter:'all'}))
  const common={name:'Общие политики',values:{2:0,3:1,4:1}}
  const scopes=spaces.map(([name],i)=>[
    {name:'Воркспейс '+name,values:{0:i===1?1:2,1:i===2?0:1}},
    {name:'Репозиторий api',values:{3:1}},
    {name:'Репозиторий web',values:{}}
  ])
  let scope=0,branch='feature',pending
  function layers(w,at){
    if(w===-1)return [common]
    return [...(at?[scopes[w][at]]:[]),scopes[w][0],common]
  }
  function summary(w){
    return [0,1].map(i=>`${operations[i]}: ${levels[resolvePolicy(layers(w,0),i,'feature').level].toLowerCase()}`).join(' · ')
  }
  function policies(w){
    const active=layers(w,scope)
    return `<h2>${w===-1?'Общие политики':`Права · ${spaces[w][0]}`}</h2>
      <p class="muted">Демо · изменения действуют до перезагрузки и не меняют права Jwu.</p>
      <div class="tools flex wrap">${w<0?'':`<select aria-label="Область" data-change="scope">${scopes[w].map((l,i)=>`<option value="${i}" ${i===scope?'selected':''}>${l.name}</option>`).join('')}</select>`}
      <select data-change="branch" aria-label="Ветка"><option value="feature">Рабочая ветка</option><option ${branch==='main'?'selected':''} value="main">main</option></select></div>
      ${box(operations.map((op,i)=>{
        const {source,level,locked}=resolvePolicy(active,i,branch)
        const label=locked?`${op}: защищено правилом main`:`Изменить: ${op}`
        const path=locked?'M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3 M12 15v2':'M15 5l4 4 M4 16L17 3a2 2 0 0 1 3 0l1 1a2 2 0 0 1 0 3L8 20l-5 1z'
        return `<div class="row policy"><span class="grow"><b>${op}</b><small>${source}</small></span>${pill(levels[level],colors[level])}
          <button data-click="editPolicy:${w}:${i}" title="${label}" aria-label="${label}" ${locked?'disabled':''}><svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="${path}"/></svg></button></div>`
      }).join(''))}
      <p class="muted">Приоритет примера: защита main → репозиторий → воркспейс → общие → по умолчанию.</p>
      ${w<0?'':`<a class="textlink" href="#access">Общие политики</a>`}`
  }
  function editPolicy(w,i){
    const active=layers(w,scope),target=active[0]
    const current=resolvePolicy(active,i,branch)
    if(current.locked)return
    const fallback=resolvePolicy(active.slice(1),i,branch)
    pending={target,i,active}
    approval.innerHTML=`<div class="flex space"><b>${operations[i]}</b><button data-click="close">×</button></div>
      <p>${target.name} · все ветки с учётом защиты main</p>
      ${sheet([['Сейчас',levels[current.level]],['Источник',current.source]])}
      <div class="tools"><label for="policyLevel">Правило для этой области</label><select id="policyLevel" data-change="policyPreview">
      <option value="-1">${fallback.source} · ${levels[fallback.level].toLowerCase()}</option>${levels.map((l,n)=>`<option value="${n}" ${n===target.values[i]?'selected':''}>${l}</option>`).join('')}</select></div>
      <div class="brief" aria-live="polite" id="policyPreview"></div>
      <button class="primary" data-click="savePolicy">Применить в демо</button>`
    preview()
    approval.showModal()
  }
  function preview(){
    const {active,i,target}=pending
    const level=Number(document.querySelector('#policyLevel').value)
    const next=level<0?resolvePolicy(active.slice(1),i,branch):{level,source:active[0].name}
    const unchanged=(target.values[i]??-1)===level
    const message=level<0
      ? `${unchanged?'Своё правило не задано.':'Своё правило будет удалено.'} Источник: ${next.source}. Если там изменится право, оно изменится и здесь.`
      : `Значение задано явно для области «${target.name}».`
    document.querySelector('#policyPreview').textContent=`${operations[i]}: ${levels[next.level].toLowerCase()}. ${message}`
    approval.querySelector('[data-click="savePolicy"]').disabled=unchanged
  }
  function savePolicy(){
    if(!pending)return
    const {target,i}=pending
    const level=Number(document.querySelector('#policyLevel').value)
    if(level===-1)delete target.values[i]
    else if(Object.hasOwn(levels,level))target.values[i]=level
    pending=null
    approval.close()
    render()
    notify('Политика изменена только в демо')
  }
  function settings(w){
    const p=layouts[w]
    return `<div class="flex space tools"><a href="${link('tasks')}" class="textlink">К доске</a>
      <button data-click="resetLayout">Сбросить вид</button></div>
      <label class="check"><input type="checkbox" data-change="density" ${p.dense?'checked':''}>Компактные карточки</label>
      <h2>Разделы и порядок</h2>${box(p.order.map((id,index)=>`<div class="row layout-row">
        <label class="grow check"><input type="checkbox" ${p.hidden.has(id)?'':'checked'} data-change="visibility:${id}">${queues[id][0]}</label>
        <button aria-label="Выше: ${queues[id][0]}" data-click="move:${index}:-1" ${index?'':'disabled'}>↑</button>
        <button aria-label="Ниже: ${queues[id][0]}" data-click="move:${index}:1" ${index===p.order.length-1?'disabled':''}>↓</button></div>`).join(''))}
      <p class="muted">Настройки относятся к ${spaces[w][0]} и сбрасываются при перезагрузке.</p><a class="textlink" href="${link('addons')}">Настроить аддоны</a>`
  }
  function filter(w){
    const choices={all:'Все',none:'Без работ',open:'С незавершёнными'}
    const current=layouts[w].filter
    return `<details class="switch work-filter"><summary aria-label="Фильтр по работам" title="Фильтр по работам"><span>${choices[current]}</span></summary><div class="panel">${Object.entries(choices).map(([id,t])=>
      `<button class="${current===id?'active':''}" data-click="jobFilter" data-filter="${id}">${t}${current===id?'<span class="end">✓</span>':''}</button>`).join('')}</div></details>`
  }
  function addons(w){
    return box([['ci','CI','1.3'],['ai','Нейроревью','1.1']].map(([id,n,v])=>
      row(n,`v${v} · ${preferences[w][id]?'отображается':'скрыто'}`)).join(''))
  }
  function depends(w,i,j){
    const refs=j?[[i,j-1]]:[]
    if(i===1&&j===3)refs.push([0,4])
    return refs.map(([p,k])=>({p,k,done:marks[w][p][k],label:`PLAN-${11+w*2+p}/${stepIds[k]}`}))
  }
  function state(w,i,j){
    if(marks[w][i][j])return ['Готово','green']
    if(depends(w,i,j).some(r=>!r.done))return ['Зависит','muted']
    if(j===2)return ['Ждёт решения','orange']
    return ['В работе','blue']
  }
  function step(w,i,j,id,name){
    const [label,color]=state(w,i,j)
    return `<div class="step ${color==='blue'?'now':''}"><input type="checkbox" aria-label="${id} · ${name}" ${marks[w][i][j]?'checked':''} data-change="step:${i}:${j}">
      <button class="step-info" data-click="stepInfo:${i}:${j}"><code>${id}</code><span class="grow">${name}</span><span class="${color}">${label}</span></button></div>`
  }
  function detail(i,j){
    const w=workspace(),refs=depends(w,i,j),[label,color]=state(w,i,j)
    const done=marks[w][i][j]
    approval.innerHTML=`<div class="flex space"><b>PLAN-${11+w*2+i} / ${stepIds[j]}</b><button data-click="close">×</button></div>
      <p>${descriptions[j]}</p>${sheet([['Статус',pill(label,color)],['Исполнитель',j===2?'Владелец':demo.people[(j+i)%4]],
      ['Зависимости',refs.map(r=>`<a href="${link('plan',r.p)}" data-click="close">${r.done?'✓':'○'} ${r.label}</a>`).join('<br>')||'Нет'],
      ['Работа',`<a href="${link('job',0)}">${job(0)}</a>`],
      ['Подтверждение',done&&j===0?'Сценарий описан в журнале':done&&j===1?'Тест пустой выборки · пройден':'Нет материалов']])}
      ${label==='Ждёт решения'?'<p class="brief">Нужно подтвердить: включать ли последний день периода целиком?</p>':''}
      <p class="muted">Отметка в демо не подтверждает выполнение в Jwu.</p>`
    approval.showModal()
  }
  function waiting(){
    const w=workspace()
    const rows=marks[w].flatMap((flags,i)=>flags.map((_,j)=>state(w,i,j)[0]==='Ждёт решения'?
      `<button class="row" data-click="stepInfo:${i}:${j}">PLAN-${11+w*2+i} / ${stepIds[j]} · ${descriptions[j]}</button>`:'')).join('')
    approval.innerHTML=`<div class="flex space"><b>Ждут решения владельца</b><button data-click="close">×</button></div><hr>${rows||'Нет ожидающих шагов'}`
    approval.showModal()
  }
  return {policies,summary,settings,filter,layouts,addons,step,depends,actions:{
    scope:el=>{scope=Number(el.value);render()},branch:el=>{branch=el.value;render()},
    editPolicy:(_,w,i)=>editPolicy(w,i),policyPreview:preview,savePolicy,
    density:el=>{layouts[workspace()].dense=el.checked},
    visibility:(el,id)=>{
      const p=layouts[workspace()]
      if(el.checked)p.hidden.delete(id)
      else p.hidden.add(id)
      if(!queues.some((q,n)=>!p.hidden.has(n)&&(workspace()!==2||q[2].some(i=>[3,4,9,5].includes(i))))){
        p.hidden.delete(id);el.checked=true;notify('Оставьте хотя бы один доступный раздел')
      }
    },
    resetLayout:()=>{layouts[workspace()]={order:queues.map((_,i)=>i),hidden:new Set(),dense:false,filter:'all'};render()},
    move:(_,n,delta)=>{const a=layouts[workspace()].order;a.splice(n+delta,0,a.splice(n,1)[0]);render()},
    jobFilter:el=>{layouts[workspace()].filter=el.dataset.filter;render()},
    stepInfo:(_,i,j)=>detail(i,j),waiting
  }}
}
