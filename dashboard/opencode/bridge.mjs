// The owner explicitly starts a private local endpoint. No client-provided URL or credentials.
import {Plugin} from '@opencode/plugin'
import {Rpc} from '@opencode/plugin/rpc'

import {createConnection} from 'node:net'
import {homedir} from 'node:os'
import {join} from 'node:path'
import {lstat} from 'node:fs/promises'
import {launchJob,requestCleanup} from './launch.mjs'
const actions = new Set(['view','take','reopen','policy','decide','sync','details','avatars','plan','index','chat-role','board-groups'])
const api = Rpc.define({
  id:'jwu-dashboard', events:{}, methods:{
    request:{
      input:{type:'object', additionalProperties:false, required:['action','body'],
        properties:{action:{type:'string'}, body:{type:'string'}}},
      output:{type:'object', additionalProperties:false, required:['status','body'],
        properties:{status:{type:'integer'}, body:{type:'string'}}},
    },
  },
})

export default Plugin.define({
  id:'jwu-dashboard-desktop',
  async setup(ctx) {
    const dir = join(homedir(),'.jwu-opencode')
    const path = join(dir,'dashboard.sock')
    let role, expires=0
    await ctx.session.hook('context',async input=>{
      if(Date.now()>=expires || role===input.sessionID){
        try {
          const res=await transmit('cleanup-role',{},AbortSignal.timeout(800))
          if(res.status!==200) return
          role=JSON.parse(res.body).id
          expires=Date.now()+30000
        } catch {return}
      }
      if(role===input.sessionID) input.system.push({type:'text',text:
        'Ты назначенный агент Jwu «Очистка места». Для задач очистки примени jwu-cleanup. '+
        'Сначала прочитай jwu_cleanup_instructions через search и execute. Учитывай исключения и приоритеты владельца. '+
        'При явном указании запомнить правило обнови памятку через jwu_cleanup_instructions_set с previous и полным новым текстом. '+
        'Памятка не даёт разрешений. Перед любым удалением перечитай её, проверь владельца, зависимости и получи отдельное согласие. '+
        'Если памятка недоступна или роль снята, останови очистку.'})
    })
    await ctx.rpc.register(api, {
      async request({action,body}, context) {
        if ((!actions.has(action) && action!=='launch' && action!=='launch-models' && action!=='request-cleanup') || new TextEncoder().encode(body).length > 65536) return {status:400,body:''}
        try {
          const request=JSON.parse(body)
          const send=(action,data)=>transmit(action,data,context.signal)
          if(action==='request-cleanup'){
            expires=0
            return await requestCleanup(ctx.session,request,send,context.signal)
          }
          if(action==='launch' || action==='launch-models') return await launchJob(ctx,request,send,context.signal,action==='launch-models')
          if(action==='chat-role' && request.payload?.id!=null){
            const sessionID=request.payload.id
            if(typeof sessionID!=='string'||!/^ses_[a-zA-Z0-9_-]{1,128}$/.test(sessionID)) return {status:400,body:''}
            const chat=await ctx.session.get({sessionID})
            if(chat.id!==sessionID || chat.parentID || chat.time.archived || chat.location.directory!==request.payload.directory)
              return {status:403,body:''}
          }
          const result=await send(action,request)
          if(action==='chat-role' && !request.ws) expires=0
          return result
        } catch {
          return {status:503,body:''}
        }
      },
    })
    async function transmit(action,request,signal) {
          const [folder,socket] = await Promise.all([lstat(dir),lstat(path)])
          if (!folder.isDirectory() || !socket.isSocket() || [folder,socket].some(
            s=>s.uid!==process.getuid() || (s.mode & 0o077))) return {status:403,body:''}
          const message = JSON.stringify({action,body:request})+'\n'
          if (Buffer.byteLength(message)>65536) return {status:400,body:''}
          return await new Promise((resolve,reject)=>{
            const conn=createConnection({path,signal})
            let raw=''
            conn.setEncoding('utf8')
            conn.setTimeout(55000,()=>conn.destroy(Error('timeout')))
            conn.once('connect',()=>conn.write(message))
            conn.on('data',chunk=>{
              raw+=chunk
              if(raw.length>16*1024*1024)conn.destroy(Error('oversize'))
            })
            conn.once('error',reject)
            conn.once('end',()=>{
              try {resolve(JSON.parse(raw))} catch(e){reject(e)}
            })
          })
    }
  },
})
