import {computed, effectScope, onUnmounted, ref, shallowRef, watch} from 'vue'
import axios from 'axios'
import {sourceAfter,sourceStamp,minuteSessionOpen} from './marketFreshness.js'
import {pushEnabled} from './localIntraday.js'

function quoteLabel(stamp, referenceDay) {
  return stamp && (stamp.date===referenceDay ? stamp.clock : stamp.full)
}

export function laggedQuote(at, now, day) {
  const stamp = sourceStamp(at, day)
  if (!stamp || !Number.isFinite(now) || sourceAfter(stamp,now)) return ''
  const current=sourceStamp(new Date(now).toISOString())
  return quoteLabel(stamp,current.date)+' · 滞后 '+Math.floor((now-stamp.ms)/60000)+' 分钟'
}

export function feedWarning(status, now, readOnly) {
  if (readOnly || !status || status.phase==='closed') return null
  const rawStamp=sourceStamp(status.source_at)
  const invalid=sourceAfter(rawStamp,now)
  const stamp=invalid?null:rawStamp
  const asOf=sourceStamp(status.as_of)
  if (!asOf) return null
  const local = sourceStamp(new Date(now).toISOString())
  const hm=local.clock.slice(0,5)
  const inSession=local.date===asOf.date && (hm>='09:30' && hm<'11:30' || hm>='13:00' && hm<'15:00')
  if (!inSession) return null
  const old=stamp && now-stamp.ms>120000
  if (!invalid && !status.stale && status.phase!=='stale' && !(status.phase==='live' && old)) return null
  const minutes=stamp && stamp.ms<=now ? Math.floor((now-stamp.ms)/60000) : null
  const code=invalid?'source_future':status.error_code
  const error=code && (/^\d{3,5}$/.test(String(code)) ? '上游 '+code : ({
    source_future:'源时间超前',network_error:'上游网络异常',source_stale:'上游行情过时',source_regressed:'上游时间倒退',
    source_outside_session:'源报价时间不在交易时段',
    empty_snapshot:'上游截面为空',timeout:'上游超时',
  }[code]||'上游采集中断'))
  const retryAt=sourceStamp(status.next_probe_at)
  const wait=retryAt ? Math.max(0,Math.ceil((retryAt.ms-now)/1000)) : 0
  return {now,stamp,sourceLabel:quoteLabel(stamp,local.date),minutes,card:stamp?laggedQuote(status.source_at,now):'最近截面待采',
    label:(minutes==null?'行情中断':'行情滞后 '+minutes+' 分钟')+(error?'（'+error+'）':''),
    probing:status.circuit==='probing',wait,retryTime:retryAt?.clock}
}

// One shared local market channel. Only use HTTP polling during fallback.
let store=null

function createStore(readOnly, autoRefresh, day, clock, session) {
  const snapshot=shallowRef(null), receivedAt=ref(0), busy=ref(false), feedback=ref('')
  let request, timer, consumers=0, stream, lastEvent=0, revision=0, nextOpen=0
  const streaming=computed(()=>Boolean(!readOnly.value && autoRefresh.value &&
    minuteSessionOpen(session?.value,day.value,clock.value)))
  const now=computed(()=>{
    const at=sourceStamp(snapshot.value?.as_of)
    return at && !sourceAfter(at,clock.value+30000) ? at.ms+Math.max(0,clock.value-receivedAt.value) : clock.value
  })
  const banner=computed(()=>feedWarning(snapshot.value,now.value,false))
  const warning=computed(()=>readOnly.value?null:banner.value)
  const stampQuote=at=>warning.value?laggedQuote(at,now.value,day.value):''
  async function read(retry=false) {
    if (readOnly.value || document.hidden || request) return
    const atRevision=revision
    const controller = new AbortController()
    request=controller
    busy.value=retry
    try {
      const url='/api/workbench/market-feed-'+(retry?'retry':'status')
      const options={signal:controller.signal,timeout:5000}
      const {data}=retry ? await axios.post(url,null,options) : await axios.get(url,options)
      if (controller.signal.aborted || (!retry && atRevision!==revision)) return
      receivedAt.value=Date.now()
      snapshot.value=data
      if (!data.stale) feedback.value=''
      else if (retry) feedback.value=({scheduled:'已提交探测',cooldown:'仍在冷却',inflight:'探测中',closed:'休市'})[data.retry_status] || ''
    } catch {
      if (retry && !controller.signal.aborted) feedback.value='重试状态暂不可读'
    } finally {
      if (request===controller) { request=null; busy.value=false }
    }
  }
  function closeStream(){
    stream?.close()
    stream=null
  }
  function maintain(){
    if(document.hidden || !streaming.value || !pushEnabled()){
      closeStream()
      if(!document.hidden && !session?.value)read()
      return
    }
    if(stream && Date.now()-lastEvent<30000)return
    closeStream()
    if(Date.now()<nextOpen){read();return}
    const query=new URLSearchParams({date:day.value,since:snapshot.value?.version||''})
    try{stream=new EventSource('/api/live/stream?'+query)}
    catch{read();return}
    const channel=stream
    lastEvent=Date.now()
    function fallback(){
      if(channel!==stream)return
      closeStream()
      nextOpen=Date.now()+10000
      read()
    }
    channel.addEventListener('market',event=>{
      if(channel!==stream)return
      try{
        const data=JSON.parse(event.data)
        if(sourceStamp(data.as_of)?.date!==day.value){fallback();return}
        revision++
        lastEvent=receivedAt.value=Date.now()
        snapshot.value=data
        if(!data.stale)feedback.value=''
      }catch{fallback()}
    })
    channel.addEventListener('deferred',fallback)
    channel.addEventListener('closed',fallback)
    channel.onerror=fallback
  }
  function retry() {
    const w=warning.value
    if (!w || readOnly.value || busy.value) return
    if (w.probing || w.wait>0) {
      feedback.value=w.probing?'探测中':'冷却至 '+w.retryTime
      return
    }
    request?.abort(); request=null
    read(true)
  }
  function clear() {
    closeStream()
    clearInterval(timer); timer=null; request?.abort(); request=null; busy.value=false
  }
  function start() {
    clear()
    if (!consumers) return
    if(readOnly.value)return
    nextOpen=0
    read()
    if(autoRefresh.value){
      maintain()
      timer=setInterval(()=>{
        if(streaming.value && !pushEnabled())read()
        else maintain()
      },10000)
    }
  }
  function visible() {
    if(document.hidden)closeStream()
    else if(autoRefresh.value)start()
  }
  watch([readOnly,day,autoRefresh,streaming],([mode,selected],[oldMode,oldDay])=>{
    if (mode===oldMode && mode && selected!==oldDay) return
    feedback.value='';start()
  })
  function acquire(){
    consumers+=1
    if(consumers===1){start();document.addEventListener('visibilitychange',visible)}
  }
  function release(){
    consumers=Math.max(0,consumers-1)
    if(!consumers){clear();document.removeEventListener('visibilitychange',visible)}
  }
  return {snapshot,banner,warning,busy,feedback,retry,stampQuote,acquire,release,get consumers(){return consumers}}
}

export function useMarketFeed(readOnly, autoRefresh, day, clock,session) {
  if(!store){
    // Detached scope: the shared watchers must outlive the first consumer.
    const scope=effectScope(true)
    store=scope.run(()=>createStore(readOnly,autoRefresh,day,clock,session))
    store.scope=scope
  }
  store.acquire()
  onUnmounted(()=>{
    store.release()
    if(!store.consumers){store.scope.stop();store=null}
  })
  return store
}
