import {cp, mkdir, readFile, readdir, rename, rm, writeFile} from 'node:fs/promises'
import {fileURLToPath} from 'node:url'
import {execFileSync} from 'node:child_process'
import {createHash} from 'node:crypto'
import {Script} from 'node:vm'

const root = new URL('../',import.meta.url)
const src = new URL('src/',root)
const dest = new URL('dist/',root)
const stage = new URL(`.build-${process.pid}/`,root)
await mkdir(stage)
try {
  for (const file of await readdir(src, {withFileTypes:true})) {
    if (file.isDirectory() && file.name === 'live') continue
    if (!file.isFile() || !/\.(html|css|js)$/.test(file.name)) throw Error(`Unexpected asset: ${file.name}`)
    const url = new URL(file.name,src)
    if (file.name.endsWith('.js')) execFileSync(process.execPath,['--check',fileURLToPath(url)])
    await cp(url,new URL(file.name,stage))
  }
  // Offline review uses the same ES modules as the gateway build.
  const read = name => readFile(new URL(name,src),'utf8')
  // Only named local imports and exported declarations are used here.
  // Keep module scopes isolated and fail the build on unsupported syntax.
  const modules=[]
  const seen=new Set()
  async function bundle(name, directory='') {
    if(seen.has(name)) return
    seen.add(name)
    let code=await read(directory+name)
    for(const [line,names,child] of code.matchAll(/^import \{([\w, ]+)\} from '\.\/([a-z-]+\.js)'[; ]*$/gm)) {
      await bundle(child,directory)
      code=code.replace(line,`const {${names.replaceAll(' as ',':')}} = modules['${child}'];`)
    }
    const names=[]
    code=code.replace(/^export (const|function) (\w+)/gm,(_,kind,id)=>{
      names.push(id)
      return `${kind} ${id}`
    })
    modules.push(`modules['${name}'] = (()=>{\n${code}\nreturn {${names.join(',')}};\n})();`)
  }
  await bundle('app.js')
  const script=`(()=>{\n'use strict';\nconst modules=Object.create(null);\n${modules.join('\n')}\n})();`
    .replaceAll('\r\n','\n').replace(/<\/script/gi,'<\\/script')
  new Script(script,{filename:'offline.html'})
  const digest=createHash('sha256').update(script).digest('base64')
  let html=await read('index.html')
  for(const name of ['theme.css','indexing.css','operations.css']) {
    const css=await read(name)
    html=html.replace(`<link rel="stylesheet" href="./${name}">`,()=>`<style>${css}</style>`)
  }
  html=html.replace("script-src 'self'",`script-src 'sha256-${digest}'`)
    .replace('<script type="module" src="./app.js"></script>','')
    .replace('</body>',()=>`<script>${script}</script>\n</body>`)
  await writeFile(new URL('offline.html',stage),html)
  await writeFile(new URL('jwu-dashboard-offline.html',stage),html)
  modules.length=0
  seen.clear()
  await bundle('main.js','live/')
  const live=`(()=>{'use strict';const modules=Object.create(null);\n${modules.join('\n')}\n})();`
    .replaceAll('\r\n','\n').replace(/<\/script/gi,'<\\/script')
  new Script(live,{filename:'dashboard-embed.js'})
  const hash=createHash('sha256').update(live).digest('base64')
  let embed=(await read('live/index.html')).replace('<script type="module" src="./live/main.js"></script>','')
    .replace('<title>',`<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'sha256-${hash}'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"><title>`)
    .replace('</html>',()=>`<script>${live}</script></html>`)
  for(const name of ['theme.css','indexing.css','operations.css']) {
    const css=await read(name)
    embed=embed.replace(`<link rel="stylesheet" href="./${name}">`,()=>`<style>${css}</style>`)
  }
  const plugin=new URL('opencode/',stage)
  await mkdir(plugin)
  for(const name of ['init.js','bridge.mjs','launch.mjs','plugin.toml','package.json','README.md']) {
    await cp(new URL('opencode/'+name,root),new URL(name,plugin))
  }
  await writeFile(new URL('panel.js',plugin),`module.exports = ${JSON.stringify(embed)}\n`)
  await rm(dest,{recursive:true,force:true})
  await rename(stage,dest)
  console.log('Static Dashboard: dist/')
} finally {
  await rm(stage,{recursive:true,force:true})
}
