import {defineConfig} from 'vite'
import vue from '@vitejs/plugin-vue'
import {fileURLToPath} from 'node:url'
import {servedBuild} from './tools/servedBuild.mjs'
import {localIndustryAsset} from './tools/industryIndex.mjs'
import {indexAsset,readArchiveIndex} from './tools/archiveIndex.mjs'

export default defineConfig({
  plugins: [servedBuild(fileURLToPath(new URL('.',import.meta.url))), vue(), localIndustryAsset(), {
    name:'local-market-archive-dates',
    async generateBundle(){
      this.emitFile({type:'asset',fileName:indexAsset,source:JSON.stringify(await readArchiveIndex())})
    },
    configureServer(server){
      server.middlewares.use('/'+indexAsset,async (_request,response,next)=>{
        try{
          response.setHeader('Content-Type','application/json')
          response.setHeader('Cache-Control','no-store')
          response.end(JSON.stringify(await readArchiveIndex()))
        }catch(error){next(error)}
      })
    }
  }],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8899',
        changeOrigin: true,
      },
    },
  },
})
