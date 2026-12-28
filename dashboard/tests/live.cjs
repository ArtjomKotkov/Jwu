const {chromium, webkit} = require('playwright')
const {spawn} = require('node:child_process')
const {createInterface} = require('node:readline')
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')

async function check(engine, width, prototype) {
  const tls = process.env.JWU_TEST_TLS === '1'
  const root = fs.realpathSync(fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'jwu-ui-')))
  const child = spawn(process.env.PYTHON || 'python', ['-B','tests/live.py'], {env:{
    PATH:process.env.PATH, HOME:root, TMPDIR:root, XDG_DATA_HOME:root+'/data', XDG_CONFIG_HOME:root+'/cfg',
    PYTHONPATH:process.env.JWU_TEST_PACKAGES || path.resolve('../src'), JWU_TOOLSTATS:'0',
    JWU_TEST_TLS:tls ? '1' : '0',
  }, stdio:['ignore','pipe','inherit']})
  let browser
  try {
    const lines = createInterface({input:child.stdout})
    const [host, key] = JSON.parse((await lines[Symbol.asyncIterator]().next()).value)
    const origin = `${tls?'https':'http'}://${host}`
    const url = `${origin}/dashboard/`
    browser = await engine.launch(engine === chromium ? {channel:'chrome'} : {})
    const options = {viewport:{width,height:840}, isMobile:width<500, hasTouch:width<500, colorScheme:'light'}
    const page = await browser.newPage(tls ? {...options, ignoreHTTPSErrors:true,clientCertificates:[
      {origin,certPath:root+'/device.test.pem',keyPath:root+'/device.test.key'}
    ]} : options)
    const reference = await browser.newPage(options)
    await reference.route('**/*',r=>r.request().url().startsWith(prototype) ? r.continue() : r.abort())
    await reference.goto(prototype)
    await reference.waitForSelector('.ws')
    async function compare(hash, selectors) {
      await reference.goto(prototype+'#'+hash)
      await reference.waitForSelector(selectors.at(-1),{timeout:3000})
      const measure = (tab,selector) => tab.locator(selector).first().evaluate(node=>{
        const rect=node.getBoundingClientRect()
        return [rect.x,rect.y,rect.width,rect.height].map(Math.round)
      })
      for (const selector of selectors) {
        const original = await measure(reference,selector)
        const live = await measure(page,selector)
        assert.ok(original.every((n,i)=>Math.abs(n-live[i])<=1),
          `${width} ${hash} ${selector}: ${original} vs ${live}`)
      }
      console.log(width,hash,'prototype geometry OK:', selectors.join(', '))
    }
    page.setDefaultTimeout(4000)
    const errors = []
    let photoRequests=0
    let syncCalls=0
    page.on('pageerror',e => errors.push(e.message))
    page.on('response',r => {if (r.status() >= 400) errors.push(`${r.status()} ${r.url()}`)})
    await page.route('**/*', r => {
      if (r.request().url()===url+'api/sync') {
        syncCalls++
        return r.fulfill({json:{id:'sample',state:'running',failed:[]}})
      }
      if (r.request().url()===url+'api/view' && r.request().postDataJSON().page==='sync-status')
        return r.fulfill({json:{data:{id:'sample',state:'done',failed:[]}}})
      if (r.request().url() === url+'api/avatars') {
        photoRequests++
        assert.deepEqual(r.request().postDataJSON(),{ws:'work',payload:{task:'AB-1'}})
        const image='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='
        return r.fulfill({json:{people:{reporter:{name:'Анна',image},assignee:{name:'Михаил',image}}}})
      }
      return r.request().url().startsWith(url) ? r.continue() : r.abort()
    })
    await page.addInitScript(() => {
      window.opencode = {postMessage:msg => window.lastMessage = msg}
    })
    await page.goto(url)
    await page.getByLabel('Ключ').fill(key)
    await page.getByText('Открыть', {exact:true}).click()
    await page.waitForSelector('.ws')
    await compare('home',['.local','.local .sync','.inbox-icon svg','.local summary','.ws'])
    assert.doesNotMatch(await page.innerText('main'), /SECRET_WORKSPACE/)
    fs.mkdirSync('test-results', {recursive:true})
    async function visit(hash) {
      await page.evaluate(h => {
        if (location.hash === '#'+h) return
        return new Promise(resolve => {
          window.addEventListener('hashchange', () => resolve(), {once:true})
          location.hash = h
        })
      }, hash)
      await page.waitForFunction(h => location.hash === '#'+h && document.querySelector('main:not([aria-busy]) .local'), hash)
      const body = await page.innerText('main')
      assert.doesNotMatch(body, /SECRET_|Не удалось открыть/)
      assert.equal(await page.evaluate(() => document.body.scrollWidth > innerWidth), false, hash)
      return body
    }
    for (const p of ['overview','system','resources','inbox','policies','access','rules','config','addons','events','jobs','plans']) {
      await visit(`${p}/work/`)
      if (p === 'overview') {
        await page.locator('.index-panel > details > summary').click()
        assert.equal(await page.locator('.index-meter-mini i').count(),1)
        assert.equal(await page.locator('.index-actions button').count(),2)
        assert.equal(await page.evaluate(()=>document.body.scrollWidth>innerWidth),false)
        await page.locator('.local .sync').click()
        await page.waitForSelector('dialog .action-preview')
        assert.equal(await page.locator('dialog .panel').count(),0)
        await page.locator('dialog').getByText('Синхронизировать',{exact:true}).click()
        assert.equal(await page.locator('dialog[open]').count(),0)
        const busy=page.locator('.local .sync[aria-busy=true]')
        assert.equal(await busy.innerText(),'Синхронизация…')
        assert.ok(await busy.isDisabled())
        assert.ok(await busy.evaluate(n=>Math.abs(n.getBoundingClientRect().y+n.offsetHeight/2-
          n.parentNode.querySelector('h1').getBoundingClientRect().y-n.parentNode.querySelector('h1').offsetHeight/2)<3))
        assert.equal(await busy.evaluate(n=>getComputedStyle(n,'::before').animationName),'turn')
        await visit('jobs/work/')
        await busy.waitFor()
        await busy.waitFor({state:'hidden',timeout:6000})
        assert.equal(syncCalls,1)
        await page.waitForSelector('main:not([aria-busy]) #list')
      }
      if (p === 'jobs') {
        await compare('jobs/0',['.local','.workspace-title','.local summary','.tools input','.tools select'])
        assert.equal(await page.locator('.jobs-group[open]').count(),1)
        await page.getByText('Как назначить чат',{exact:true}).click()
        assert.equal(await page.locator('dialog input').inputValue(),'jwu -W work job transfer 1 --choose')
        await page.locator('dialog').getByText('Закрыть',{exact:true}).click()
      }
      if (p === 'addons') {
        assert.match(await page.innerText('main'),/Общие для всех воркспейсов/)
        assert.equal(await page.locator('#installed input').count(),0)
      }
      if (p === 'events') assert.match(await page.innerText('main'), /История поиска/)
    }
    await visit('inbox/work/')
    await page.getByText('Отклонить', {exact:true}).click()
    await page.locator('dialog button.red,dialog button.primary').click()
    await page.getByText('Нет ожидающих запросов').waitFor()
    await page.getByText('История · 2',{exact:true}).click()
    await page.locator('nav a.active').filter({hasText:'История · 2'}).waitFor()
    assert.match(await page.innerText('main'), /Отклонено/)
    await visit('policies/work/')
    await page.getByRole('button',{name:/Запретить:/}).first().click()
    await page.locator('dialog button.primary').click()
    await page.getByText('Политика изменена').waitFor()
    await page.waitForSelector('main:not([aria-busy]) .local')
    assert.match(await visit('job/work/1'), /Синтетический журнал/)
    assert.match(await visit('plan/work/PLAN-1'), /Релиз/)
    assert.match(await visit('pr/work/P%2Frepo%233'), /Поиск/)
    const title=page.locator('.pr-heading')
    assert.ok((await title.innerText()).length<=80)
    assert.ok(await title.locator('span').evaluate(n=>n.clientHeight <= parseFloat(getComputedStyle(n).lineHeight)*2+1))
    await title.click()
    assert.match(await page.innerText('dialog'), /AB-1 & AB-2: Поиск/)
    await page.locator('dialog').getByText('Закрыть',{exact:true}).click()
    await page.getByText('Сборки',{exact:true}).click()
    assert.equal(await page.locator('.pr-page .fold').count(),9)
    await page.locator('.pr-page .fold summary').nth(3).click()
    assert.match(await page.innerText('.pr-page .fold[open]'),/Сбой/)
    assert.match(await visit('task/work/AB-1'), /<img src=x>/)
    assert.equal(await page.locator('.issueDev .review-line .face').count(),2)
    assert.doesNotMatch(await page.innerText('.issueDev'),/Одобрено|Ожидается/)
    assert.match(await page.locator('.local .sync').getAttribute('title'),/Снимок: /)
    assert.doesNotMatch(await page.innerText('main'),/Снимок: /)
    assert.equal(photoRequests,0)
    await page.getByText('Загрузить аватары из Jira').click()
    await page.waitForSelector('.issueProps svg image')
    assert.equal(await page.locator('.issueProps svg image').count(),2)
    await visit('jobs/work/')
    await visit('task/work/AB-1')
    assert.equal(await page.locator('.issueProps svg image').count(),2)
    assert.equal(photoRequests,1)
    await page.locator('.issueProps .take').click()
    assert.ok(await page.locator('.action-preview strong').evaluate(n=>n.clientWidth > n.parentElement.clientWidth*.9))
    await page.locator('dialog').getByText('Закрыть',{exact:true}).click()
    assert.match(await visit('tasks/work/'), /Поиск/)
    assert.doesNotMatch(await page.innerText('main'), /needs work|SECRET_MESSAGE/i)
    await page.getByLabel('Денис: Нужны правки').first().click()
    assert.match(await page.innerText('dialog'), /Нужны правки/)
    await page.locator('dialog').getByText('Закрыть',{exact:true}).click()
    await compare('tasks/0',['.local','.inbox-icon svg','.local summary','.queueTools','.density-toggle'])
    async function checkFilters() {
      const filters=await page.locator('.queueTools summary').evaluateAll(nodes=>nodes.map(n=>{
        const css=getComputedStyle(n), arrow=getComputedStyle(n,'::after')
        const right=n.querySelector('span').getBoundingClientRect().right+parseFloat(css.columnGap)+parseFloat(arrow.width)
        return {line:getComputedStyle(n.parentElement).borderTopWidth, inset:n.getBoundingClientRect().right-right,
          padding:parseFloat(css.paddingRight)}
      }))
      assert.equal(filters.length,2)
      for (const f of filters) assert.ok(f.line==='0px' && f.inset>=f.padding-1,JSON.stringify(f))
      console.log(width,'filter arrow insets',filters.map(f=>Math.round(f.inset)))
    }
    await checkFilters()
    await page.locator('.section-filter summary').click()
    await page.locator('.section-filter button').nth(1).click()
    await checkFilters()
    await page.locator('.section-filter summary').click()
    await page.locator('.section-filter button').first().click()
    assert.equal(await page.locator('img').count(),0)
    async function checkTitles() {
      const sizes=await page.locator('.board-title').evaluateAll(nodes=>nodes.map(n=>({
        lines:Math.round(n.clientHeight/parseFloat(getComputedStyle(n).lineHeight)),
        below:n.getBoundingClientRect().top >= n.previousElementSibling.getBoundingClientRect().bottom,
      })))
      assert.ok(sizes.every(s=>s.below && s.lines<=2) && sizes.some(s=>s.lines===2))
    }
    await checkTitles()
    await page.screenshot({path:`test-results/live-${width}.png`,fullPage:true})
    await page.getByText('Вид',{exact:true}).click()
    await page.waitForSelector('.card-preview .card')
    assert.ok(await page.evaluate(()=>document.body.scrollWidth<=innerWidth))
    await page.getByLabel('Приоритет',{exact:true}).uncheck()
    assert.equal(await page.locator('.card-preview .priority').count(),0)
    await page.getByLabel('Приоритет',{exact:true}).check()
    await page.locator('.group-editor-open').click()
    await page.getByText('Добавить группу',{exact:true}).click()
    const extra=page.locator('.group-list details').last()
    await extra.getByLabel('Название группы').fill('Текущие PR')
    await extra.getByLabel('Источник').selectOption('prs')
    await extra.getByLabel('Статусы задач').fill('в работе')
    await extra.getByLabel('Префиксы ключей').fill('ab')
    await page.locator('.group-save').click()
    await page.locator('dialog[open]').waitFor({state:'hidden'})
    await page.locator('.layout-row').getByText('Текущие PR').waitFor()
    await page.getByText('К доске',{exact:true}).click()
    await page.locator('.lane h2').filter({hasText:'Текущие PR'}).waitFor()
    assert.equal(await page.locator('.lane .card').count(),2)
    assert.equal(await page.locator('.queueTools > small').textContent(),'1 из 1')
    await page.getByText('Вид',{exact:true}).click()
    await page.locator('.group-editor-open').click()
    await page.locator('.group-reset summary').click()
    await page.getByText('Сбросить группы',{exact:true}).click()
    await page.locator('dialog[open]').waitFor({state:'hidden'})
    await page.locator('.layout-row').getByText('Текущие PR').waitFor({state:'detached'})
    await page.getByLabel('Таблица').check()
    await page.getByText('К доске',{exact:true}).click()
    await page.waitForSelector('.board-table')
    assert.equal(await page.locator('.board-table tbody tr').count(), 1)
    assert.match(await page.innerText('.board-table tbody'), /AB-1/)
    await page.getByText('Вид',{exact:true}).click()
    await page.getByLabel('Таблица').uncheck()
    await page.getByText('К доске',{exact:true}).click()
    await page.getByLabel('Компактный вид').click()
    await checkTitles()
    await page.getByText('Взять в работу', {exact:true}).first().click()
    await page.getByText('Создать работу', {exact:true}).click()
    await page.getByText('Перейти в чат', {exact:true}).click()
    assert.deepEqual(await page.evaluate(() => window.lastMessage), {type:'jwu.openSession',sessionId:'ses_demo'})
    assert.deepEqual(errors, [])
    console.log(engine.name(), width, tls?'mTLS live passed':'live passed')
  } catch (err) {
    if (browser) console.error((await browser.contexts()[0]?.pages()[0]?.locator('main').allInnerTexts())?.[0]?.slice(0,400))
    throw err
  } finally {
    child.kill()
    await browser?.close()
  }
}
async function run() {
  const {preview} = await import('../scripts/preview.js')
  const {server,url} = await preview()
  try {
    const results = await Promise.allSettled([[chromium,1280],[chromium,580],[webkit,390]].map(args => check(...args,url)))
    for (const result of results) if (result.status === 'rejected') {
      console.error(result.reason)
      process.exitCode = 1
    }
  } finally { server.close() }
}
run().catch(err=>{console.error(err);process.exitCode=1})
