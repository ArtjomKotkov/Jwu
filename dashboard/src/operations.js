const sizes = [[24,19,9,4],[11,8,5,2],[6,3,2,1]]
const names = ['Рабочая копия','Стенд','Кеш сборок','Временные файлы']
const ids = [0,2,5,6,7]
const key = (space,w,i) => `${space[0].slice(0,2).toUpperCase()}-${42+w*10-i}`
const time = () => new Date().toLocaleTimeString('ru',{hour:'2-digit',minute:'2-digit'})

export function inventory(spaces,job,taskId) {
  return spaces.flatMap((space,w)=>{
    const [copies,stands,cache,temp]=sizes[w]
    const items = ids.map((j,n)=>({
      w,j,type:0,name:`${space[3]}/work/${key(space,w,taskId(j))}-${job(j,w).slice(1)}`,
      size:Math.floor(copies/ids.length)+(n<copies%ids.length?1:0),
      status:['Есть изменения','Пауза','Завершена','Есть изменения','Не используется'][n],
      last:['14:31','14:25','Вчера','14:13','18 дней назад'][n],
      clean:false,
    }))
    return [...items,
      {w,j:0,type:1,name:`${space[0]} QA`,address:`http://127.0.0.1:${8100+w}`,size:stands,status:'Запущен',last:'14:31',clean:false},
      {w,j:5,type:2,name:'Старые сборки',size:cache,status:'Не используется',last:'12 дней назад',clean:true},
      {w,j:7,type:3,name:'Логи завершённых прогонов',size:temp,status:'Не используется',last:'18 дней назад',clean:true}]
  })
}

export function createOperations({demo,job,pill,box,row,sheet,render,approval,workspace:contextWorkspace}){
  const {spaces,taskId}=demo
  const assets=inventory(spaces,job,taskId)
  const history=spaces.map(([name],i)=>[demo.syncTimes[i],name,i===1?'SSH недоступен · индекс неполный':'Обновлены задачи и PR']).sort((a,b)=>b[0].localeCompare(a[0]))
  const feed=[
    ['14:31','red','Сборка упала','Atlas · Chromium · test_date_range','#job/0/0'],
    ['14:22','purple','Новое замечание','Atlas · PR #84 · граница периода','#task/0/0'],
    ['14:12','orange','Возврат QA','Orbit · повторный вход после выхода','#task/1/9'],
    ['14:06','green','Индекс API обновлён','Atlas · 1 240 файлов','#overview/0'],
  ]
  const seen=new Set(),selected=new Set()
  let resourceScope=-1,unused=false,onlyNew=false
  const $=s=>document.querySelector(s)
  const unread=()=>feed.filter(e=>!seen.has(e)).length
  function recordSync(w,stamp){
    const message=w===1?'Доска обновлена · SSH недоступен':'Синхронизация завершена'
    history.unshift([stamp,spaces[w][0],message])
    feed.unshift([stamp,w===1?'orange':'green',message,spaces[w][0],`#overview/${w}`])
  }
  function events(){
    return `<div class="flex wrap tools"><button data-click="unread">${onlyNew?'Показать все':`Новые · ${unread()}`}</button><button class="end" data-click="readAll">Отметить все прочитанными</button></div>`+
    box(feed.map((entry,i)=>{
      if(onlyNew&&seen.has(entry))return ''
      const [stamp,color,title,body,href]=entry
      return `<div class="row"><time>${stamp}</time><a class="grow" href="${href}"><b class="${color}">${title}</b><small>${body}</small></a>
        ${seen.has(entry)?'<small>Прочитано</small>':`<button data-click="seen:${i}">Прочитано ✓</button>`}</div>`
    }).join('')||'<p class="notice">Новых уведомлений нет.</p>')
  }
  const visible=r=>(resourceScope<0||resourceScope===r.w)&&(!unused||r.status==='Не используется')
  const picked=()=>assets.filter(r=>visible(r)&&r.clean&&selected.has(r))
  const sum=rows=>rows.reduce((n,r)=>n+r.size,0)
  function resources(){
    const list=assets.filter(visible)
    return `<div class="flex wrap tools"><select aria-label="Воркспейс ресурсов" data-change="resourceScope"><option value="-1">Все воркспейсы</option>
      ${spaces.map(([name],w)=>`<option value="${w}" ${resourceScope===w?'selected':''}>${name}</option>`).join('')}</select>
      <label class="check"><input type="checkbox" data-change="unused" ${unused?'checked':''}>Не используются</label></div>
      <div class="panel flex wrap space"><b>${sum(list)} ГБ · ${list.length} ресурсов</b><button id="cleanup" data-click="cleanup">Предпросмотр · ${sum(picked())} ГБ</button></div>
      ${names.map((name,type)=>{
        const group=list.filter(r=>r.type===type)
        if(!group.length)return ''
        return `<h2>${['Рабочие копии','Стенды','Кеш сборок','Временные файлы'][type]} <small>${sum(group)} ГБ</small></h2>`+box(group.map(r=>
          `<div class="row">${r.clean?`<input class="select-resource" type="checkbox" aria-label="${spaces[r.w][0]} · ${r.name}" data-change="selectResource:${assets.indexOf(r)}" ${selected.has(r)?'checked':''}>`:''}
          <span class="grow"><b>${r.name}</b> ${r.address?`<code>${r.address}</code>`:''}<small>${spaces[r.w][0]} · ${r.status} · ${r.last}</small></span>
          <a class="internal" href="#job/${r.w}/${r.j}">${job(r.j,r.w)}</a><b>${r.size} ГБ</b></div>`).join(''))
      }).join('')}<p class="muted">Для очистки доступны только неиспользуемые кеши и временные файлы. Копии и стенды защищены.</p>`
  }
  function cleanup(){
    const rows=picked()
    approval.innerHTML=`<div class="flex space"><b>Предпросмотр очистки</b><button data-click="close">×</button></div>
      ${rows.length?rows.map(r=>row(spaces[r.w][0],`${r.name} · ${r.size} ГБ`)).join(''):`<p>Выберите кеши или временные файлы.</p>`}
      <p class="brief">Можно освободить ${sum(rows)} ГБ. Демо · файлы не удаляются.</p>`
    approval.showModal()
  }
  function workAssets(w,j){
    if(j>=10)return ''
    const stand=assets.find(r=>r.w===w&&r.j===j&&r.type===1)
    const branch=`work/${key(spaces[w],w,taskId(j))}-${job(j,w).slice(1)}`
    return `<details class="panel fold"><summary>Ветка и изменения · ${j===0||j===6?'2 файла':'чисто'}</summary><div>${sheet([
      ['Ветка',`<code>${branch}</code> · база main`],
      ['Коммит',`<code>c1a0${w}b${j}</code> · ${j===7?'Тестовые данные':spaces[w][8+taskId(j)]}`],
      ['Изменения',j===0?'В индексе: api/query.ts<br>Без индекса: tests/range.ts<br>Новых файлов: 0':j===6?'Конфликт: api/query.ts и web/history.ts':'Незакоммиченных файлов нет'],
      ['Стенд',stand?`<a href="#resources">${stand.name} · порт ${8100+w}</a>`:'Нет привязки']
    ])}</div></details>
    <details class="panel fold"><summary>Артефакты и проверки</summary><div>
    <button data-click="artifact:${j}:0">Отчёт тестов</button> <button data-click="artifact:${j}:1">Лог</button>
    <button data-click="artifact:${j}:2">Снимок стенда</button></div></details>`
  }
  function artifact(j,kind){
    const fail=j===0||j===6
    approval.innerHTML=`<div class="flex space"><b>${job(j,contextWorkspace())} · демо</b><button data-click="close">×</button></div>`+
      [ `<h2>Тесты · Chromium</h2>${fail?'23 из 24 · test_date_range: последний день не попал в выдачу.':'24 из 24 · все проверки пройдены.'}`,
        `<pre>13:42  unit · 24 passed\n14:14  e2e · chromium\n14:31  ${fail?'FAIL test_date_range':'PASS'}</pre>`,
        `<p>Демонстрационный снимок интерфейса</p><div class="panel"><b>${spaces[contextWorkspace()][8+taskId(j)]}</b><div class="brief">01.12 — 31.12</div>Найдено записей: ${fail?23:24}</div>`][kind]
    approval.showModal()
  }
  const sources=[
    ['Jira','Подключено','14:31','Задачи и комментарии'],['Git','Подключено','14:29','PR и ветки'],
    ['SSH · Orbit','Нет доступа','12:14','Проверьте права профиля orbit-ci.'],['CI','Устарело','14:27','Ответ задерживается на 4 мин.'],
    ['Telegram','Подключено','14:31','Бот отвечает.'],['Индекс','Неполные данные','13:48','Orbit · недоступна папка web.'],
    ['Резервный SSH','Нет связи','Вчера','Узел не отвечает.'],['Studio · CI','Пусто','14:28','Сборок пока нет.']]
  function diagnostics(){
    return `<section class="panel">${sheet([['Jwu','4.0 · демо · доступно обновление 4.0.1'],['Шлюз','Mac mini · подключён · 18 мс'],['Демон','Работает · очередь пуста'],['Аддоны','CI 1.3 · Нейроревью 1.1']])}</section>
      <div class="flex tools">${pill('Демо','muted')}<button data-click="diagnose">Проверить связь</button></div>
      <h2>Источники <small class="end">Последний успех</small></h2>${box(sources.map(([name,state,stamp,details])=>
        `<div class="row"><span class="grow">${name}<small>${details}</small></span>${pill(state,state==='Подключено'?'green':state==='Пусто'?'muted':'orange')}<time>${stamp}</time></div>`).join(''))}
      <h2>История синхронизаций</h2>${box(history.map(([stamp,name,body])=>row(stamp,`${name} · ${body}`)).join(''))}
      <h2>Журнал ошибок</h2>${box(row('14:31','CI · превышено время ожидания')+row('13:48','Orbit · SSH: нет доступа к web'))}
      <h2><a class="textlink" href="#resources">Ресурсы и очистка</a></h2>`
  }
  return {unread,recordSync,events,resources,workAssets,diagnostics,actions:{
    seen:(_,i)=>{seen.add(feed[i]);render()},
    readAll:()=>{feed.forEach(e=>seen.add(e));render()},
    unread:()=>{onlyNew=!onlyNew;render()},
    resourceScope:el=>{resourceScope=Number(el.value);selected.clear();render()},
    unused:el=>{unused=el.checked;selected.clear();render()},
    selectResource:(el,i)=>{const r=assets[i];if(!r?.clean)return;el.checked?selected.add(r):selected.delete(r);$('#cleanup').textContent=`Предпросмотр · ${sum(picked())} ГБ`},
    cleanup,artifact:(_,j,kind)=>artifact(j,kind)
  }}
}
