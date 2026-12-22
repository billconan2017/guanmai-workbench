import {computed, shallowRef, watch} from 'vue'
import {tradingDay} from './contextMode.js'

const empty = status => ({status, byCode:new Map()})
const shTime = new Intl.DateTimeFormat('en-GB', {timeZone:'Asia/Shanghai', hourCycle:'h23',
  hour:'2-digit', minute:'2-digit', second:'2-digit'})
const stamp = value => typeof value==='string' && /(?:Z|[+-]\d\d:\d\d)$/.test(value)
  ? Date.parse(value) : NaN

// Today's published warning list only. Never reinterpret a historical decision.
export function readDisclosure(data, day, now=Date.now()) {
  if(day!==tradingDay(now)) return empty('off')
  const cutoff=stamp(data?.asof)
  if(data?.day!==day || !['ready','partial'].includes(data.status) ||
     !(cutoff<=now) || tradingDay(cutoff)!==day || !Array.isArray(data.items)) return empty('missing')
  const byCode=new Map()
  const stale=now-cutoff>300000
  let partial=stale || data.status==='partial'
  for(const row of data.items) {
    const received=stamp(row?.received_at)
    if(!/^\d{6}$/.test(row?.code) || !(received<=cutoff) || !row.reason ||
       [row.first_available_at,row.available_at,row.published_at].some(t=>t!=null && !(stamp(t)<=cutoff))) {
      partial=true
      continue
    }
    const format=t=>(tradingDay(t)===day?'':tradingDay(t).slice(5)+' ')+shTime.format(t)
    const label=format(received)
    const first=format(stamp(row.first_available_at) || received)
    const code=String(row.code)
    const item={...row,code,first,received:label,title:row.reason+' · '+label+' 收到'}
    const prior=byCode.get(code)
    if(!prior || stamp(prior.received_at)<received) byCode.set(code,item)
  }
  return {status:partial?'partial':'ready',day,asof:data.asof,byCode,stale}
}

export function disclosureReader(request=(...args)=>fetch(...args), timeout=3500) {
  let pending, cache
  return function read(day) {
    if(day!==tradingDay()) return Promise.resolve(empty('off'))
    if(pending?.day===day) return pending.promise
    if(cache?.day===day && Date.now()-cache.at<45000) return Promise.resolve(cache.result)
    const controller=new AbortController()
    const timer=setTimeout(()=>controller.abort(),timeout)
    const promise=request('/assets/disclosure-watch.json',{cache:'no-store',signal:controller.signal})
      .then(response=>response.ok?response.json():null)
      .then(body=>readDisclosure(body,day))
      .catch(()=>empty('missing'))
      .then(result=>{
        if(day!==tradingDay()) return empty('off')
        // A transient read failure cannot silently restore names already flagged today.
        if(result.status==='missing' && cache?.day===day && cache.result.byCode.size)
          result={...cache.result,status:'partial',stale:true}
        cache={day,result,at:Date.now()}
        return result
      })
      .finally(()=>{
        clearTimeout(timer)
        if(pending?.promise===promise) pending=null
      })
    pending={day,promise}
    return promise
  }
}

const read=disclosureReader()

// One owner at the workbench root. No component polls individually.
export function useDisclosureWatch(activeDay,autoRefresh,clock) {
  const result=shallowRef(empty('off'))
  watch([activeDay,autoRefresh],([day,auto],_,cleanup)=>{
    if(!day){result.value=empty('off');return}
    let alive=true
    if(result.value.day!==day)result.value=empty('loading')
    const refresh=async()=>{
      const next=await read(day)
      if(alive && day===activeDay.value)result.value=next
    }
    refresh()
    const timer=auto?setInterval(refresh,60000):null
    cleanup(()=>{alive=false;clearInterval(timer)})
  },{immediate:true})
  const expired=computed(()=>result.value.asof && clock.value-stamp(result.value.asof)>300000)
  return computed(()=>{
    if(!activeDay.value)return empty('off')
    return expired.value?{...result.value,stale:true,status:'partial'}:result.value
  })
}

// Applied after screenGroups and after decisions have been read. No reranking or quota refill.
export function visibleRows(rows,watch) {
  return watch?.byCode.size ? rows.filter(row=>!watch.byCode.has(row.code)) : rows
}

export function visibleGroups(groups,watch) {
  if(!watch?.byCode.size)return groups
  return {...groups,focus:visibleRows(groups.focus,watch),pending:visibleRows(groups.pending,watch),
    qualified:visibleRows(groups.qualified,watch),incomplete:visibleRows(groups.incomplete,watch),
    excluded:visibleRows(groups.excluded,watch)}
}
