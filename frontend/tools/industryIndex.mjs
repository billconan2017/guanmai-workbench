import {execFile} from 'node:child_process'
import {homedir} from 'node:os'
import {join} from 'node:path'
import {fileURLToPath} from 'node:url'
import {promisify} from 'node:util'

export const industryAsset='assets/local-industry-index.json'
const run=promisify(execFile)
const reader=fileURLToPath(new URL('./readIndustryIndex.py',import.meta.url))
const warehouse=join(homedir(),'.local/share/guanmai/warehouse/legacy')

export async function readIndustryIndex(path=process.env.GUANMAI_INDUSTRY_DB || join(warehouse,'market_cache_backup.db')){
  try{
    const {stdout}=await run('python3',[reader,path],{maxBuffer:2*1024*1024,timeout:6000})
    return JSON.parse(stdout)
  }catch{
    return {available:false,source:'量脉申万一级行业',as_of:null,through:null,codes:{}}
  }
}

export function localIndustryAsset(){
  // A build and a dev server each need only one scan of the local snapshot.
  let asset
  const content=()=>asset ??= readIndustryIndex().then(JSON.stringify)
  return {
    name:'local-market-industry-index',
    async generateBundle(){
      this.emitFile({type:'asset',fileName:industryAsset,source:await content()})
    },
    configureServer(server){
      server.middlewares.use('/'+industryAsset,async(_request,response,next)=>{
        try{
          response.setHeader('Content-Type','application/json; charset=utf-8')
          response.end(await content())
        }catch(error){next(error)}
      })
    }
  }
}
