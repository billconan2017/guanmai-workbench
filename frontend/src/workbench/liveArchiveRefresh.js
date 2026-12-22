import axios from 'axios'
import {computed,onScopeDispose,ref,watch} from 'vue'
import {useWorkbenchContext} from './workbenchContext.js'

// GETs here only read existing local reports. Audit, training, archive creation
// and collection endpoints must never be included. Intervals are in minutes.
const intervals = {
  'blogger-review':     {articles:10},
  'preparation':        {close:5},
  'daily-review':       {session:5,close:5},
  'trade-attribution':  {session:3,close:5},
  'sector-evolution':   {session:5,close:10},
  'experiment-lab':     {close:15},
  'limit-diary':        {session:3,close:5},
}
const local = new Intl.DateTimeFormat('sv-SE',{
  timeZone:'Asia/Shanghai',dateStyle:'short',timeStyle:'short',hourCycle:'h23',
})

export function useArchiveRefresh(path,parameters,{report,busy,error},{
  enabled=()=>true, sourceChanged=()=>false, context=useWorkbenchContext(), get=axios.get, doc=globalThis.document,
}={}) {
  if(!Object.hasOwn(intervals,path))throw new Error('未登记的本地报告')
  const visible=ref(!doc?.hidden)
  const visibility=()=>{visible.value=!doc.hidden}
  doc?.addEventListener('visibilitychange',visibility)
  const {readOnly,autoRefresh,session,clockTick,calendarReady}=context
  // Reuse the shell clock. No additional timers, including in review mode.
  const minute=computed(()=>Math.floor(clockTick.value/60000))
  const key=computed(()=>{
    if(!visible.value || readOnly.value || !autoRefresh.value || !calendarReady.value ||
      busy.value || !enabled())return null
    const params=parameters(), market=session.value
    if(!params?.day || market?.today!==params.day || market.state!=='open' || !market.is_trade_day)return null
    const stamp=local.format(minute.value*60000), hm=stamp.slice(-5)
    if(stamp.slice(0,10)!==params.day)return null
    // The local article archive is only updated at 08:30 and 23:00.
    if(path==='blogger-review'){
      if(hm<'08:32' || hm>='09:00' && hm<'23:02' || hm>='23:30')return null
      return JSON.stringify({params,band:'articles'})
    }
    const band=hm>='15:00'?'close':
      (hm>='09:30' && hm<'11:30' || hm>='13:00' && hm<'15:00')?'session':null
    if(!band || !intervals[path][band])return null
    return JSON.stringify({params,band})
  })
  let pending
  const cancel=()=>{pending?.abort();pending=null}
  let last=minute.value
  watch(busy,()=>{last=minute.value},{flush:'sync'})
  watch(key,cancel,{flush:'sync'})
  watch([key,minute],async ([token,now])=>{
    if(!token || pending)return
    const {params,band}=JSON.parse(token)
    // A newly received account snapshot may advance the next read, at most once a minute.
    if(now-last<(sourceChanged()?1:intervals[path][band]))return
    last=now
    const request=pending=new AbortController()
    try {
      const {data}=await get('/api/workbench/'+path,{params,signal:request.signal,timeout:14000})
      if(request.signal.aborted || key.value!==token)return
      const day=path==='preparation'?data?.window?.signal_date:data?.day
      if(day!==params.day || ['unknown','closed','error'].includes(data?.status))return
      if(data?.status==='missing' && report.value && report.value.status!=='missing')return
      report.value=data
      error.value=''
    } catch {
      // A failed refresh must not clear the last useful frame or its selection.
    } finally {
      if(request===pending)pending=null
    }
  })
  onScopeDispose(()=>{cancel();doc?.removeEventListener('visibilitychange',visibility)})
}
