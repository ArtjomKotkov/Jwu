const {chromium,webkit}=require('playwright')
const assert=require('node:assert/strict')
const html=require('../dist/opencode/panel.js')

async function checkWorkspaceSync(browser,engine) {
  const page=await browser.newPage({viewport:{width:572,height:900}})
  page.setDefaultTimeout(8000)
  await page.evaluate(()=>{
    const send=detail=>queueMicrotask(()=>dispatchEvent(new CustomEvent('opencode:message',{detail})))
    const names=['Проект','Atlas','API','Bravo','Demo','Sandbox']
    const success=new Date().toISOString()
    window.running=true
    window.opencode={postMessage(m){
      if(m.type==='jwu.ready') send({type:'jwu.context',directory:'/demo'})
      if(m.type!=='jwu.request')return
      const {page}=JSON.parse(m.body)
      const job={id:'pass',state:window.running?'running':'done',failed:[]}
      const data=page==='sync-status'?job:{spaces:names.map((name,i)=>({
        name,slug:i===0?'work':name.toLowerCase(),providerKey:i===0?'jira':i===5?'local':'github',
        success,failed:i===3?['configuration']:[],syncable:i!==5,pending:0,syncJob:i!==5?job:{state:'idle'},
      })),total:100,free:70,database:1}
      send({type:'jwu.response',id:m.id,status:200,body:JSON.stringify({data,writable:true})})
    }}
  })
  await page.setContent(html)
  const busy=page.locator('.ws .sync[aria-busy=true]')
  await busy.last().waitFor()
  assert.equal(await busy.count(),5)
  const measure=async width=>{
    await page.setViewportSize({width,height:900})
    return page.locator('.ws .panel').evaluateAll(cards=>cards.map(card=>{
      const title=card.querySelector('h3'), detail=card.querySelector('small'), button=card.querySelector('button')
      const range=document.createRange()
      range.selectNodeContents(title.lastChild)
      return [card.offsetHeight,title.offsetWidth,button.offsetWidth,range.getClientRects().length,
        Math.round(detail.getBoundingClientRect().height),card.scrollWidth-card.clientWidth]
    }))
  }
  const widths=[572,540,580,640,641,790,1280,539,390,320]
  const during=[]
  for(const width of widths){
    const sizes=await measure(width)
    assert.equal(sizes.length,6)
    assert(sizes.every(([h,w,b,lines,detail,overflow])=>h<100 && w>=90 && b>=30 && lines===1 && detail<40 && overflow<=1),
      `${engine.name()} ${width}px: ${JSON.stringify(sizes)}`)
    during.push(sizes)
  }
  await page.evaluate(()=>{window.running=false})
  await busy.first().waitFor({state:'detached'})
  await page.waitForSelector('main:not([aria-busy]) .ws')
  for(const [i,width] of widths.entries())assert.deepEqual(await measure(width),during[i],`${engine.name()} ${width}px: layout shifted`)
  await page.close()
  console.log(engine.name(),'six workspaces: five syncing, one local, stable at',widths.join(', '))
}

async function check(engine,width) {
  const browser=await engine.launch(engine===chromium?{channel:'chrome'}:{})
  try {
    await require('./inbox.cjs')(browser,width)
    await checkWorkspaceSync(browser,engine)
    const page=await browser.newPage({viewport:{width,height:840}})
    page.setDefaultTimeout(4000)
    const requests=[], errors=[]
    page.on('pageerror',e=>errors.push(e.message))
    await page.route('**/*',r=>{requests.push(r.request().url());return r.abort()})
    await page.evaluate(()=>{
      window.calls=[]
      window.opencode={postMessage(m){
        if(m.type==='jwu.ready')queueMicrotask(()=>window.dispatchEvent(new CustomEvent('opencode:message',
          {detail:{type:'jwu.context',theme:'light',directory:'/demo'}})))
        if(m.type!=='jwu.request')return
        if('key' in m)throw Error('unexpected credential')
        const {page}=JSON.parse(m.body)
        window.calls.push(page)
        const data=page==='tasks'?{cards:[]}:page==='jobs'?{jobs:[]}:page==='overview'?{name:'Atlas',slug:'demo',paths:[],servers:[]}:{spaces:[{name:'Atlas',slug:'demo',provider:'Jira',providerKey:'jira',syncable:true,success:'2026-12-27T00:06:00Z',failed:[],pending:0}],
          total:100,free:70,database:1}
        const send=()=>window.dispatchEvent(new CustomEvent('opencode:message',{detail:{
          type:'jwu.response',id:m.id,status:200,body:JSON.stringify({data,writable:false})
        }}))
        if(page==='overview') window.finishOverview=send
        else queueMicrotask(send)
      }}
    })
    await page.setContent(html)
    await page.waitForSelector('.ws')
    assert.equal(await page.locator('input[type=password]').count(),0)
    assert.ok(await page.locator('.ws .panel').evaluate(n=>n.scrollWidth<=n.clientWidth+1))
    await page.evaluate(()=>{
      window.originalDocument=document
      window.originalHome=document.querySelector('.ws')
    })
    await page.locator('.ws a').click()
    await page.waitForSelector('.throbber',{state:'visible'})
    const busy=await page.evaluate(()=>{
      const rect=document.querySelector('.throbber').getBoundingClientRect()
      return {same:window.originalHome===document.querySelector('.ws'),centered:
        Math.abs(rect.x+rect.width/2-innerWidth/2)<1 && Math.abs(rect.y+rect.height/2-innerHeight/2)<1,
        background:getComputedStyle(document.documentElement).backgroundColor===getComputedStyle(document.body).backgroundColor,
        height:document.body.offsetHeight>=innerHeight}
    })
    assert.deepEqual(busy,{same:true,centered:true,background:true,height:true})
    await page.evaluate(()=>window.finishOverview())
    await page.waitForSelector('#loading',{state:'hidden'})
    await page.evaluate(()=>{
      window.flashes=0
      new MutationObserver(()=>{if(!document.querySelector('#loading').hidden)window.flashes++})
        .observe(document.querySelector('#loading'),{attributes:true})
    })
    await page.locator('.local summary').click()
    await page.getByText('Работы',{exact:true}).click()
    await page.waitForSelector('#list')
    assert.equal(page.url(),'about:blank')
    assert.ok(await page.evaluate(()=>window.originalDocument===document && window.flashes===0))
    console.log(engine.name(),width,'same document, previous content retained, spinner centered, full background, fast transition without spinner')
    assert.deepEqual(await page.evaluate(()=>window.calls),['home','overview','tasks','jobs'])
    await page.locator('.local summary').click()
    await page.waitForFunction(()=>window.calls.length===5)
    await page.getByText('Доска',{exact:true}).click()
    await page.waitForSelector('.empty-board')
    assert.equal(await page.locator('.queueTools').count(),0)
    assert.deepEqual(await page.evaluate(()=>window.calls),['home','overview','tasks','jobs','tasks'])
    assert.deepEqual(requests,[])
    assert.deepEqual(errors,[])
    const admin=await browser.newPage({viewport:{width,height:650}})
    admin.setDefaultTimeout(5000)
    await admin.evaluate(()=>{
      window.notes=''
      window.cleanups=[]
      window.opencode={postMessage(m){
        const send=detail=>queueMicrotask(()=>dispatchEvent(new CustomEvent('opencode:message',{detail})))
        if(m.type==='jwu.ready')send({type:'jwu.context',directory:'/demo'})
        if(m.type==='jwu.role')send({type:'jwu.roleResult',seq:m.seq,chats:[{id:'ses_demo',title:'Очистка тест',directory:'/demo'}]})
        if(m.type!=='jwu.request')return
        const {page,payload}=JSON.parse(m.body)
        const data={spaces:[{slug:'demo',name:'Demo',failed:[],providerKey:'jira'}],total:100,free:page==='disk-refresh'?65:70,database:1,
          cleanupInstructions:window.notes,role:{id:'ses_demo',version:'v1'}}
        if(m.action==='request-cleanup'){
          window.cleanups.push(payload)
          return send({type:'jwu.response',id:m.id,status:200,body:'{"sent":true}'})
        }
        if(m.action==='chat-role' && payload.role==='cleanup' && payload.previous===window.notes)
          window.notes=payload.instructions
        send({type:'jwu.response',id:m.id,status:200,body:JSON.stringify(m.action==='chat-role'?
          {instructions:window.notes}:{data,writable:true})})
      }}
    })
    await admin.setContent(html)
    await admin.getByText('Запросить очистку',{exact:true}).click()
    assert.match(await admin.innerText('dialog'),/Очистка тест/)
    await admin.getByText('Закрыть',{exact:true}).click()
    assert.equal(await admin.evaluate(()=>window.cleanups.length),0)
    await admin.locator('.cleanup-request').click()
    await admin.getByText('Отправить запрос',{exact:true}).click()
    await admin.waitForSelector('dialog[open]',{state:'hidden'})
    assert.deepEqual(await admin.evaluate(()=>window.cleanups),[{id:'ses_demo',version:'v1',directory:'/demo',confirmed:true}])
    await admin.locator('.drive-refresh').click()
    await admin.locator('.drive-refresh[aria-busy=false]').waitFor()
    assert.match(await admin.innerText('.drive>details>summary'),/35%/)
    await admin.locator('.cleanup-notes summary').click()
    assert.match(await admin.innerText('.cleanup-notes'),/Инструкций пока нет/)
    await admin.getByText('Изменить инструкции').click()
    await admin.locator('.cleanup-editor').fill('Сохранить <b>архив</b>')
    await admin.getByText('Сохранить',{exact:true}).click()
    await admin.waitForSelector('dialog[open]',{state:'hidden'})
    assert.match(await admin.innerText('.cleanup-notes'),/<b>архив<\/b>/)
    assert.equal(await admin.locator('.cleanup-notes b').count(),0)
    console.log(engine.name(),width,'disk refresh and cleanup notes OK')
    const restored=await browser.newPage({viewport:{width,height:700}})
    await restored.evaluate(()=>{
      window.calls=[]
      const send=detail=>queueMicrotask(()=>dispatchEvent(new CustomEvent('opencode:message',{detail})))
      window.opencode={postMessage(m){
        if(m.type==='jwu.ready')send({type:'jwu.context',directory:'/demo',position:{route:'#tasks/demo/',x:0,y:250}})
        if(m.type==='jwu.position')window.position=m
        if(m.action==='launch-models')return send({type:'jwu.response',id:m.id,status:200,body:JSON.stringify({models:[{providerID:'mock',id:'small',name:'Small',variants:['low','medium','high']},{providerID:'other',id:'large',name:'Large'}]})})
        if(m.type!=='jwu.request')return
        if(m.action==='launch'){
          window.lastLaunch=JSON.parse(m.body).payload
          window.launchCount=(window.launchCount||0)+1
          window.finishLaunch=started=>send({type:'jwu.response',id:m.id,status:200,body:JSON.stringify({started})})
          return
        }
        const {page}=JSON.parse(m.body)
        window.calls.push(page)
        const data=page==='home'?{context:'demo',spaces:[{name:'Demo',slug:'demo',providerKey:'jira',syncable:true,failed:[],pending:0}]}:
          {launchPaths:['/demo/work','/demo/work/catalog-api'],launchRepos:{'P/catalog-api#5':['/demo/work/catalog-api']},cards:Array.from({length:20},(_,i)=>({
            task:`AB-${i}`,key:`AB-${i}`,title:'Example',section:'Tasks',prs:[],jobs:[],
            preview:{task:`AB-${i}`,key:'P/catalog-api#5',title:'Example',prs:['P/catalog-api#5']}
          }))}
        if(page==='tasks') for(let i=1;i<=3;i++) {
          const key=`P/catalog#${i}`
          data.cards.push({key,task:'',title:'Review',section:'Мои ревью',group:'review',prs:[],jobs:[],
            preview:i===3 ? null : {key,task:'',group:'review',workspace:'demo',prs:[key]}})
        }
        send({type:'jwu.response',id:m.id,status:200,body:JSON.stringify({data,writable:true})})
      }}
    })
    await restored.setContent(html)
    await restored.waitForSelector('.board')
    assert.deepEqual(await restored.evaluate(()=>window.calls),['home','tasks'])
    assert.equal(await restored.evaluate(()=>window.scrollY),250)
    await restored.locator('.take').first().click()
    assert.equal(await restored.innerText('.launch-directory'),'/demo/work/catalog-api')
    await restored.locator('.launch-directory').click()
    await restored.locator('.folder-toggle').click()
    assert.equal(await restored.locator('.launch-option').last().isVisible(),false)
    await restored.locator('.launch-option').first().click()
    assert.equal(await restored.innerText('.launch-directory'),'/demo/work')
    assert.equal(await restored.locator('.launch-option').first().getAttribute('aria-pressed'),'true')
    assert.equal(await restored.locator('dialog .take').isEnabled(),false)
    await restored.locator('.launch-model').click()
    await restored.getByPlaceholder('Поиск моделей').fill('sma')
    assert.equal(await restored.locator('.model-choice').count(),1)
    await restored.locator('.model-star').click()
    await restored.getByPlaceholder('Поиск моделей').press('Enter')
    await restored.getByText('High',{exact:true}).click()
    assert.equal(await restored.locator('.model-modes [aria-pressed=true]').innerText(),'High')
    await restored.locator('.launch-model').click()
    assert.equal(await restored.locator('.model-list small').first().innerText(),'Избранное')
    assert.equal(await restored.getByText('Недавние',{exact:true}).isVisible(),true)
    assert(await restored.locator('dialog .take').evaluate(n=>n.getBoundingClientRect().bottom<=innerHeight))
    assert.equal(await restored.locator('dialog .take').isEnabled(),true)
    assert.deepEqual(await restored.evaluate(()=>window.calls),['home','tasks'])
    await restored.locator('dialog .take').click()
    assert.equal(await restored.locator('dialog').isVisible(),false)
    assert.match(await restored.innerText('#toast'),/AB-0.*Передаю задачу воркеру/)
    await restored.evaluate(()=>window.finishLaunch(true))
    await restored.getByText('Задача передана воркеру',{exact:false}).first().waitFor()
    assert.match(await restored.innerText('#toast'),/AB-0.*проверит карточку/)
    assert(await restored.locator('#toast').evaluate(n=>{
      const r=n.getBoundingClientRect()
      return r.left>=0 && Math.abs(innerWidth-r.right-16)<2 && Math.abs(innerHeight-r.bottom-18)<2
    }))
    assert(await restored.locator('.board').isVisible())
    assert.deepEqual(await restored.evaluate(()=>window.calls),['home','tasks'])
    assert.equal(await restored.evaluate(()=>window.launchCount),1)
    console.log(engine.name(),width,'mock handoff and receipt; board retained')
    await restored.locator('.review-batch').click({timeout:4500})
    assert.match(await restored.innerText('dialog'),/P\/catalog#1[\s\S]*P\/catalog#2/)
    assert.doesNotMatch(await restored.innerText('dialog'),/catalog#3|Создать без запуска/)
    assert.equal(await restored.innerText('.launch-directory'),'Выберите папку')
    await restored.locator('.launch-option').first().click()
    await restored.locator('.launch-model').click()
    await restored.locator('.model-choice').first().click()
    await restored.getByText('High',{exact:true}).click()
    await restored.getByText('Запустить ревью',{exact:true}).click()
    assert.deepEqual(await restored.evaluate(()=>window.lastLaunch.preview.reviews.map(r=>r.key)),['P/catalog#1','P/catalog#2'])
    assert.equal(await restored.evaluate(()=>window.launchCount),2)
    await restored.evaluate(()=>window.finishLaunch(true))
    await restored.getByText(/Поручение передано одному воркеру/).waitFor({timeout:4000})
    console.log(engine.name(),width,'one launch for two free reviews')
    const editor=await browser.newPage({viewport:{width,height:780}})
    editor.setDefaultTimeout(4000)
    await editor.evaluate(()=>{
      window.writes=[]
      const send=detail=>queueMicrotask(()=>dispatchEvent(new CustomEvent('opencode:message',{detail})))
      window.opencode={postMessage(m){
        if(m.type==='jwu.ready')send({type:'jwu.context',directory:'/demo',position:{route:'#policies/demo/',x:0,y:0}})
        if(m.type!=='jwu.request')return
        const {page,payload,item}=JSON.parse(m.body)
        if(page==='policies' && item) window.policySearch=JSON.parse(item)
        if(m.action==='policy')window.writes.push(payload)
        const data=page==='home'?{spaces:[{name:'Demo',slug:'demo',failed:[],pending:0}]}:{
          editor:'snapshot',guard:true,channels:['cli'],ssh:[],repos:[{remote:'p/r',ops:{tag:'ask'}}],
          rules:[{scope:'demo',name:'Protected',branch:'main',key:'*',where:'any',enabled:true,ops:{push:'deny'}}],
          operations:[{op:'commit',title:'коммит',level:window.writes.at(-1)?.after || 'deny'}]}
        send({type:'jwu.response',id:m.id,status:200,body:JSON.stringify({data,writable:true,ok:true})})
      }}
    })
    await editor.setContent(html)
    const where=editor.locator('.policy-search summary[aria-label="Расположение"]')
    await where.click()
    const mainOption=editor.getByRole('button',{name:'Основная папка',exact:true})
    await mainOption.waitFor()
    await editor.keyboard.press('Escape')
    assert.ok(await mainOption.isHidden())
    assert.equal(await where.textContent(),'Рабочая копия')
    await where.click()
    await mainOption.click()
    assert.equal(await where.textContent(),'Основная папка')
    await editor.getByLabel('Ветка',{exact:true}).fill('topic')
    await editor.getByRole('button',{name:'Проверить правила'}).click()
    await editor.waitForFunction(()=>window.policySearch?.where==='main' && window.policySearch.branch==='topic')
    assert.deepEqual(await editor.evaluate(()=>window.writes),[])
    await editor.getByRole('button',{name:'Изменить: коммит'}).click()
    const save=editor.getByRole('button',{name:'Сохранить',exact:true})
    assert(await save.isDisabled())
    await editor.locator('dialog summary[aria-label="Новый уровень"]').click()
    await editor.locator('dialog').getByRole('button',{name:'Допуск',exact:true}).click()
    assert.deepEqual(await editor.evaluate(()=>window.writes),[])
    await save.click()
    await editor.locator('.policy').first().getByText('Допуск',{exact:true}).waitFor()
    for(const op of ['tag','push']){
      await editor.getByRole('button',{name:`Изменить: ${op}`}).click()
      await editor.locator('dialog button.end').click()
    }
    assert.deepEqual(await editor.evaluate(()=>window.writes),[
      {target:'workspace',op:'commit',before:'deny',after:'grant',snapshot:'snapshot'}])
    console.log(engine.name(),width,'Git editor single save, cancel OK')
    console.log(engine.name(),width,'embedded UI: home, jobs, 0 HTTP requests')
  } finally {await browser.close()}
}
Promise.all([check(chromium,580),check(webkit,390)]).catch(e=>{console.error(e);process.exitCode=1})
