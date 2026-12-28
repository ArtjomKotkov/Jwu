import {createServer} from 'node:http'
import {readFile} from 'node:fs/promises'
import {extname} from 'node:path'
import {pathToFileURL} from 'node:url'

const types={'.js':'text/javascript','.css':'text/css','.html':'text/html'}
export function preview(port=0, built=false) {
  const dir=new URL(built?'../dist/':'../src/',import.meta.url)
  const server=createServer(async (req,res)=>{
    const path=req.url.split('?')[0]
    if (path==='/' || path==='/dashboard') {
      res.writeHead(302,{location:'/dashboard/'}).end()
      return
    }
    const name=path==='/dashboard/'?'index.html':path.match(/^\/dashboard\/([a-z-]+\.(?:html|css|js))$/)?.[1]
    if (!name || !['GET','HEAD'].includes(req.method)) {
      res.writeHead(404).end()
      return
    }
    try {
      const body=await readFile(new URL(name,dir))
      res.writeHead(200,{'Content-Type':types[extname(name)]+'; charset=utf-8',
        'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'}).end(body)
    } catch {
      res.writeHead(404).end()
    }
  })
  return new Promise((resolve,reject)=>{
    server.once('error',reject)
    server.listen(port,'127.0.0.1',()=>resolve({server,url:`http://127.0.0.1:${server.address().port}/dashboard/`}))
  })
}
if (process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href) {
  const {url}=await preview(Number(process.env.PORT??4173))
  console.log(url)
}
