const assert = require('node:assert/strict')
const html = require('../dist/opencode/panel.js')

// Run the built panel through its regular host messages with a synthetic server.
module.exports = async function checkInbox(browser, width) {
  const page = await browser.newPage({viewport:{width,height:540}})
  page.setDefaultTimeout(4500)
  const errors = []
  page.on('pageerror',e=>errors.push(e.message))
  await page.clock.install()
  await page.evaluate(()=>{
    const send = detail => queueMicrotask(()=>dispatchEvent(new CustomEvent('opencode:message',{detail})))
    const spaces = [{slug:'a',name:'Atlas',unread:2},{slug:'b',name:'Bravo',unread:4}]
    window.calls = []
    window.writes = []
    window.channels = ['cli']
    window.policyWrites = []
    window.version = 1
    window.rows = spaces.map(({slug:ws,name:workspaceName})=>({
      ws,workspaceName,kind:'git',id:1,job:8,title:`Запрос ${ws}`,status:'pending',snapshot:`ticket-${ws}`,
      server:`git.${ws}.test`,where:ws==='a'?'main':'job',remote:'same/project',
      created:'2026-11-01',until:'2030-01-01',binding:'HEAD',
    }))
    window.rows.push({...rows[0],id:2,title:'Старый запрос',status:'denied',snapshot:null})
    window.opencode = {postMessage(m) {
      if (m.type==='jwu.ready') send({type:'jwu.context',directory:'/demo'})
      if (m.type!=='jwu.request') return
      const body = JSON.parse(m.body)
      const {page,ws,payload} = body
      const respond = (value,status=200)=>send({type:'jwu.response',id:m.id,status,body:JSON.stringify(value)})
      if (m.action==='policy') {
        policyWrites.push(body)
        if (window.hold==='policy') {
          window.finishPolicy = ()=>respond({ok:true,channels:payload.after})
          return
        }
        if (window.rejectPolicy) return respond({},409)
        window.channels = payload.after
        if (window.destination) {
          destination.target = payload.telegramTarget
          destination.state = destination.target ? 'ready' : 'off'
        }
        return respond({ok:true,channels})
      }
      if (m.action==='decide') {
        writes.push(body)
        rows.find(r=>r.ws===ws && r.id===payload.id).status = 'denied'
        version++
        return respond({status:'denied'})
      }
      calls.push(body)
      const global = page==='inbox-all' || page==='inbox-status'
      if (global && (window.legacy || window.failure===page)) return respond({},503)
      const scope = spaces.map(s=>({...s,failed:[],pending:rows.filter(r=>r.ws===s.slug && r.status==='pending').length}))
      const pending = scope.reduce((n,s)=>n+s.pending,0)
      const data = page==='inbox-status' ? {version:String(version),pending} :
        page==='inbox-all' ? {version:String(version),requests:rows,spaces:scope} :
        page==='inbox' ? {requests:rows.filter(r=>r.ws===ws).map(({ws,workspaceName,...rest})=>rest)} :
        page==='policies' ? {editor:'other',channelEditor:window.editor,channels,telegram:window.destination,
          ssh:[],repos:[],rules:[],operations:[]} :
        page==='events' ? {events:[]} : page==='jobs' ? {jobs:[]} :
        {spaces:scope,total:100,free:75,database:1}
      const reply = ()=>respond({data,writable:!window.readOnly})
      if (window.hold===page) window.release = reply
      else reply()
    }}
  })
  await page.setContent(html)
  const icon = page.locator('.inbox-icon')
  const tick = ()=>page.clock.fastForward(7100)
  const count = async n=>assert.equal(await icon.getAttribute('aria-label'),`Согласования: ${n}`)
  const cards = page.locator('.request')
  const bravo = cards.filter({hasText:'Запрос b'})
  const close = ()=>page.locator('dialog .end').click()
  const submit = page.locator('dialog .primary')
  const context = ()=>page.evaluate(()=>dispatchEvent(new CustomEvent('opencode:message',
    {detail:{type:'jwu.navigate',page:'jobs',ws:'a'}})))
  await count(2)
  await icon.click()
  await bravo.waitFor()
  assert.match(await bravo.innerText(), /Bravo · b/)
  assert.equal(await bravo.locator('a[href="#job/b/8"]').count(),1)
  assert.equal(await page.evaluate(()=>document.body.scrollWidth>innerWidth),false)
  await page.getByText(/^История · 1$/).click()
  await page.getByText('Старый запрос').waitFor()
  await page.locator('nav').getByText('Уведомления').click()
  await page.locator('dialog a[href="#events/b/"]').click()
  await page.getByText('Уведомления только для Bravo · b').waitFor()
  await context()
  await page.locator('#list').waitFor()
  await count(2)
  await page.evaluate(()=>{
    calls.length=0
    rows.push({...rows[1],id:3,title:'Новый',snapshot:null})
    version++
  })
  await tick()
  await count(3)
  assert.deepEqual(await page.evaluate(()=>calls),[{page:'inbox-status'}])
  await icon.click()
  await page.getByText('Новый',{exact:true}).waitFor()
  assert.equal(await page.locator('nav a[href="#events/a/"]').count(),1)
  assert.equal(await cards.filter({hasText:'Новый'}).locator('button').count(),0)
  await bravo.locator('summary').click()
  assert.match(await bravo.locator('details').innerText(),/Сервер Git\s+git\.b\.test[\s\S]*Копия\s+Рабочая копия/)
  assert.match(await cards.first().locator('details').textContent(),/git\.a\.test[\s\S]*Основная папка/)
  await bravo.getByText('Разрешить').click()
  const y = await page.evaluate(()=>scrollY)
  assert.match(await page.innerText('dialog'),/Bravo · b/)
  assert.match(await page.innerText('dialog'),/Сервер Git\s+git\.b\.test[\s\S]*Копия\s+Рабочая копия/)
  await page.evaluate(()=>{calls.length=0})
  await tick()
  assert.deepEqual(await page.evaluate(()=>calls),[{page:'inbox-status'}])
  await page.evaluate(()=>{rows.push({...rows[0],id:4,title:'Ещё запрос'}); version++})
  await tick()
  await count(4)
  assert.equal(await cards.count(),4)
  assert.equal(await bravo.locator('details[open]').count(),1)
  assert.equal(await page.evaluate(()=>scrollY),y)
  assert.ok(await submit.isEnabled())
  await page.evaluate(()=>{rows[1].binding='Без привязки к HEAD';version++})
  await tick()
  assert.ok(await submit.isDisabled())
  await close()
  await bravo.getByText('Отклонить').click()
  await page.evaluate(()=>{rows[1].snapshot='changed';version++})
  await submit.click()
  await page.locator('dialog [role=alert]').waitFor()
  assert.deepEqual(await page.evaluate(()=>writes),[])
  await close()
  await bravo.getByText('Отклонить').click()
  await submit.click()
  await bravo.waitFor({state:'detached'})
  await count(3)
  assert.deepEqual(await page.evaluate(()=>writes),[{ws:'b',payload:{kind:'git',id:1,snapshot:'changed',allow:false}}])
  await page.evaluate(()=>{window.failure='inbox-status'})
  await tick()
  assert.match(await icon.getAttribute('aria-label'),/3.*Не удалось/)
  assert.ok(await cards.first().locator('button.primary').isDisabled())
  await page.evaluate(()=>{window.failure='inbox-all'; version++})
  await tick()
  assert.equal(await cards.count(),3)
  await page.evaluate(()=>{window.failure='';window.readOnly=true;version++})
  await tick()
  await count(3)
  assert.equal(await cards.locator('button').count(),0)
  assert.ok(await page.evaluate(()=>calls.filter(c=>c.page.startsWith('inbox-')).every(c=>!('ws' in c))))
  await page.evaluate(()=>{window.hold='inbox-status'})
  await tick()
  await page.evaluate(()=>{window.hold='';window.legacy=true;window.readOnly=false;rows[0].status='denied'})
  await context()
  await page.locator('#list').waitFor()
  await page.evaluate(()=>release())
  await count(2)
  await icon.click()
  await page.getByText(/Общая очередь недоступна/).waitFor()
  await page.getByText('Сменить воркспейс').click()
  await page.locator('dialog a[href="#inbox/b/"]').click()
  await page.locator('.inbox-scope').getByText(/только для b/).waitFor()
  await page.locator('nav').getByText(/История/).click()
  await bravo.waitFor()
  await bravo.getByText('Политики Git · b').click()
  const panel = page.locator('.git-channels')
  await panel.getByText('jwu -W b git channels',{exact:true}).waitFor()
  assert.deepEqual(await panel.locator('code').allTextContents(),['jwu -W b git channels',
    'jwu -W b git channels --set cli,dashboard','jwu -W b git channels --add telegram'])
  assert.equal(await panel.locator('input:disabled').count(),3)
  assert.equal(await panel.locator('button').count(),0)
  await page.evaluate(()=>{window.legacy=false;window.editor='channels-v1'})
  await icon.click()
  await cards.getByText('Политики Git · b').first().click()
  const cli = panel.getByLabel('Терминал')
  const dashboard = panel.getByLabel('Dashboard')
  const telegram = panel.getByLabel('Telegram')
  const preview = panel.getByText('Изменить каналы')
  assert.ok(await cli.isChecked())
  assert.ok(await preview.isDisabled())
  await telegram.check()
  await cli.uncheck()
  assert.ok(await preview.isDisabled())
  assert.ok(await panel.getByText(/хотя бы один локальный/).isVisible())
  await dashboard.check()
  await preview.click()
  assert.match(await page.innerText('dialog'),/Bravo · b[\s\S]*Терминал[\s\S]*Dashboard, Telegram[\s\S]*клиенты и плагины[\s\S]*не одобряет/)
  await close()
  assert.deepEqual(await page.evaluate(()=>policyWrites),[])
  await preview.click()
  await submit.click()
  await page.getByText('Каналы Git · b: Dashboard, Telegram').waitFor()
  await panel.locator('input[value=dashboard]:enabled:checked').waitFor()
  assert.deepEqual(await page.evaluate(()=>policyWrites),
    [{ws:'b',payload:{target:'channels',before:['cli'],after:['dashboard','telegram'],snapshot:'channels-v1'}}])
  await page.evaluate(()=>{window.rejectPolicy=true;window.channels=['cli']})
  await cli.check()
  await preview.click()
  await submit.click()
  await page.getByText(/Изменение каналов не подтверждено/).waitFor()
  await panel.locator('input[value=cli]:enabled:checked').waitFor()
  assert.ok(await cli.isChecked())
  assert.ok(!await dashboard.isChecked())
  assert.ok(await preview.isDisabled())
  assert.equal(await page.evaluate(()=>policyWrites.length),2)
  assert.equal(await page.evaluate(()=>document.body.scrollWidth>innerWidth),false)
  await page.evaluate(()=>{window.hold='policy'})
  await dashboard.check()
  await preview.click()
  await submit.click()
  assert.ok(await submit.isDisabled())
  await page.evaluate(()=>dispatchEvent(new CustomEvent('opencode:message',
    {detail:{type:'jwu.navigate',page:'policies',ws:'a'}})))
  await page.getByText('Права · Atlas').waitFor()
  await telegram.check()
  await preview.click()
  await page.evaluate(()=>finishPolicy())
  assert.match(await page.innerText('dialog'),/Atlas · a/)
  assert.deepEqual(await page.evaluate(()=>policyWrites.map(p=>p.ws)),['b','b','b'])
  await close()
  await page.evaluate(()=>{
    window.hold=''
    window.rejectPolicy=false
    window.destination={state:'off',target:'',options:[
      {slug:'home',label:'Личный · home · бот 1234567890 · чат 1234567891'},
      {slug:'other',label:'Второй · other · бот 1234567892 · чат 1234567893'},
    ]}
    dispatchEvent(new CustomEvent('opencode:message',{detail:{type:'jwu.navigate',page:'policies',ws:'b'}}))
  })
  await page.getByText('Права · Bravo').waitFor()
  const picker = panel.locator('summary[aria-label="Личный бот и получатель"]')
  assert.ok(await picker.isHidden())
  await telegram.check()
  assert.equal(await picker.textContent(),'Выберите получателя')
  assert.ok(await preview.isDisabled())
  await picker.click()
  const other = panel.getByRole('button',{name:/Второй · other/})
  await other.waitFor()
  await other.click()
  assert.ok(await other.isHidden())
  assert.match(await picker.textContent(),/Второй · other/)
  assert.equal(await page.evaluate(()=>document.body.scrollWidth>innerWidth),false)
  await preview.click()
  assert.match(await page.innerText('dialog'),/Будущие Git-запросы[\s\S]*Второй · other · бот 1234567892 · чат 1234567893/)
  await submit.click()
  await panel.locator('input[value=telegram]:enabled:checked').waitFor()
  assert.match(await picker.textContent(),/Второй · other/)
  assert.ok(await preview.isDisabled())
  await picker.click()
  await panel.getByRole('button',{name:/Личный · home/}).click()
  await preview.click()
  assert.match(await page.innerText('dialog'),/Второй · other[\s\S]*Личный · home[\s\S]*кнопки[\s\S]*недействительными/)
  await submit.click()
  await panel.locator('input[value=telegram]:enabled:checked').waitFor()
  assert.match(await picker.textContent(),/Личный · home/)
  const both = ['cli','telegram']
  assert.deepEqual(await page.evaluate(()=>policyWrites.slice(3)),[
    {ws:'b',payload:{target:'channels',before:['cli'],after:both,snapshot:'channels-v1',telegramTarget:'other'}},
    {ws:'b',payload:{target:'channels',before:both,after:both,snapshot:'channels-v1',telegramTarget:'home'}},
  ])
  assert.deepEqual(errors,[])
  await page.close()
  console.log(width,'inbox: global count, live queue, scoped decisions, stale dialogs, history, legacy mode and channel policy OK')
}
