<template>
  <section class="market-panel live-market-views" :data-panel-context="page" :data-window="windowKey" :data-source-day="directArchive?archiveDay:(page==='sector'?day:shown?.day)">
    <header class="view-bar">
      <nav class="mp-tabs" aria-label="行情时间窗口">
        <button type="button" :aria-pressed="windowKey==='intraday'" :class="{selected:windowKey==='intraday'}"
          :disabled="!canShowToday" :title="canShowToday?'查看当日交易时段':'当前为归档时段'" @click="pickWindow('intraday')">盘中实时</button>
        <button type="button" :aria-pressed="windowKey==='archive'" :class="{selected:windowKey==='archive'}"
          @click="pickWindow('archive')">收盘归档</button>
        <button v-if="page==='sector'" type="button" :aria-pressed="evolution" :class="{selected:evolution}" @click="panel='evolution'">板块演化</button>
      </nav>
      <button v-if="evidenceDay && !evolution" type="button" class="wb-button" @click="emit('source',sourceLink[0],evidenceDay)">{{evidenceDay.slice(5)}} {{sourceLink[1]}} ↗</button>
      <span v-if="page==='dragon' && intraday && session?.state==='open'" class="window-tag">今日榜单 18:40 后生成</span>
      <button v-if="page==='dragon' && intraday && session?.state==='open'" class="wb-button" type="button" @click="emit('screen')">今日涨停 / 异动 → 标的工作台</button>
    </header>

    <MinuteIndustryFlow v-if="page==='capital' && intraday && canShowToday" :day="day" :auto-refresh="autoRefresh"/>
    <EmptyState v-if="mode==='live' && !session && sessionError" compact title="交易日历暂时无法读取" detail="可重新核对交易时段，或选择历史日期查看归档。">
      <button type="button" class="wb-button" @click="ctx.refreshSession()">重读交易日历</button>
      <button v-if="previous" type="button" class="wb-button" @click="emit('archive-day',previous)">查看 {{ previous }} 归档</button>
    </EmptyState>
    <LoadingSkeleton v-else-if="mode==='live' && !session" label="正在读取交易日历…"/>
    <SectorEvolution v-else-if="evolution" :day="day" @stock="emit('stock',$event)" @archive-day="emit('archive-day',$event)"/>
    <template v-else-if="directArchive">
      <p v-if="archiveDay && archiveDay!==day" class="view-caption">最近收盘交易日 {{ archiveDay }}</p>
      <MarketPanel v-if="archiveDay" :key="page+'-'+archiveDay" :page="page" :day="archiveDay" mode="review"
        :auto-refresh="false" @sector-view="sectorView=$event" @stock="emit('stock',$event)" @archive-day="emit('archive-day',$event)"/>
      <EmptyState v-else compact title="缺少可用归档日期" detail="可在日期选择器中选择历史交易日。"/>
    </template>

    <LiveSectorBoard v-else-if="page==='sector' && intraday && canShowToday" :day="day" :auto-refresh="autoRefresh" @stock="emit('stock',$event)"/>
    <template v-else-if="page!=='sector' && (canShowToday || !intraday || shown)">
      <div v-if="shown && shown.day!==day" class="view-fallback">
        <div><strong>{{ shown.day===previous?'上一交易日':'最近可用交易日' }} {{ shown.day }} 归档</strong>
          <small v-if="!intraday">{{ day }} 收盘归档尚未取得</small>
          <small v-else-if="page==='capital'">{{ day }} 暂无可核验的盘中资金截面</small>
        <small v-else-if="page==='monitor'">{{ day }} 暂无可核验的盘中监控截面</small>
          <small v-else>上榜明细按当日，营业部排名按近五个交易日。</small></div>
        <button type="button" class="wb-button" @click="emit('archive-day',shown.day)">切到 {{ shown.day }} 复盘</button>
      </div>
      <p v-if="readError" class="view-caption" role="status">{{ readError }}
        <button type="button" class="wb-button" @click="refresh()">重新读取</button></p>
      <MarketPanel v-if="shown" :page="page" :day="shown.day" :mode="intraday && shown.day===day?'live':'review'"
        :auto-refresh="false" :provided-feed="shown" :provided-loading="pending" @recheck="refresh" @stock="emit('stock',$event)" @archive-day="emit('archive-day',$event)"/>
      <LoadingSkeleton v-else-if="pending || (!previous && !finished)" label="正在核对可用快照…"/>
      <EmptyState v-else compact :title="['capital','monitor'].includes(page)?'盘中数据与前期归档均暂无可核验记录':'暂无可核验的前期榜单'"
        detail="可切至收盘归档或选择历史日期。"><button type="button" class="wb-button" @click="refresh()">重新读取</button></EmptyState>
    </template>
    <EmptyState v-else compact title="休市 · 盘中数据服务已结束">
      <button type="button" class="wb-button" @click="chosen='archive'">查看收盘归档</button>
    </EmptyState>
  </section>
</template>

<script setup>
import {computed,onUnmounted,ref,shallowRef,watch} from 'vue'
import axios from 'axios'
import {completedDay,hasPanelData,isClosingPanel,olderPartitions,panelWindow} from './intradayViews.js'
import {useLiveInterval,useWorkbenchContext} from './workbenchContext.js'
import MarketPanel from './MarketPanel.vue'
import SectorEvolution from './SectorEvolution.vue'
import {usePanel} from './studyViews.js'
import LiveSectorBoard from './LiveSectorBoard.vue'
import MinuteIndustryFlow from './MinuteIndustryFlow.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import EmptyState from './EmptyState.vue'

const props=defineProps({page:{type:String,required:true},day:{type:String,required:true},mode:{type:String,required:true},autoRefresh:{type:Boolean,default:true}})
const emit=defineEmits(['stock','archive-day','screen','source'])
const ctx=useWorkbenchContext(), session=computed(()=>ctx.session?.value)
const sessionError=computed(()=>ctx.sessionError?.value)
const previous=computed(()=>ctx.mood?.value?.day===props.day ? ctx.mood.value.previous_day : null)
const chosen=ref(null), now=ref(Date.now())
const defaultWindow=computed(()=>panelWindow(props.day,props.mode,session.value,now.value))
const panel=usePanel('')
const evolution=computed(()=>props.page==='sector' && panel.value==='evolution')
function pickWindow(value){
  if(evolution.value)panel.value=''
  chosen.value=value
}
const windowKey=computed(()=>evolution.value?'evolution':defaultWindow.value==='archive'?'archive':chosen.value || defaultWindow.value)
const intraday=computed(()=>windowKey.value==='intraday')
const directArchive=computed(()=>!intraday.value && (props.mode==='review' || props.page==='sector' || (props.page==='monitor' && session.value?.state==='closed')))
const canShowToday=computed(()=>defaultWindow.value==='intraday')
const sectorView=ref('summary')
const archiveDay=computed(()=>completedDay(props.page,props.day,props.mode,session.value,previous.value,now.value))
const shown=shallowRef(null),pending=ref(false),finished=ref(false),readError=ref('')
let request=null,index=null
const archiveFeeds=new Map()
function cancel(){request?.abort();request=null;pending.value=false}
watch(()=>[props.page,props.mode,props.day],()=>{chosen.value=null;now.value=Date.now()},{flush:'sync'})
async function readPanel(api,day,signal){
  const key=api+'/'+day
  if(day<props.day && archiveFeeds.has(key))return archiveFeeds.get(key)
  const {data}=await axios.get('/api/workbench/'+api,{params:{day},signal,timeout:6500})
  if(data?.day!==day)throw new Error('快照日期不一致')
  if(day<props.day && hasPanelData(data,day,api))archiveFeeds.set(key,data)
  return data
}
const evidenceDay=computed(()=>directArchive.value?archiveDay.value:props.page==='sector' && canShowToday.value?props.day:shown.value?.day)
const sourceLink=computed(()=>({
  dragon:['lhb_daily','龙虎榜原始记录'],capital:[!directArchive.value && shown.value?.day===evidenceDay.value && shown.value?.stock_ranking?.source_api || 'flow_main_inflow_rank','主力净流入明细'],
  sector:(!intraday.value && {
    industry:['flow_csrc_industry','行业资金明细'],concept:['flow_sector_map','概念资金明细']
  }[sectorView.value]) || ['auction_morning_sector_pro','竞价板块明细'],monitor:['monitor_new_high','盘中监控原始记录']
})[props.page])

async function refresh(){
  if(request || props.page==='sector' || directArchive.value || (intraday.value && !canShowToday.value) || !session.value)return
  const api=props.page==='capital'?'capital-flow':props.page==='monitor'?'intraday-monitor':'lhb-daily',day=props.day
  const controller=new AbortController(),signal=controller.signal
  request=controller;pending.value=true;readError.value=''
  try{
    if(!intraday.value && archiveDay.value && archiveDay.value!==previous.value){
      try{
        const archive=await readPanel(api,archiveDay.value,signal)
        const valid=archive.day<day ? hasPanelData(archive,archive.day,api) : isClosingPanel(archive,day,api)
        if(!signal.aborted && valid){shown.value=archive;return}
      }catch{if(signal.aborted)return;readError.value='当日归档读取失败。'}
    }
    if(intraday.value && ['capital','monitor'].includes(props.page)){
      try{
        const feed=await readPanel(api,day,signal)
        if(!signal.aborted && hasPanelData(feed,day,api)){shown.value=feed;return}
      }catch{if(signal.aborted)return;readError.value=props.page==='monitor'?'当日监控截面读取失败。':'当日资金截面读取失败。'}
    }
    const preferred=previous.value
    if(preferred && preferred<day){
      try{
        const prior=await readPanel(api,preferred,signal)
        if(!signal.aborted && hasPanelData(prior,preferred,api)){shown.value=prior;return}
      }catch{if(signal.aborted)return;readError.value='上一交易日归档读取失败。'}
    }
    // The index is only a fallback when the actual previous exchange session is unavailable.
    // Always validate the returned date and contents before presenting an older archive.
    if(!index)index=(await axios.get('/assets/archive-index.json',{signal,timeout:3500})).data
    for(const date of olderPartitions(index,api,day,previous.value)){
      if(date===preferred)continue
      const feed=await readPanel(api,date,signal)
      if(signal.aborted)return
      if(hasPanelData(feed,date,api)){shown.value=feed;return}
    }
    if(!signal.aborted)shown.value=null
  }catch{if(!signal.aborted)readError.value='行情快照暂时无法读取。'}
  finally{if(request===controller){request=null;pending.value=false;finished.value=true}}
}
watch(()=>[props.day,props.page,props.mode,windowKey.value,canShowToday.value,intraday.value?null:archiveDay.value,session.value?.state],()=>{
  cancel();shown.value=null;readError.value='';finished.value=false
  refresh()
},{immediate:true})
watch(previous,p=>{
  if(intraday.value && p && !pending.value && shown.value?.day!==props.day && shown.value?.day!==p)refresh()
})
useLiveInterval(()=>{now.value=Date.now();if(props.autoRefresh)refresh()},60000)
onUnmounted(cancel)
</script>

<style scoped>
.view-bar,.view-fallback{display:flex;align-items:center;flex-wrap:wrap;gap:8px 16px}
.view-bar>.wb-button{margin-inline-start:auto}
.view-bar .window-tag{font-size:13px;color:var(--violet);background:var(--violet-soft);padding:5px 10px;border-radius:10px}
.view-caption,.view-fallback small{font-size:13px;color:var(--text-2)}
.view-fallback{justify-content:space-between;padding:8px 12px;border-inline-start:3px solid var(--violet);background:var(--surface-2);border-radius:8px}
.view-fallback div{display:flex;align-items:baseline;gap:8px 16px;flex-wrap:wrap}
.view-fallback strong{color:var(--text)}
</style>
