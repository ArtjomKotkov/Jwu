export function branchPair(i,key){
  const source=i===8?`fix/${key(0)}-legacy`:`feature/${key(i)}`
  return `<div class="branch-pair"><code>${source}</code> → <code>main</code></div>`
}

export function createReview({demo,workspace,key,external,prId,related,job,pill,backButton,link,buildColor,preferences}){
  const labels=['Обзор','Коммиты','Сборки']
  let id,tab=0,identity
  const task=()=>id===8?0:id

  function panel(){
    const i=task(),w=workspace(),prefs=preferences[w]
    const name=demo.spaces[w][8+i]
    if(tab===0)return `<section class="panel"><b>Описание</b><p>${name}. ${demo.queueNote(i)[1]}</p>
      <div class="flex wrap">Задача <a class="internal" href="${link('task',i)}">${key(i)}</a>${related(i).length?' · Работы':''}${related(i).map(j=>`<a class="internal" href="${link('job',j)}">${job(j)}</a>`).join('')}</div><hr>
      <div class="flex space">Анна ${pill('Approved','green')}</div><br>
      <div class="flex space">Игорь ${id===0||id===8?pill('Needs Work','red'):id===2||id===1?pill('Ожидается','muted'):pill('Approved','green')}</div>
      ${id===6?'<p class="red">Конфликт в двух файлах</p>':''}</section>`
    if(tab===1)return `<div class="panel compact">${['Добавлены тесты','Изменения: '+name].map((title,k)=>`<div class="row"><code>c1a${w}${id}b${2-k}</code><span class="grow">${title}<small>${demo.people[i%4]} · ${k?'13:20':'14:01'}</small></span></div>`).join('')}</div>`
    if(id===1)return '<p>Последний коммит ещё не собран.</p>'
    const builds=demo.builds(id).filter(b=>prefs.ci||b.ai&&prefs.ai)
    return `<div class="panel compact">${builds.map(b=>`<details class="fold"><summary><span class="${b.ai&&!prefs.ai?'muted':buildColor(b)}">${b.v?'×':'✓'} ${b.name}</span></summary>
      <div><small>${b.ai?'Аддон нейроревью':'Jenkins'} · лог</small><pre>${b.v?b.ai?'Не удалось завершить анализ':'Chromium · test_date_range\nОжидалось 24 записи, получено 23':'Проверка завершена успешно'}</pre></div></details>`).join('')||'<div class="row">Проверки скрыты в настройках аддонов.</div>'}</div>`
  }
  function content(){
    return `<nav class="pr-tabs">${labels.map((name,n)=>`<button class="${n===tab?'active':''}" data-click="prTab:${n}">${name}</button>`).join('')}</nav>${panel()}`
  }
  function page(i){
    const w=workspace(),next=`${w}/${i}`
    if(identity!==next){tab=0;identity=next}
    id=i
    const title=demo.spaces[w][8+task()]
    return `<section class="pr-page"><div class="flex wrap"><code>PR #${prId(id)}</code>
      ${id===5?pill('Merged','purple'):id===8?pill('Declined','red'):pill('Open','green')}
      <a class="end textlink" ${external(id,true)}>В Bitbucket</a></div>
      <h1 class="title-back">${backButton()}${title}</h1>
      <div class="flex wrap"><small>Автор: ${demo.people[task()%4]}</small><a class="internal" href="${link('task',task())}">${key(task())}</a><small>2 файла</small><span class="green">+4</span><span class="red">−1</span></div>
      <div id="review-panel">${content()}</div></section>`
  }
  return {page,actions:{prTab:(_,n)=>{
    tab=n
    document.querySelector('#review-panel').innerHTML=content()
  }}}
}
