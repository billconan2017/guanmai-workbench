<template>
  <div class="index-strip" v-if="indices.length || turnover.count || liveSession" aria-label="本地指数与样本成交额">
    <button type="button" class="index-tile" v-for="r in indices" :key="r.code"
      :aria-pressed="pickedIndex===r.code" :class="{picked:pickedIndex===r.code}"
      :title="r.day+' · '+(r.live?'实时分钟':'原生 5 分钟')+' · 昨收日 '+(r.prior||'待核')+' · 点击看分时/日K'"
      @click="pickIndex(r)">
      <span>{{r.name}} <small>{{r.at}}</small><i v-if="r.live" class="live-dot" title="分钟级实时"></i></span>
      <b>{{money(r.last)}} <em :class="tone(r.change)">{{change(r.change,'%')}}</em></b>
      <svg viewBox="0 0 96 34" :class="tone(r.change)" aria-hidden="true">
        <path d="M0 17H96" stroke="var(--line)" stroke-dasharray="3 3"/>
        <path :d="r.path" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>
      </svg>
    </button>
    <span v-if="liveSession && missingIndices.length" class="index-tile" role="status">
      <span>等待当日指数</span><small>{{missingIndices.join(' · ')}}</small>
    </span>
    <button v-if="turnover.count" type="button" class="index-tile volume-tile" @click="emit('open','sector','evolution')">
      <span>样本成交额 <small>{{turnover.count}} 只 · {{stamp?.clock}}</small></span>
      <b>{{amount(turnover.value)}} <em>板块演化 ↗</em></b>
    </button>
  </div>
  <IndexChartDialog v-if="chartIndex" :code="chartIndex.code" :name="chartIndex.name" :day="day" @close="chartIndex=null"/>
  <section class="overview-tape" aria-label="行业热点与连板股">
    <button type="button" class="tape-link" @click="emit('open','sector')" title="查看板块与竞价">
      <strong>{{ byPool ? '行业涨停数' : '行业涨幅中位' }} →</strong>
      <small :class="{'tape-warn':stale}" :title="stamp?.full">{{ clockLabel }}</small>
    </button>
    <div v-if="!rows.length" role="status" class="tape-empty">
      {{ error || (liveSession ? '等待全市场首份行情 · 每 5 秒查本地' : loading || ctx.moodFeed?.loading.value ? '读取行业行情…' : '当日暂无行业行情') }}
    </div>
    <div v-else class="tape-rows">
      <button v-for="r in rows" type="button" :key="r.name" class="tape-row"
        :title="byPool ? '查看行业涨停股' : '查看上涨占比与报价样本'"
        :aria-expanded="selected===r.name" @click="selected=selected===r.name?'':r.name">
        <span><strong>{{ r.name }}</strong>
          <b v-if="byPool" class="wb-up">{{ r.members.length }} 家</b>
          <b v-else :class="signed(r.median_change_pct)">{{ display(r.median_change_pct,'pct') }}</b>
        </span>
        <small v-if="byPool">{{ r.members[0].name }} · {{ r.members[0].code }}</small>
        <small v-else>{{ r.amount_count<r.count ? '已采' : '成交' }} <em>{{ display(r.turnover,'money','待核验') }}</em></small>
      </button>
    </div>
    <button v-if="leader" class="tape-leader" type="button" :title="'查看 '+leader.name+' 个股行情'" @click="stock(leader)">
      <span><strong>{{ leader.name }}</strong><b>{{ leader.limit_height }} 连板</b></span>
      <small>{{ leader.code }} · {{ leader.sector || '涨停池' }} ↗</small>
    </button>
    <div v-if="detail" class="tape-detail">
      <strong>{{ detail.name }}</strong>
      <template v-if="byPool">
        <button v-for="item in detail.members" :key="item.code" type="button" @click="stock(item)">{{ item.name }} {{ item.code }} ↗</button>
      </template>
      <template v-else>
        <span>上涨 {{ detail.up }} / {{ detail.count }} 家</span>
        <span>上涨占比 {{ display(detail.up_pct,'ratio','待核验') }}</span>
        <span>成交额覆盖 {{ detail.amount_count }} 家</span>
        <span v-if="feed.classification_day">行业分类 {{ feed.classification_day }}</span>
      </template>
    </div>
  </section>
</template>

<script setup>
import {computed, onUnmounted, ref, shallowRef, watch} from 'vue'
import axios from 'axios'
import {useWorkbenchContext, useLiveInterval, useChartOverlay} from './workbenchContext.js'
import {display, signed} from './marketPanelModel.js'
import {minuteSessionOpen, sourceStamp} from './marketFreshness.js'
import {amount,indexMinutePath,money,tone,signed as change,SESSION_MINUTES} from './studyViews.js'
import IndexChartDialog from './IndexChartDialog.vue'

const props=defineProps({day:{type:String,required:true}})
const emit=defineEmits(['open','stock'])
const ctx=useWorkbenchContext()
const feed=shallowRef(null), selected=ref(''), error=ref(''), loading=ref(false)
// 指数条带走独立请求（/api/workbench/index-strip）：行业行情慢/失败时，
// 四块指数磁贴不再跟着一起消失；失败保留上一次可用快照并短间隔重试。
const indexFeed=shallowRef(null)
const chartIndex=ref(null), hover=ref(null)
const {overlay:chartOverlay, toggleOverlay}=useChartOverlay()
const pickedIndex=computed(()=>chartOverlay.value?.kind==='index'?String(chartOverlay.value.code):'')
function pickIndex(r){ chartIndex.value={code:r.code,name:r.name} }
const CW=960, CH=220, PAD=10
let request, indexRequest
const liveSession=computed(()=>ctx.autoRefresh.value && minuteSessionOpen(ctx.session?.value,props.day,ctx.clockTick.value))

// The pool uses its own industry labels. Never attach a pool stock to a
// minute industry on the basis of a similar name.
const pool=computed(()=>{
  const snapshot=ctx.moodFeed?.snapshot.value
  if(snapshot?.day!==props.day || snapshot.status==='missing' ||
     snapshot.source_availability?.stockpool_limit_up?.present===false) return []
  const unique=new Map()
  for(const r of snapshot.limit_up || []){
    if(/^\d{6}$/.test(r.code) && r.name) unique.set(r.code,r)
  }
  return [...unique.values()].sort((a,b)=>(b.limit_height||0)-(a.limit_height||0))
})
const leader=computed(()=>pool.value.find(r=>Number.isInteger(r.limit_height) && r.limit_height>1))
const quotes=computed(()=>(feed.value?.items||[]).filter(r=>r.name && Number.isFinite(r.median_change_pct)))
const indices=computed(()=>(indexFeed.value?.indices||[]).filter(r=>r.day===props.day && Number.isFinite(r.points?.[r.at]))
  .map(r=>({...r,change:r.points[r.at],path:indexMinutePath(r.points)})))
const missingIndices=computed(()=>Object.entries({'000001':'上证指数','399001':'深证成指','399006':'创业板','899050':'北证50'})
  .filter(([code])=>!indices.value.some(r=>r.code===code)).map(([,name])=>name))
const turnover=computed(()=>{
  const priced=quotes.value.filter(r=>r.amount_count && Number.isFinite(r.turnover))
  return {count:priced.reduce((n,r)=>n+r.amount_count,0),value:priced.length?priced.reduce((n,r)=>n+r.turnover,0):null}
})
const byPool=computed(()=>!quotes.value.length && (!loading.value || feed.value!=null) && pool.value.some(r=>r.sector))
const rows=computed(()=>{
  if(!byPool.value) return quotes.value.slice(0,4)
  const groups=new Map()
  for(const item of pool.value){
    if(!item.sector)continue
    if(!groups.has(item.sector))groups.set(item.sector,{name:item.sector,members:[]})
    groups.get(item.sector).members.push(item)
  }
  return [...groups.values()].sort((a,b)=>b.members.length-a.members.length).slice(0,4)
})
const detail=computed(()=>rows.value.find(r=>r.name===selected.value))
const stamp=computed(()=>sourceStamp(feed.value?.updated_at))
const stale=computed(()=>!byPool.value && !!(error.value || ctx.marketFeed?.warning.value || feed.value?.freshness==='stale'))
const clockLabel=computed(()=>{
  if(byPool.value) return props.day.slice(5)+' · 涨停池'
  if(!stamp.value)return props.day.slice(5)
  return (stale.value?'滞后 · ':'')+stamp.value.clock
})
function stock(item){emit('stock',{code:item.code,name:item.name,day:props.day})}
async function load(){
  if(request || !ctx.calendarReady?.value)return
  const day=props.day, active=new AbortController()
  request=active
  loading.value=true
  try {
    const {data}=await axios.get('/api/workbench/market-minute-industries',{params:{day},signal:active.signal,timeout:9000})
    if(active.signal.aborted)return
    const at=sourceStamp(data?.updated_at)
    if(data?.day!==day || data.classification_day>day || (at && (at.date!==day || at.ms>Date.now())))throw Error('行情时间不符')
    if(liveSession.value && quotes.value.length && !data.items?.length){
      error.value='行业行情暂缺，保留上次截面'
      return
    }
    feed.value=data
    error.value=''
  }catch{
    if(!active.signal.aborted)error.value='行业行情暂不可读'
  }finally{
    if(request===active){request=null;loading.value=false}
  }
}
async function loadIndices(){
  if(indexRequest || !ctx.calendarReady?.value)return
  const day=props.day, active=new AbortController()
  indexRequest=active
  try {
    const {data}=await axios.get('/api/workbench/index-strip',{params:{day},signal:active.signal,timeout:20000})
    if(active.signal.aborted)return
    if(data?.day===day && (data.indices||[]).length)indexFeed.value=data
  }catch{
    // Retain the last dated strip. Missing tiles retry only in a visible live session.
  }finally{
    if(indexRequest===active)indexRequest=null
  }
}
watch([()=>props.day,()=>ctx.calendarReady?.value],()=>{
  request?.abort();request=null;indexRequest?.abort();indexRequest=null
  feed.value=null;indexFeed.value=null;error.value='';selected.value='';hover.value=null;chartIndex.value=null;loading.value=false
  load();loadIndices()
},{immediate:true})
watch(byPool,()=>{selected.value=''})
useLiveInterval(()=>{
  if(!liveSession.value)return
  if(!quotes.value.length)load()
  if(missingIndices.value.length)loadIndices()
},5000)
useLiveInterval(()=>{if(liveSession.value){load();loadIndices()}},60000)
onUnmounted(()=>{request?.abort();indexRequest?.abort()})
</script>

<style scoped>
.index-strip{display:grid;grid-auto-flow:column;grid-auto-columns:minmax(0,1fr);gap:8px;margin-bottom:10px;font-variant-numeric:tabular-nums}
.index-tile{display:grid;grid-template-columns:1fr auto;gap:3px 6px;align-items:center;padding:8px 12px;color:var(--text);background:var(--surface);border-radius:9px;border:1px solid var(--line);box-shadow:var(--card-shadow);font-size:13px;text-align:left;cursor:pointer;font-family:inherit}
.index-tile:hover,.index-tile.active{border-color:var(--accent)}
.index-tile span,.index-tile b{grid-column:1}
.index-tile b{font-size:16px;white-space:nowrap}
.index-tile em{font-style:normal;font-size:13px;margin-left:6px}
.index-tile small{font-size:12px;color:var(--text-2);margin-left:6px}
.index-tile svg{grid-column:2;grid-row:1/3;width:clamp(84px,11vw,190px);height:44px}
.index-tile .study-up{color:var(--up)}
.index-tile .study-down{color:var(--down)}
.live-dot{display:inline-block;width:6px;height:6px;margin-left:5px;border-radius:50%;background:var(--up);animation:live-pulse 2s ease-in-out infinite}
@keyframes live-pulse{50%{opacity:.35}}
.volume-tile{text-align:left;cursor:pointer;background:var(--surface-2)}
.volume-tile b{color:var(--teal)}
.volume-tile em{color:var(--accent)}
.volume-tile:hover{border-color:var(--accent)}
.index-detail{margin:-2px 0 10px;padding:10px 12px;background:var(--surface);border:1px solid var(--line);border-radius:10px;box-shadow:var(--card-shadow);font-variant-numeric:tabular-nums}
.index-detail header{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:6px}
.index-detail header strong{font-size:14px}
.index-detail header small{color:var(--text-2);font-size:12px}
.index-hover{margin-left:auto;font-size:13px;color:var(--text-2)}
.index-hover b{color:var(--text);margin:0 4px}
.index-hover em{font-style:normal}
.index-close{border:1px solid var(--line);background:var(--surface-2);color:var(--text-2);border-radius:6px;padding:2px 8px;font-size:12px;cursor:pointer}
.index-close:hover{color:var(--accent);border-color:var(--accent)}
.index-chart{width:100%;height:auto;display:block;cursor:crosshair}
.index-chart.study-up{color:var(--up)}
.index-chart.study-down{color:var(--down)}
.index-detail footer{display:flex;justify-content:space-between;font-size:11px;color:var(--text-2);margin-top:2px}
.index-note{margin:6px 0 0;font-size:12px;color:var(--warn)}
@media(max-width:960px){.index-strip{grid-auto-flow:row;grid-template-columns:repeat(2,minmax(0,1fr))}.index-tile{padding:8px;grid-template-columns:1fr}.index-tile b{font-size:14px}.index-tile em{font-size:12px;margin-left:2px}.volume-tile small{display:block;margin-left:0}}
@media(max-width:380px){.index-tile b{white-space:normal}.index-tile em{display:block;margin:0}}
.overview-tape{
  display:flex;flex-wrap:wrap;align-items:stretch;gap:8px;padding:8px;
  background:var(--surface);border:1px solid var(--line);border-radius:10px;box-shadow:var(--card-shadow);
  font-variant-numeric:tabular-nums;margin-bottom:12px;min-width:0
}
.overview-tape button{
  display:grid;gap:4px;align-content:center;text-align:left;min-width:0;max-width:100%;font-size:14px;
  min-height:36px;padding:8px 12px;background:var(--surface-2);color:var(--text);
  border:1px solid transparent;border-radius:8px;cursor:pointer;line-height:1.35
}
.overview-tape .tape-link{background:transparent;color:var(--accent)}
.overview-tape .tape-leader{background:var(--violet-soft);min-width:150px;max-width:200px}
.tape-leader b{color:var(--violet)}
.tape-rows,.tape-empty{flex:1 1 0;min-width:0;align-content:center}
.tape-rows{display:grid;gap:8px;grid-template-columns:repeat(4,minmax(0,1fr))}
.overview-tape button:is(:hover,:focus-visible,[aria-expanded=true]){border-color:var(--accent);background:var(--accent-soft)}
.overview-tape button span{display:flex;align-items:center;justify-content:space-between;gap:6px;min-width:0}
.overview-tape :is(strong,small){white-space:nowrap;text-overflow:ellipsis;overflow:hidden}
.overview-tape b{white-space:nowrap}
.overview-tape small,.tape-empty,.tape-detail{font-size:12px;color:var(--text-2)}
.overview-tape em{font-style:normal;color:var(--teal)}
.overview-tape .tape-warn{color:var(--warn)}
.tape-detail{flex:1 1 100%;display:flex;align-items:center;gap:8px 16px;flex-wrap:wrap;padding:8px;background:var(--surface-2);border-radius:8px}
.tape-detail strong{color:var(--text)}
.tape-detail button{color:var(--accent);font-size:13px;padding:4px 8px;border-color:var(--line)}
@media(max-width:1180px){
  .tape-rows,.tape-empty{flex-basis:100%;order:2}
  .tape-detail{order:3}
  .overview-tape .tape-leader{margin-left:auto}
  .overview-tape button{padding:6px 8px}
}
@media(max-width:700px){
  .tape-rows{grid-template-columns:repeat(2,minmax(0,1fr))}
  .overview-tape button{font-size:13px}
  .overview-tape .tape-leader{min-width:0;max-width:55%}
}
</style>
