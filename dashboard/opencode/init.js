const plugin = require('@opencode/plugin')
const ui = require('@opencode/ui')

// The direct web endpoint is optional. RPC uses the server of the selected session.
const dashboard = ''
const rpcServer = 'routed'
const documentUrl = dashboard === 'http://127.0.0.1:80/dashboard/' ? 'http://127.0.0.1/dashboard/' : dashboard

function validAddress(value) {
  if (typeof value !== 'string' || value.length > 300 || /\s/.test(value)) return false
  const local = /^http:\/\/127\.0\.0\.1:([1-9]\d{0,4})\/dashboard\/$/.exec(value)
  if (local) return Number(local[1]) <= 65535
  const secure = /^https:\/\/([a-z0-9.-]+)(?::([1-9]\d{0,4}))?\/dashboard\/$/.exec(value)
  if (!secure || secure[1].length > 253 || Number(secure[2]) > 65535 || secure[2] === '443') return false
  const labels = secure[1].split('.')
  return labels.length > 1 && /^[a-z]+$/.test(labels[labels.length - 1]) &&
    labels.every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))
}

module.exports = plugin.defineWindow(ctx => {
  const embeds = ctx.GetService('Embeds')
  const sessions = ctx.GetService('Sessions')
  const theme = ctx.GetService('Theme')
  const tabs = ctx.GetService('Tabs')
  const changed = ctx.CreateSignal()
  const duration = ms => ms < 1000 ? `${ms} мс` : `${(ms/1000).toFixed(1)} с`
  let panel
  let failed = false
  const selected = new Map()
  const positions = new Map()
  let pendingFocus
  const routeKey = s => JSON.stringify([s.server,s.sessionId,s.directory])

  function matches(source) {
    const route = sessions.Routed()
    return !!route && route.id === source.sessionId && route.serverId === source.server &&
      route.directory === source.directory
  }

  function sourceOf(props) {
    const source = {sessionId:props.sessionId, directory:props.directory, server:sessions.Routed()?.serverId}
    if (!source.server || !source.sessionId || !matches(source) ||
        typeof source.directory !== 'string' || !source.directory.startsWith('/') ||
        /[\x00-\x1f\x7f]|\/(?:\.{1,2})?(?:\/|$)/.test(source.directory)) return null
    return source
  }

  function close(error = false) {
    const old = panel
    panel = undefined
    failed = error
    if (old?.clock) clearTimeout(old.clock)
    if (old?.id) embeds.Close(old.id)
    changed.Fire()
  }

  function sync() {
    const current = panel
    if (!current?.id) return
    if (!matches(current)) return close()
    const state = embeds.State(current.id)
    const url = state.url.split('#')[0]
    if (['closed','error','unavailable'].includes(state.status) ||
        (rpcServer && url && url !== 'about:blank' && url !== 'about:srcdoc') ||
        (!rpcServer && url && url !== documentUrl && url !== dashboard &&
          !(state.status === 'loading' && state.url === 'about:blank'))) return close(true)
    if (state.loading || state.status !== 'ready' || (!rpcServer && !url)) {
      current.target = undefined
      current.scheme = undefined
      return
    }
    return current
  }

  function context() {
    const current = sync()
    if (!current) return
    if (current.ready == null) current.ready = Date.now() - current.started
    const scheme = theme.IsDark() ? 'dark' : 'light'
    if (current.scheme !== scheme) {
      current.scheme = scheme
      if (current.css) embeds.RemoveCss(current.id, current.css)
      current.css = embeds.InsertCss(current.id, `:root { color-scheme: ${scheme} !important; }`)
    }
    embeds.PostMessage(current.id, {type:'jwu.context', theme:scheme, directory:current.directory,
      ...(rpcServer && positions.has(routeKey(current)) ? {position:positions.get(routeKey(current))} : {}),
      ...(current.settings ? {settings:current.settings} : {})})
  }

  function tick(current) {
    if (panel !== current || current.id) return
    if (Date.now()-current.started>=15000) return close(true)
    changed.Fire()
    current.clock = setTimeout(() => tick(current), 1000)
  }

  function progress(current) {
    const elapsed = Date.now() - current.started
    const stage = current.delivered ? 'Отрисовка страницы' : current.requested ? 'Получение данных' :
      current.ready != null ? 'Подключение страницы' : current.id ? 'Загрузка интерфейса' : 'Запуск браузера OpenCode'
    const server = current.serverTime == null ? (current.error ? 'Нет ответа сервера' : 'Запрос к серверу') :
      `Ответ Jwu: ${duration(current.serverTime)}`
    return ui.col({pad:10,gap:6,grow:1,align:'center',justify:'center'}, [
      ui.text(`${stage} · ${duration(elapsed)}`,{size:13,weight:'medium'}),
      ui.text(`${server}${elapsed>=5000?' · Загрузка затянулась':''}`,{size:12,color:'text-weak'}),
    ])
  }

  async function rpc(current, action, body, timeout) {
    let directory=current.directory
    // OpenCode scopes the plugin's model and skill catalogs to the RPC location.
    if(action==='launch-models' || action==='launch'){
      const {ws,payload}=JSON.parse(body)
      directory=payload?.directory
      if(!directory || current.board?.ws!==ws || !current.board.paths.includes(directory))
        return {status:403,body:''}
    }
    const response = await ctx.GetService('Server').RpcAsync('jwu-dashboard','request',
      {action,body},{server:current.server,directory,timeout})
    if (!response.ok) return
    const result=response.json?.output ?? response.json
    if(action==='view' && result?.status===200){
      const {page,ws}=JSON.parse(body)
      if(page==='tasks'){
        const paths=JSON.parse(result.body).data?.launchPaths
        current.board={ws,paths:Array.isArray(paths)?paths:[]}
      }
    }
    return result
  }

  function settingsFile(source) {
    return `cards-${encodeURIComponent(source.server)}.json`
  }

  async function connect(source) {
    if (!source || !matches(source) || !embeds.Available()) return
    if (panel && !matches(panel)) close()
    if (panel) return
    if (rpcServer ? rpcServer !== 'routed' && source.server !== rpcServer : !validAddress(dashboard)) return
    const current = panel = {...source, started:Date.now()}
    failed = false
    if (rpcServer) {
      current.home = JSON.stringify({page:'home',directory:source.directory})
      current.initial = rpc(current,'view',current.home,8).catch(()=>null).then(result=>{
        if (panel === current) {
          current.error = result?.status !== 200
          if (!current.error) current.serverTime = Date.now()-current.started
          if (!current.id) changed.Fire()
        }
        return result
      })
      tick(current)
    }
    changed.Fire()
    try {
      if (rpcServer) {
        const app=ctx.GetService('App')
        current.settings=Object.create(null)
        if (app?.ReadDataFileAsync) {
          try {
            const raw=await app.ReadDataFileAsync(settingsFile(current))
            if (raw && raw.length<=65536) Object.assign(current.settings,JSON.parse(raw))
          } catch { /* A new installation has no saved settings. */ }
          if (panel!==current || !matches(current)) return
        }
      }
      const content = rpcServer ? {html:require('./panel.js')} : {url:dashboard}
      const id = await embeds.CreateAsync({...content,title:'Jwu',backgroundColor:'bg-base'})
      if (panel !== current) {
        if (id) embeds.Close(id)
        return
      }
      current.id = id
      if (current.clock) clearTimeout(current.clock)
      if (!id || !matches(current)) return close(!id)
      context()
      changed.Fire()
    } catch {
      if (panel === current) close(true)
    }
  }

  function allowed(current, id) {
    if (typeof id !== 'string' || !/^ses_[a-zA-Z0-9_-]{1,128}$/.test(id)) return false
    const target = sessions.Get(id,current.server)
    return target?.id === id && target.serverId === current.server && target.directory === current.directory
  }

  function activeChat(s,current) {
    return s?.serverId===current.server && !s.parentId && !s.archived && !s.archivedAt && !s.time?.archived &&
      /^ses_[a-zA-Z0-9_-]{1,128}$/.test(s.id)
  }

  function jobCandidates(current,expected) {
    return sessions.List({server:current.server})
      .filter(s=>activeChat(s,current) && (expected===undefined || s.id===expected))
      .map(({id,directory})=>({id,directory}))
  }

  async function resolveJob(current,job,candidates) {
    for(let offset=0;offset<candidates.length;offset+=50) {
      if(sync()!==current) return
      const batch=candidates.slice(offset,offset+50)
      const result=await rpc(current,'view',JSON.stringify({page:'job-chat',ws:job.ws,item:job.item,candidates:batch}),10)
      if(result?.status!==200) return
      const id=JSON.parse(result.body).data.chat
      if(!id) continue
      const found=batch.find(s=>s.id===id)
      const actual=sessions.Get(id,current.server)
      if(found && actual?.id===id && activeChat(actual,current) && actual.directory===found.directory) return found
      return
    }
  }

  async function roleChats(current,ws,entries,role) {
    const chats=[]
    for(let offset=0;offset<entries.length;offset+=50) {
      if(sync()!==current) return []
      const candidates=entries.slice(offset,offset+50).map(({id,directory})=>({id,directory}))
      const result=await rpc(current,'view',JSON.stringify({page:'chat-options',ws,candidates,role}),10)
      if(result?.status!==200) throw Error('Chat list unavailable')
      const allowed=new Set(JSON.parse(result.body).data.ids)
      for(const {id,directory} of candidates) {
        if(!allowed.has(id)) continue
        const s=sessions.Get(id,current.server)
        if(s?.id===id && s.serverId===current.server && s.directory===directory && !s.parentId)
          chats.push({id,directory,title:(s.title || 'Без названия').slice(0,160)})
      }
    }
    return chats
  }

  function unavailable(current,job) {
    if(sync()===current) embeds.PostMessage(current.id,{type:'jwu.chatUnavailable',...job})
  }

  async function confirmChat(current,target) {
    if(current.target || sync()!==current) return
    current.target=target
    const sid=target.found?.id || target
    try {
      const title=sessions.Get(sid,current.server)?.title || target.found?.title || 'Чат OpenCode'
      const confirmed=target.job || await ctx.GetService('Dialog').ConfirmAsync({
        title:'Перейти в чат?',body:target.job ? `${title}\nРабота №${target.job.item} · ${target.job.ws}` : title,
        confirmLabel:'Перейти',cancelLabel:'Отмена',
      })
      if(!confirmed || sync()!==current || current.target!==target) return
      const valid=target.role ? (await roleChats(current,target.ws,[target.found],target.role))[0] :
        target.job ? await resolveJob(current,target.job,[target.found]) : allowed(current,sid)
      if(sync()!==current || current.target!==target) return
      if(valid && tabs.Open({server:current.server,sessionId:sid,focus:true})) return
    } catch { /* Keep the panel in place if the destination disappeared. */ }
    finally { if(current.target===target) current.target=undefined }
    if(target.job) unavailable(current,target.job)
    else if(sync()===current) embeds.PostMessage(current.id,{type:'jwu.roleMissing'})
  }

  function restoreRoute() {
    if (panel && !matches(panel)) close()
    if (!rpcServer || panel) return
    const route=sessions.Routed()
    if (!route) return
    const source=sourceOf({sessionId:route.id,directory:route.directory})
    if (!source) return
    const key=routeKey(source)
    if (pendingFocus?.sessionId===source.sessionId && pendingFocus.directory===source.directory &&
        (!pendingFocus.server || pendingFocus.server===source.server)) {
      selected.set(key,source)
      pendingFocus=undefined
    }
    if (selected.has(key)) return connect(source)
  }
  sessions.RoutedChanged.Connect(restoreRoute)
  sessions.Changed.Connect(s=>{ if (panel && s.id === panel.sessionId && !matches(panel)) close() })
  theme.Changed.Connect(context)
  embeds.Changed.Connect(id=>{ if (panel?.id === id) context() })
  embeds.Message.Connect(async (id,message)=>{
    if (!id || panel?.id !== id) return
    if (message?.type === 'jwu.ready') return context()
    if (rpcServer && message?.type==='jwu.position') {
      const {route,x,y}=message
      if(typeof route==='string' && /^#[a-z]+\/[a-zA-Z0-9._-]*\/[^/]*$/.test(route) &&
         route.length<=2048 && [x,y].every(n=>Number.isFinite(n) && n>=0 && n<1e8))
        positions.set(routeKey(panel),{route,x,y})
      return
    }
    const current = sync()
    if (!current) return
    if (rpcServer && message?.type==='jwu.cardSettings') {
      const {ws,values}=message
      if (typeof ws!=='string' || !/^[a-z0-9][a-z0-9._-]{0,99}$/.test(ws) || !values || typeof values!=='object' ||
          !Object.entries(values).every(([k,v])=>/^[a-zA-Z]{1,30}$/.test(k) && (typeof v==='boolean' ||
            k==='order' && Array.isArray(v) && v.length<=10 && v.every(x=>typeof x==='string' && /^[a-z]{1,16}$/.test(x)) ||
            ['recentModels','favoriteModels'].includes(k) && Array.isArray(v) && v.length<=30 &&
              v.every(x=>typeof x==='string' && /^[^\x00-\x1f\x7f]{1,300}$/.test(x))))) return
      current.settings[ws]=values
      try {
        const raw=JSON.stringify(current.settings)
        if (raw.length<=65536 && (await ctx.GetService('App').WriteDataFileAsync(settingsFile(current),raw))?.ok) return
      } catch { /* Report missing storage without losing the active view. */ }
      if (sync()===current) embeds.PostMessage(id,{type:'jwu.settingsUnavailable'})
      return
    }
    if (message?.type === 'jwu.openLink') {
      const url=message.url
      if (typeof url!=='string' || url.length>4096 || !/^https:\/\/[a-z0-9.-]+(?::\d{1,5})?\/[^\s\\]*$/i.test(url)) return
      try {
        ctx.GetService('System').OpenExternal(url)
        return
      } catch { /* Let the user copy the address if the host cannot open it. */ }
      embeds.PostMessage(id,{type:'jwu.linkUnavailable',url})
      return
    }
    if (rpcServer && message?.type === 'jwu.visible' && !current.visible) {
      current.visible = true
      clearTimeout(current.clock)
      const summary = [`Открытие: ${duration(Date.now()-current.started)}`]
      if (current.serverTime!=null) summary.push(`ответ Jwu: ${duration(current.serverTime)}`)
      if (current.ready!=null) summary.push(`страница готова через ${duration(current.ready)}`)
      embeds.PostMessage(id,{type:'jwu.timing',text:summary.join(' · ')})
      return
    }
    if (rpcServer && message?.type === 'jwu.request' && Number.isSafeInteger(message.id)) {
      current.requested=true
      const received=Date.now()
      const {action,body}=message
      const initial = action==='view' && body===current.home && !current.error &&
        Date.now()-current.started<30000 && current.initial
      current.initial=undefined
      const result = await (initial || rpc(current,action,body,60).catch(()=>null))
      if (panel === current && sync() === current) {
        current.delivered=true
        embeds.PostMessage(id,{type:'jwu.response',id:message.id,status:result?.status || 503,body:result?.body || '',
          received,sent:Date.now()})
        changed.Fire()
      }
      return
    }
    if (message?.type === 'jwu.drawn') {
      changed.Fire()
      return
    }
    if(rpcServer && message?.type==='jwu.role' && Number.isSafeInteger(message.seq)) {
      const {ws,seq,op,sessionId}=message
      if(typeof ws!=='string' || (ws && !/^[a-z0-9][a-z0-9._-]*$/.test(ws))) return
      let chats=[]
      try {
        const entries=op==='list' ? sessions.List({server:current.server}) : [sessions.Get(sessionId,current.server)]
        chats=await roleChats(current,ws,entries.filter(s=>s?.serverId===current.server && !s.parentId))
      } catch {chats=[]}
      if(sync()===current) embeds.PostMessage(id,{type:'jwu.roleResult',seq,chats})
      if(op==='open' && chats[0]?.id===sessionId && typeof message.version==='string')
        return confirmChat(current,{role:{id:sessionId,version:message.version},ws,found:chats[0]})
      return
    }
    if(rpcServer && message?.type==='jwu.boardChats') {
      const {seq,ws,items}=message
      if(!Number.isSafeInteger(seq) || typeof ws!=='string' || !/^[a-z0-9][a-z0-9._-]*$/.test(ws) ||
         !Array.isArray(items) || items.length>50 || !items.every(i=>typeof i==='string' && /^[1-9]\d{0,17}$/.test(i))) return
      current.boardSeq=seq
      const candidates=jobCandidates(current)
      for(const item of new Set(items)) {
        if(sync()!==current || current.boardSeq!==seq) return
        try {
          const found=await resolveJob(current,{ws,item},candidates)
          if(sync()!==current || current.boardSeq!==seq) return
          const chat=found && sessions.Get(found.id,current.server)
          if(activeChat(chat,current) && chat.id===found.id && chat.directory===found.directory)
            embeds.PostMessage(id,{type:'jwu.boardChat',seq,ws,item,sessionId:chat.id,title:chat.title || 'Без названия'})
        } catch { /* Keep the job link when lookup fails. */ }
      }
      return
    }
    if(rpcServer && message?.type==='jwu.openJobChat') {
      if(current.target || current.locating || !/^[a-z0-9][a-z0-9._-]*$/.test(message.ws) ||
         !/^[1-9]\d{0,17}$/.test(message.item)) return
      const job={ws:message.ws,item:message.item}
      current.locating=true
      try {
        const candidates=jobCandidates(current,message.sessionId)
        const found=await resolveJob(current,job,candidates)
        if(!found) return unavailable(current,job)
        await confirmChat(current,{job,found})
      } catch {unavailable(current,job)}
      finally {current.locating=false}
      return
    }
    if (message?.type !== 'jwu.openSession' || current.target || !allowed(current,message.sessionId)) return
    return confirmChat(current,message.sessionId)
  })

  ctx.AddPanel({
    id:'dashboard',title:'Jwu',launcher:true,transient:true,wide:true,
    onFocus(props) {
      if (!rpcServer) return
      const source=sourceOf(props)
      pendingFocus=source ? undefined : {sessionId:props.sessionId,directory:props.directory,server:sessions.Routed()?.serverId}
      if (source) {
        selected.set(routeKey(source),source)
        if (panel?.id && matches(panel)) return context()
        return connect(source)
      }
    },
    onClose(props) {
      for (const [key,s] of selected) {
        if (s.sessionId===props.sessionId && s.directory===props.directory) {
          selected.delete(key)
          if(matches(s)) positions.delete(key)
        }
      }
      if (pendingFocus?.sessionId===props.sessionId && pendingFocus.directory===props.directory) pendingFocus=undefined
      if (panel?.sessionId === props.sessionId && panel.directory === props.directory) close()
    },
    render(view,props) {
      const source=sourceOf(props)
      const available=embeds.Available()
      changed.Version()
      {
        const button=(text,run)=>ui.button({text,onPress:view.Handler(run)})
        const note=text=>ui.text(text,{color:'text-weak'})
        if (!available) return note('В этой сборке нет встроенного браузера. Используйте веб-версию Jwu.')
        if (!source) return note('Не удалось подтвердить каталог текущего чата.')
        if (rpcServer && rpcServer!=='routed' && source.server!==rpcServer) return note('Откройте чат на выбранном сервере OpenCode.')
        if (!rpcServer && !validAddress(dashboard)) return note('Владелец должен задать доверенный адрес Dashboard.')
        const rows=[]
        const current=panel
        if (!current || !matches(current)) {
          if (failed) rows.push(note('Desktop не смог открыть страницу Jwu.'),button('Повторить',()=>connect(source)))
          else if (rpcServer) rows.push(ui.col({grow:1,align:'center',justify:'center'},[
            note('Подключение к Jwu'),button('Восстановить',()=>{selected.set(routeKey(source),source);return connect(source)})]))
          else rows.push(note(dashboard),button('Открыть Dashboard',()=>connect(source)))
        } else if (matches(current)) {
          if (rpcServer && !current.id) rows.push(progress(current))
          if (current.id) rows.push(ui.embed({key:`jwu-page-${current.id}`,embed:current.id,label:'Jwu Dashboard',w:'full',grow:1}))
        }
        return ui.col({fill:'bg-base',w:'full',h:'full',gap:8},rows)
      }
    },
  })
})
