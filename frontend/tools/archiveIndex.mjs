import {open, readdir, mkdir, rename, unlink, writeFile, readFile} from 'node:fs/promises'
import {isDeepStrictEqual} from 'node:util'
import {randomUUID} from 'node:crypto'
import {homedir} from 'node:os'
import {basename, dirname, join, resolve} from 'node:path'
import {fileURLToPath} from 'node:url'

const panelNames=['capital-flow','lhb-daily','intraday-monitor']
export const indexAsset='assets/archive-index.json'

export function snapshotRoot(env=process.env) {
  if(env.GUANMAI_SNAPSHOT_ROOT)return resolve(env.GUANMAI_SNAPSHOT_ROOT)
  if(env.GUANMAI_CHART_ROOT){
    const chart=resolve(env.GUANMAI_CHART_ROOT)
    return join(basename(chart)==='chart_bars'?dirname(chart):chart,'snapshots')
  }
  return join(homedir(),'.local/share/guanmai/warehouse/snapshots')
}

// The producer atomically publishes files containing actual data. Check the
// Parquet envelope before advertising each date; no payloads go into the index.
async function parquetPresent(file) {
  let stream
  try{
    stream=await open(file,'r')
    const stat=await stream.stat()
    if(!stat.isFile()||stat.size<=12)return false
    const header=Buffer.alloc(4),footer=Buffer.alloc(8)
    await Promise.all([stream.read(header,0,4,0),stream.read(footer,0,8,stat.size-8)])
    const len=footer.readUInt32LE()
    return header.toString('ascii')==='PAR1' && footer.toString('ascii',4)==='PAR1' && len>0 && len<=stat.size-12
  }catch(error){if(error.code==='ENOENT')return false;throw error}
  finally{await stream?.close()}
}

export async function readArchiveIndex(root=snapshotRoot()) {
  const panels=Object.fromEntries(panelNames.map(name=>[name,[]]))
  let entries
  try{entries=await readdir(root,{withFileTypes:true})}
  catch(error){
    if(error.code!=='ENOENT')throw error
    return {generated_at:new Date().toISOString(),available:false,panels}
  }
  const dates=entries.filter(d=>d.isDirectory() && /^\d{4}-\d{2}-\d{2}$/.test(d.name)).map(d=>d.name).sort().reverse()
  for(const day of dates){
    await Promise.all(panelNames.map(async name=>{
      if(await parquetPresent(join(root,day,name+'.parquet')))panels[name].push(day)
    }))
  }
  return {generated_at:new Date().toISOString(),available:true,panels}
}

export async function publishArchiveIndex(root,output) {
  const index=await readArchiveIndex(root)
  try{
    const previous=JSON.parse(await readFile(output,'utf8'))
    if(previous?.available===index.available && isDeepStrictEqual(previous.panels,index.panels))return previous
  }catch(error){
    if(error.code!=='ENOENT' && !(error instanceof SyntaxError))throw error
  }
  await mkdir(dirname(output),{recursive:true})
  const temporary=output+'.'+randomUUID()+'.tmp'
  try{
    await writeFile(temporary,JSON.stringify(index)+'\n',{flag:'wx',mode:0o644})
    await rename(temporary,output)
  }finally{await unlink(temporary).catch(error=>{if(error.code!=='ENOENT')throw error})}
  return index
}

if(process.argv[1] && fileURLToPath(import.meta.url)===resolve(process.argv[1])){
  const output=process.argv[3] || fileURLToPath(new URL('../dist/'+indexAsset,import.meta.url))
  await publishArchiveIndex(process.argv[2] || snapshotRoot(),resolve(output))
}
