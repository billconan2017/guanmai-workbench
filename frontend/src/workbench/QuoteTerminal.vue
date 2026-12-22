<template><section ref="root" class="quote-terminal" aria-label="股票行情图">
  <div class="chart-toolbar">
    <div v-if="calendar" class="chart-scope" aria-label="K线截止日期">
      <button type="button" :aria-pressed="view==='latest'" @click="cutoffMode='latest'">后续走势 · 至最新</button>
      <button type="button" :aria-pressed="view==='asof'" @click="cutoffMode='asof'" title="仅按交易日截断，包含当日已收盘K线">截至所选日</button>
      <button type="button" :aria-pressed="view==='signal'" @click="cutoffMode='signal'">信号日前</button>
    </div>
    <div v-else class="chart-scope" aria-label="行情日期范围">
      <button type="button" :aria-pressed="scope==='latest'" @click="minuteScope='latest'">最新行情</button>
      <button type="button" :aria-pressed="scope==='history'" @click="minuteScope='history'">历史行情</button>
    </div>
    <label class="chart-date"><input type="date" aria-label="图表交易日" :max="today" :value="calendar?selectedDay:chartDay" @change="chooseDay"></label>
  </div>
  <nav class="period-tabs" aria-label="图表周期"><button v-for="[id,label] in periods" :key="id" type="button" :aria-pressed="period===id" @click="period=id">{{label}}</button></nav>
  <div class="quote-context"><ChartQuote :code="code" :day="chartDay" :enabled="autoLive && scope==='latest'" @update="onQuote"/>
    <div v-if="calendar && (period==='day' || payload?.history_archive || archiveRange)" class="history-versions" aria-label="日线复权版本">
      <button type="button" :aria-pressed="!archiveRange && !useFuyao" @click="archiveRange=false;fuyaoRange=false">最新序列</button>
      <button v-if="period==='day'" type="button" :aria-pressed="useFuyao" @click="archiveRange=false;fuyaoRange=true">同花顺十年 · 不复权</button>
      <button v-if="payload?.history_archive || archiveRange" type="button" :aria-pressed="archiveRange" @click="fuyaoRange=false;archiveRange=true">早期档案 {{payload?.history_archive?.start?.slice(0,4) || payload?.start?.slice(0,4)}} 起</button>
    </div>
  </div>
  <h3 v-if="referenceDay" class="chart-reference-title">{{referenceTitle}}</h3>
  <p v-if="retryInterval" class="chart-retry-note" role="status">{{retryWindowLabel(retryInterval)}}</p>
  <div v-if="lastTrend && !live" class="chart-last">
    <strong>{{lastTrend.c.toFixed(2)}}</strong>
    <span v-if="model.base>0" :class="lastTrend.c>model.base?'wb-up':lastTrend.c<model.base?'wb-down':''">{{percentageLabel(lastTrend.c,model.base)}}</span>
    <time>{{lastTrend.source_at?.slice(11,19) || latestMinute?.slice(11)}} {{payload?.through_day && payload.through_day!==chartDay?'历史参考':'分时末价'}}</time>
  </div>
  <div v-if="payload" class="quote-key">
    <span v-if="trend" class="key-price">价格</span><span v-if="trend && hasAvg" class="key-avg">分时均价</span>
    <template v-if="!trend"><span class="ma5">MA5</span><span class="ma10">MA10</span><span class="ma20">MA20</span><span class="ma60">MA60</span></template>
    <small v-if="trend && model.base>0">{{period==='five'?'首日昨收':'昨收'}} {{model.base.toFixed(2)}}</small>
    <small v-else>{{({n:'不复权',f:'前复权',b:'后复权'})[payload.adjustment]||payload.adjustment||'不复权'}}</small>
    <small v-if="useFuyao && payload.items?.length">同花顺 · {{payload.items.length}} 根 · 至 {{payload.end}}</small>
    <small v-else-if="!trend && payload?.as_of" :title="payload.src_chain?.join(' · ')">截至 {{payload.as_of.slice(0,16)}}</small>
    <small v-if="!trend && payload?.degraded" class="wb-amber">原生分钟不足 · 仅供看图</small>
    <small v-if="payload.unverified_days?.length" class="wb-amber">{{payload.unverified_days.join('、')}} 分钟与日线不符 · 待复核</small>
    <small v-if="trend && !referenceDay && payload.stale" class="wb-amber">沿用上次行情</small>
    <small v-if="history" class="wb-amber">{{history.reason}} · {{chartDay}} 已完成 {{payload.current_count}} 根 · 仅展示 {{history.day}} 的 {{history.items.length}} 根</small>
    <small v-if="isFiveReference" class="wb-amber">参考行情 · {{payload.display_history.reason || payload.display_history.day}}</small>
    <small v-if="period==='five' && payload.status==='partial'" class="wb-amber">本地行情自 {{payload.available_from || '尚无可用日期'}}<template v-if="missingDays.length"> · 缺 {{missingDays.join('、')}}</template></small>
    <small v-if="period==='trend' && model.bars.size===1" class="wb-amber">仅 1 个价格点，暂无曲线</small>
    <small v-if="period==='trend' && trendGap" class="wb-amber"
      :title="payload.days[0].missing_times.join('、')">{{trendGap}}</small>
    <small v-else-if="derived && payload.gaps?.count" class="wb-amber">缺 {{payload.gaps.count}} 根 · 见数据口径</small>
    <small v-else-if="payload.gaps?.count" class="wb-amber">缺 {{payload.gaps.count}} 项</small>
    <small v-if="derived">{{ payload.period===period ? '本地聚合' : '完整 5 分钟线合成' }}</small>
    <small v-if="calendar && view!=='latest'" title="仅按交易日期裁切，可能包含后来修订的行情">收盘截断 · 非时点回放</small>
    <small v-if="calendar && !useFuyao && payload.start && payload.end">归档 {{payload.start}} 至 {{payload.end}}</small>
    <small v-if="calendar && !useFuyao && payload.archive_selected">独立前复权档案</small>
    <small v-if="calendar && payload.signed_adjusted_prices">早期数值为前复权价格</small>
    <small v-if="trend && latestMinute">行情至 {{period==='five'?latestMinute:latestMinute.slice(11)}}</small>
    <small v-if="trend && payload?.days?.some(d=>d.source?.includes('liangmai_rechecked'))" title="量脉分钟线已与同花顺不复权日线核对，仅作历史图表参考">量脉 · 盘后复核</small>
    <small v-if="forming4h" class="forming-four"><i aria-hidden="true"/>进行中 · 截至 {{forming4h.asof.slice(11,19)}}<template v-if="forming4h.completed_hours"> · {{forming4h.completed_hours}} / 4 小时</template></small>
    <small v-else-if="model.bars.size && !trend && !useFuyao">{{model.bars.size}} 根</small>
    <b v-if="period==='day' && lastBar?.provisional" class="forming-note">{{dayPhase}} · {{lastBar.asof?.slice(11,19)}}</b>
    <b v-if="period==='5m' && lastBar?.closing_pending" class="wb-amber" role="status">收盘撮合待核 · 末根为采样价</b>
    <b v-else-if="derived && payload?.closing_pending" class="wb-amber" role="status">收盘撮合待核 · 末根暂不合成</b>
  </div>
  <div v-if="period==='5m' && model.provenance?.holes?.length" class="repeat-hole" role="status">
    <b>原始快照缺口</b> <span v-for="h in model.provenance.holes" :key="h.start">{{h.start.slice(11,16)}}–{{h.end.slice(11,16)}} · 前值延续 {{h.minutes}} 分钟</span>
  </div>
  <small v-if="period==='5m' && model.provenance?.status==='unavailable'" class="wb-amber">分钟来源暂不可核验</small>
  <MarketChart v-if="model.bars.size || model.provenance?.points?.some(p=>p.quality==='repeat')" :key="identity" :period="period" :model="model" :code="code" :day="history?.day||chartDay" :signal-day="selectedDay!==chartDay?selectedDay:undefined" :cutoff="historicalSignal?chartDay:undefined" :preferred-at="history || isFiveReference?undefined:preferredAt" :confirm-time="history || chartDay!==day?undefined:confirmTime"/>
  <LoadingSkeleton v-else-if="loading || (!error && payload?.status==='warming')" :label="'正在读取'+label+(retryCount?'（已重试'+retryCount+'次）':'')+'…'"/>
  <EmptyState v-else :title="error || streamNotice || (payload?.history_pending && payload.status!=='calendar_unknown' ? '该周期仍在补齐分钟数据' : emptyLabel)" class="quote-empty"><button type="button" class="wb-button small" @click="refreshChart">重试</button></EmptyState>
  <small v-if="(error || streamNotice) && model.bars.size" class="wb-amber" role="status">{{error || streamNotice}} <button type="button" class="wb-button small" @click="refreshChart">重试</button></small>
  <details v-if="payload" class="quote-source"><summary>数据口径</summary>
   <template v-if="trend">
    <p v-for="s in payload.days" :key="s.day">{{s.day}} · {{s.interval}}分钟 · {{s.items.length}} 个价格点<span v-if="s.missing_times?.length"> · 缺 {{s.missing_times.length}} 个</span> · {{s.source||s.source_api||'量脉分钟行情'}}</p>
    <p v-if="sampledMinutes">含 {{sampledMinutes}} 个报价点，仅显示价格</p>
    <DerivedMetrics v-if="period==='trend'" :chart="payload.days?.[0]"/>
   </template>
   <p v-else-if="useFuyao">同花顺 · 不复权 · {{payload.items?.length}} 根 · {{payload.start}} 至 {{payload.end}} · 仅供图表参考</p>
   <DailyChartDetails v-else-if="period==='day'" :metadata="payload"/>
   <p v-else-if="calendar">截至 {{payload.end||'—'}} 已收录 · 原生核对 {{payload.native_verified||0}} 根 · 未完整周期 {{payload.partial_periods?.length||0}} 个</p>
   <template v-else-if="derived">
    <p>{{payload.note || '按交易时段聚合，午休不跨桶。'}}</p>
    <p v-if="payload.input_sources?.length">来源 · {{payload.input_sources.join('、')}}</p>
    <p v-for="(times,end) in payload.missing_inputs" :key="end">{{end.slice(0,16)}} · 缺有效 5 分钟线 {{times.map(t=>t.slice(11,16)).join('、')}}</p>
   </template>
   <p v-else>{{payload.note || '交易时长按上海交易时段计算，午休不计入。'}} · 缺 {{payload.missing_times?.length||0}} 根</p>
  </details>
</section></template>
<script setup>
import {useWorkbenchContext} from './workbenchContext.js'
import {computed,defineAsyncComponent,ref,shallowRef,onMounted,onBeforeUnmount,watch} from 'vue'
import axios from 'axios'
import {connectIntraday,chartFromSnapshot,trendFrame,recordQuote,displayQuotes,trendGapLabel} from './localIntraday.js'
import {minuteSessionOpen} from './marketFreshness.js'
import {percentageLabel} from './chartScale.js'
import {coverageStart,referenceLabel} from './chartReference.js'
import {createPeriodReadWindow,retryWindowLabel} from './periodReadWindow.js'
import EmptyState from './EmptyState.vue'
import ChartModuleError from './ChartModuleError.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import ChartQuote from './ChartQuote.vue'
import DailyChartDetails from './DailyChartDetails.vue'
import DerivedMetrics from './DerivedMetrics.vue'
import {periods,isTrend,isCalendar,tradingDate,plotData,displayHistory} from './chartPeriods.js'
import {archivePeriod,decodeBars} from './localBars.js'
import {calendarFrame,derivedPeriod,intervalFrame,requestPeriod} from './chartIntervals.js'
// The home screen has no chart until a symbol is opened.
const MarketChart=defineAsyncComponent({loader:()=>import('./MarketChart.vue'),loadingComponent:LoadingSkeleton,errorComponent:ChartModuleError,delay:200,timeout:15000})
const {readOnly:contextReadOnly,autoRefresh,session,clockTick}=useWorkbenchContext()
const readOnly=computed(()=>props.archiveOnly || contextReadOnly.value)
const autoLive=computed(()=>!readOnly.value && autoRefresh.value)
const props=defineProps({code:String,day:String,archiveOnly:Boolean,preferredAt:String,confirmTime:String,initial:{type:String,default:'trend'},revision:Number})
const emit=defineEmits(['quote','view'])
const root=ref(null),visible=ref(false),period=ref(props.initial)
const minuteScope=ref(readOnly.value?'history':'latest'),selectedDay=ref(props.day),cutoffMode=ref('latest'),archiveRange=ref(false)
const fuyaoRange=ref(false)
const useFuyao=computed(()=>period.value==='day' && fuyaoRange.value)
const trend=computed(()=>isTrend(period.value)),calendar=computed(()=>isCalendar(period.value))
const derived=computed(()=>derivedPeriod(period.value))
const trendGap=computed(()=>payload.value?.days?.[0]?trendGapLabel(payload.value.days[0]):'')
const basePeriod=computed(()=>requestPeriod(period.value))
const scope=computed(()=>calendar.value?(cutoffMode.value==='latest'?'latest':'history'):minuteScope.value)
const today=computed(()=>session?.value?.today || tradingDate())
const chartDay=computed(()=>scope.value==='history'?selectedDay.value:(session?.value?.state==='closed'?session.value.display_date || today.value:today.value))
const view=computed(()=>scope.value==='latest'?'latest':calendar.value?cutoffMode.value:'signal')
const historicalSignal=computed(()=>calendar.value && view.value==='signal')
const response=shallowRef(null),stream=shallowRef(null),quote=shallowRef(null),loading=ref(false),error=ref(''),retryCount=ref(0)
const streamNotice=ref('')
const pendingQuotes=shallowRef([])
const payload=computed(()=>{
 if(period.value==='trend'){
   const frame=trendFrame(response.value,stream.value,chartDay.value)
   return useStream()?displayQuotes(frame,pendingQuotes.value,props.code,chartDay.value):frame
 }
 if(calendar.value)return calendarFrame(response.value,view.value,chartDay.value)
 if(response.value?.period===period.value && derived.value)return response.value
 return intervalFrame(response.value,period.value,chartDay.value)
})
function chooseDay(event){
 const value=event.target.value
 if(!/^\d{4}-\d{2}-\d{2}$/.test(value)||value>today.value){event.target.value=calendar.value?selectedDay.value:chartDay.value;return}
 selectedDay.value=value;minuteScope.value='history'
 if(calendar.value && cutoffMode.value==='latest')cutoffMode.value='asof'
}
watch(()=>[props.day,readOnly.value],()=>{minuteScope.value=readOnly.value?'history':'latest';selectedDay.value=props.day;cutoffMode.value='latest'})
watch(()=>props.code,()=>{archiveRange.value=false;fuyaoRange.value=false},{flush:'sync'})
const live=computed(()=>{
 const q=quote.value
 if(!q || q.code!==props.code || q.day!==chartDay.value)return null
 const hasPrices=row=>[row?.price,row?.prev_close,row?.open,row?.high,row?.low].every(n=>Number.isFinite(n) && n>0)
 if(q.state==='fresh' && hasPrices(q))return q
 const saved=q.chart_snapshot
 return saved?.code===props.code && saved.day===q.day && saved.state==='archived' && hasPrices(saved) ? saved:null
})
const isFiveReference=computed(()=>period.value==='five' && payload.value?.display_history?.display_only)
const missingDays=computed(()=>payload.value?.gaps?.missing_days || [])
const forming4h=computed(()=>period.value==='4h' && payload.value?.forming?.asof && payload.value.forming.complete===false && payload.value.forming.c>0 ? payload.value.forming : null)
const history=computed(()=>displayHistory(payload.value,period.value,chartDay.value))
const model=computed(()=>plotData(payload.value,period.value,scope.value==='latest'?live.value:null,chartDay.value,today.value))
const referenceDay=computed(()=>{
 if(calendar.value || !model.value.bars.size)return ''
 const day=history.value?.day || payload.value?.through_day
 return day && day<chartDay.value ? day : ''
})
const sessionsApart=ref(null),retryInterval=ref(0)
const referenceTitle=computed(()=>referenceLabel(referenceDay.value,sessionsApart.value))
watch([()=>props.code,referenceDay,chartDay],async ([code,reference,selected],_,onCleanup)=>{
 sessionsApart.value=null
 const start=coverageStart(reference,selected)
 if(!start)return
 const controller=new AbortController()
 onCleanup(()=>controller.abort())
 try{
   const {data}=await axios.get('/api/workbench/history-coverage/'+code,{params:{start,end:selected},signal:controller.signal,timeout:5000})
   if(!controller.signal.aborted && data.start===start && data.end===selected &&
      Number.isInteger(data.expected) && Number.isInteger(data.pre_listing_days)){
     sessionsApart.value=data.expected+data.pre_listing_days
   }
 }catch{ /* The displayed source date remains visible if the local calendar cannot be verified. */ }
},{flush:'sync'})
const sampledMinutes=computed(()=>{
 if(period.value!=='trend')return 0
 return payload.value?.days?.[0]?.items?.filter(b=>b.price_kind==='sampled_quote').length || 0
})
const latestMinute=computed(()=>trend.value ? model.value.dates.findLast(t=>model.value.bars.has(t)) : null)
const lastTrend=computed(()=>latestMinute.value && model.value.bars.get(latestMinute.value))
const hasAvg=computed(()=>trend.value && payload.value?.days?.some(s=>s.items.some(b=>Number.isFinite(b.avg_price))))
const lastBar=computed(()=>model.value.bars.get(model.value.dates.at(-1)))
const dayPhase=computed(()=>({break:'午间暂收',closed:'待收盘日线核对'})[lastBar.value?.session] || '日K形成中')
const emptyLabel=computed(()=>useFuyao.value?'同花顺该区间暂无归档日线':period.value==='five' && payload.value && !['warming','pending','calendar_unknown'].includes(payload.value.status) ?
  (payload.value.available_from?'本地五日分时自 '+payload.value.available_from+' 起有记录，所选区间缺分钟数据':'所选区间暂无本地分钟行情') : ({warming:'正在补齐行情…',closed:'所选日期休市',calendar_unknown:'交易日历未确认',pending:'等待采集第一根行情',missing:'暂无已核验的本地分时',stale:'等待补齐行情'}[payload.value?.status]||'此区间暂无可核验行情'))
const label=computed(()=>periods.find(p=>p[0]===period.value)?.[1])
const networkKey=computed(()=>[props.code,chartDay.value,period.value,view.value,readOnly.value,archiveRange.value,useFuyao.value].join('/'))
const identity=computed(()=>networkKey.value+'/'+period.value+'/'+selectedDay.value)
let mounted=false,observer,refreshAfter=0,localChannel,localKey
const reads=createPeriodReadWindow({
 visible:()=>mounted && visible.value && !document.hidden,
 retry:count=>{retryCount.value=count;readPeriod()},
 expired:()=>{retryInterval.value=0;loading.value=false;error.value='分钟数据补齐超时，请点重试'}
})
function useStream(){return autoLive.value && period.value==='trend' && scope.value==='latest' && chartDay.value===today.value}
const streamSession=computed(()=>minuteSessionOpen(session?.value,chartDay.value,clockTick?.value ?? Date.now()))
function resume(){
 localDelivery()
 reads.schedule()
 if(!visible.value || document.hidden)return
 if(!response.value || (autoLive.value && Date.now()>=refreshAfter))readPeriod()
}
function localDelivery(force=false){
 const active=useStream() && visible.value && !document.hidden && props.code && chartDay.value
 const key=active?identity.value:''
 if(localChannel && localKey===key){
   localChannel.setLive(streamSession.value)
   if(force)localChannel.refresh()
   return
 }
 localChannel?.close();localChannel=null;localKey=key;streamNotice.value=''
 if(!active)return
 localChannel=connectIntraday(props.code,chartDay.value,data=>{
   if(localKey!==key)return
   if(data.rows.length || data.removed?.length){
     stream.value=chartFromSnapshot(data)
     if(data.rows.length && (!response.value || response.value.through_day!==chartDay.value))readPeriod()
   }
 },msg=>{if(localKey===key)streamNotice.value=msg},streamSession.value)
}
function refreshChart(){reads.reset();retryInterval.value=0;retryCount.value=0;localDelivery(true);return readPeriod()}
async function readPeriod(){
 if(!mounted || !props.code || !chartDay.value)return
 const controller=reads.begin(),key=networkKey.value
 if(!controller)return
 loading.value=true;error.value=''
 try{
   const archive=archivePeriod(period.value)
   const signal=controller.signal
   let data
   if(useFuyao.value){
     const result=await axios.get('/api/workbench/fuyao/daily/'+props.code,{
       params:{end:view.value==='latest'?undefined:chartDay.value},signal,timeout:8000})
     data=result.data
   }else if(archive && !archiveRange.value && chartDay.value<today.value){
     try{
       const res=await axios.get('/api/workbench/kline/'+props.code,{params:{
         day:chartDay.value,period:archive,terminal:true,view:view.value,
         sessions:['5m','15m','30m'].includes(archive)?5:1
       },signal,timeout:8000})
       const packet=decodeBars(res.data)
       if(packet.items?.length)data=packet
     }catch(e){if(signal.aborted)throw e}
   }
   if(!data && !useFuyao.value){
     const result=await axios.get('/api/workbench/chart-period/'+props.code,{params:{day:chartDay.value,
       period:basePeriod.value,view:view.value,history:calendar.value&&archiveRange.value?'archive':undefined},signal,timeout:45000})
     data=result.data
   }
   if(key!==networkKey.value || !reads.owns(controller))return
   const hasRows=data.items?.length || displayHistory(data,period.value,chartDay.value) || data.forming || data.days?.some(s=>s.items?.length)
   if(data.status==='warming'){
     if(!payload.value || !model.value.bars.size)response.value=data
   }else if(!hasRows && model.value.bars.size){
     error.value=data.status==='calendar_unknown'?'交易日历未确认':'更新暂缺，保留上次行情'
   }else{
     response.value=data
   }
   if(data.history_pending || data.status==='warming' || (['partial','pending'].includes(data.status) && data.retry_after>0)){
     retryInterval.value=Math.max(1,Number(data.retry_after)||2)
     reads.wait(retryInterval.value*1000)
   }else{reads.finish();retryInterval.value=0;retryCount.value=0}
 }catch{
   if(reads.owns(controller)){retryInterval.value=0;reads.finish();error.value='该周期读取失败'}
 }finally{
   if(reads.release(controller)){
     loading.value=false
     refreshAfter=Date.now()+(trend.value?30000:calendar.value?300000:60000)
     warmSiblings()
   }
 }
}
// THS/EM-style instant period switching: after the current period lands, warm the
// sibling periods server-side (local-only, fire-and-forget) so the next tab is a cache hit.
let warmKey='',warmAt=0
function warmSiblings(){
 if(!mounted||readOnly.value||useFuyao.value||!props.code||!chartDay.value)return
 const key=props.code+'/'+chartDay.value
 if(warmKey===key&&Date.now()-warmAt<120000)return
 warmKey=key;warmAt=Date.now()
 const others=periods.map(p=>p[0]).filter(p=>!derivedPeriod(p)&&p!==basePeriod.value&&p!=='trend'&&p!=='five')
 axios.get('/api/workbench/chart-warm/'+props.code,{params:{day:chartDay.value,periods:others.join(',')},timeout:8000}).catch(()=>{})
}
function onQuote(q){
 quote.value=q;emit('quote',q)
 if(useStream() && streamSession.value)pendingQuotes.value=recordQuote(pendingQuotes.value,q,props.code,chartDay.value)
 if(!useFuyao.value && autoLive.value && period.value!=='trend' && q && !historicalSignal.value && (q.active || q.session==='break' || q.session==='closed') && Date.now()>=refreshAfter)readPeriod()
}
function resetChart(){
 pendingQuotes.value=[]
 reads.reset();retryInterval.value=0;retryCount.value=0;refreshAfter=0
 localChannel?.close();localChannel=null;localKey=null
 response.value=null;stream.value=null;error.value='';loading.value=false;quote.value=null
 if(mounted){readPeriod();localDelivery()}
}
watch(networkKey,resetChart)
watch(view,v=>emit('view',v))
watch(()=>props.revision,refreshChart)
watch(visible,resume)
watch(streamSession,()=>{if(mounted)localDelivery()})
watch(autoRefresh,()=>{if(!autoLive.value)quote.value=null;resume()})
onMounted(()=>{
 mounted=true
 // Explicitly opened historical charts read immediately, even before the first intersection callback.
 readPeriod()
 observer=new IntersectionObserver(entries=>{visible.value=entries[0].isIntersecting},{rootMargin:'80px'})
 observer.observe(root.value);document.addEventListener('visibilitychange',resume)
})
onBeforeUnmount(()=>{
 mounted=false;reads.reset();localChannel?.close();localKey=null
 loading.value=false
 observer?.disconnect();document.removeEventListener('visibilitychange',resume)
})
</script>
<style scoped>
.quote-terminal{min-width:0;background:var(--surface);border:1px solid var(--line);border-radius:5px;padding:8px 12px 7px;color:var(--text)}
.chart-reference-title,.chart-retry-note{margin:6px 0;color:var(--warn);font-size:14px}.chart-retry-note{font-size:13px}
.chart-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 6px}
.chart-scope{display:inline-flex;gap:2px;padding:2px;flex-wrap:wrap;background:var(--surface-2);border:1px solid var(--line);border-radius:8px}
.chart-scope button{background:transparent;color:var(--text-2);padding:4px 10px;border:0;border-radius:6px;font-size:13px;min-height:32px}
.chart-scope button[aria-pressed=true]{color:var(--accent);font-weight:700;background:var(--accent-soft)}
.chart-date input,.chart-toolbar select{max-width:100%;font-size:13px;border:1px solid var(--line);border-radius:6px;padding:5px 8px;background:var(--surface-2);color:var(--text);min-height:36px}
.chart-date{margin-inline-start:auto}.forming-note{color:var(--warn);font-size:12px}
.chart-last{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;font-variant-numeric:tabular-nums}.chart-last strong{font-size:19px}.chart-last time{font-size:12px;color:var(--text-2)}
.history-versions{display:flex;flex-wrap:wrap;gap:4px;margin:4px 0}.history-versions button{font-size:12px;padding:3px 8px;color:var(--text-2);background:var(--surface);border:1px solid var(--line);border-radius:6px}.history-versions button[aria-pressed=true]{color:var(--accent);background:var(--accent-soft)}
.period-tabs{display:flex;flex-wrap:wrap;border-bottom:1px solid var(--line);gap:1px}
.period-tabs button{border:0;border-bottom:2px solid transparent;background:transparent;border-radius:0;color:var(--text-2);font:inherit;font-size:13px;line-height:1;padding:11px 8px;cursor:pointer}
.period-tabs button[aria-pressed=true]{color:var(--accent);border-color:var(--accent);font-weight:700;background:var(--accent-soft)}
.quote-context,.quote-key{display:flex;gap:12px;align-items:center;flex-wrap:wrap;font-variant-numeric:tabular-nums}.quote-context{justify-content:space-between}.quote-context select{font:inherit;font-size:12px;color:var(--text-2);background:var(--surface-2);border:1px solid var(--line)}
.quote-key{font-size:12px;margin:6px 0 2px}.quote-key small,.quote-source{color:var(--text-2)}.quote-key span:before{content:'';display:inline-block;width:10px;border-top:2px solid;margin-right:3px;vertical-align:middle}
.quote-source{font-size:12px;margin-top:6px}.quote-empty{min-height:170px;display:flex;align-items:center;justify-content:center;gap:8px;color:var(--text-2)}.quote-source p{margin:.3em 0}.forming-four{display:inline-flex;align-items:center;gap:5px;color:var(--warn)}.forming-four i{width:14px;height:10px;border:2px dashed currentColor}
@media(max-width:660px){
 .period-tabs{display:grid;grid-template-columns:repeat(6,minmax(0,1fr))}
 .period-tabs button:nth-child(2){grid-column:span 2}
 .period-tabs button{padding:8px 2px;font-size:13px}
 .quote-terminal{padding-inline:6px}.chart-scope button{padding-inline:8px}
 .chart-date input{max-width:140px}.quote-key{gap:3px 8px}
}
</style>

<style scoped>
.repeat-hole{display:flex;align-items:center;gap:4px 12px;flex-wrap:wrap;padding:8px 12px;border-inline-start:3px solid var(--warn);background:var(--warn-soft);color:var(--warn);font-size:12px}
</style>
