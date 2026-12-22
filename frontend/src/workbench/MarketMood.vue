<template>
<MarketMoodSummary v-if="compact"><button class="summary-link" @click="$emit('open','mood')">盘中情绪 →</button></MarketMoodSummary>
<section v-else class="mood-desk" aria-label="市场情绪与连板观察">
 <MarketMoodSummary wide/>
 <EmptyState v-if="!data" compact title="广度与连板明细待读取"/>
 <template v-if="data">
 <div class="mood-metrics"><article v-for="m in metrics" :key="m[0]" :title="m[3]" :data-tone="metricTones[m[0]]"><small>{{m[0]}}</small><strong class="count-badge">{{m[1]==null ? missing : m[1]+m[2]}}</strong></article></div>
 <div class="mood-grid"><article class="mood-box"><div class="mood-title"><h3>热点行业</h3><span>涨停家数 / 较前日变化</span></div><div class="mood-sectors"><button v-for="s in data.sectors.slice(0,8)" :key="s.name" @click="sector=sector===s.name?'':s.name" :class="[sectorTone(s.sector_code || s.name),{selected:sector===s.name}]"><span class="mood-sector-track" :style="{width:((s.count||0)/maxSector*100)+'%'}"></span><strong>{{s.name}}</strong><b>{{s.count??missing}} <small :class="s.delta>0?'wb-up':s.delta<0?'wb-down':''">{{s.delta==null?'待对照':s.delta>0?'+'+s.delta:s.delta}}</small></b></button></div><EmptyState v-if="!data.sectors.length" compact title="行业股池待采集"/><small class="wb-muted">对比 {{data.previous_day||'待核验'}}</small></article>
 <article class="mood-box"><div class="mood-title"><h3>连板梯队 <small v-if="sector">· {{sector}}</small></h3><button v-if="sector" class="wb-text-button" @click="sector=''">全部行业</button><span v-else>点击看图</span></div><div class="mood-ladder"><div v-for="level in visibleLevels" :key="level.height" class="mood-level"><div class="mood-level-label"><strong>{{level.height===1?'首板':level.height+'板'}}</strong><small>{{level.total}}家</small><small v-if="!sector && level.eligible!=null" :title="'前一交易日'+(level.height-1)+'板中，当前升至'+level.height+'板的数量；盘中尚非最终结果'">晋级 {{level.promoted}}/{{level.eligible}}</small></div><div><button v-for="r in level.stocks" :key="r.code" @click="$emit('stock',r.code)">{{r.name}}<small>{{r.code}}</small></button></div></div><PagerBar :pager="ladderPager"/><EmptyState v-if="!ladder.length" compact title="当前筛选无有效连板记录"/></div></article></div>
 <section class="mood-trends" v-if="data.daily.length || data.timeline.length>1"><div class="mood-history"><article v-if="data.daily.length" class="mood-box"><div class="mood-title"><h3>近日情绪</h3><span>量脉情绪接口 · {{data.daily.length}}个已有日期</span></div><div class="mood-bars"><div v-for="d in data.daily" :key="d.day" :title="d.day+' 涨停 '+(d.limit_up??'缺失')+' 炸板 '+(d.broken??'缺失')"><strong>{{d.limit_up??missing}}</strong><div><i :style="{height:(d.limit_up==null?0:Math.max(2,d.limit_up/maxDaily*58))+'px'}"></i></div><small>{{d.day.slice(5)}}</small></div><p v-if="!data.daily.length" class="wb-empty">暂无日度情绪记录</p></div></article>
 <article v-if="data.timeline.length>1" class="mood-box"><div class="mood-title"><h3>盘中涨停变化</h3><span>本地实际采集</span></div><div v-if="data.timeline.length>1" class="mood-dynamic"><svg viewBox="0 0 400 75" preserveAspectRatio="none" role="img" aria-label="涨停池家数随采集时间变化"><polyline :points="points" fill="none" stroke="var(--info)" stroke-width="2" vector-effect="non-scaling-stroke"/></svg><div><small>{{data.timeline[0].time}} · {{data.timeline[0].count}}家</small><small>{{data.timeline.at(-1).time}} · {{data.timeline.at(-1).count}}家</small></div></div><p v-else class="wb-empty">{{data.timeline.length?'仅有一个有效截面，尚不能判断变化':'尚无当日盘中留存，不用盘后数据回填曲线'}}</p></article></div>
 </section>
 <details class="mood-details"><summary>口径与采集时间<span v-if="data.limit_down==null"> · 跌停池待核验</span></summary><p>上涨占比达到 60% 且封板占比达到 70% 时显示上涨扩散。上涨占比低于 40% 或封板占比低于 50% 时显示分歧偏大。</p><p>上涨占比取自当日有有效报价的股票。封板占比按涨停 ÷（涨停 + 炸板）计算，两个股池各自去重。</p><p>{{data.timeline_note}}</p><p v-if="fields.ladder.missing">{{fields.ladder.missing}}条记录缺少有效连板高度，当前统计仅涵盖高度已核验的样本。</p><p>前日涨停延续：{{data.continuation??missing}} / {{data.previous_limit_up??missing}} 家。这是两日涨停池交集，不等于收益率。</p><p v-if="data.vendor">情绪接口独立报表：涨停 {{data.vendor.ztjs??missing}} · 跌停 {{data.vendor.dtjs??missing}} · 炸板 {{data.vendor.zbjs??missing}} · 连板 {{data.vendor.lbjs??missing}}。不同口径不混算。</p><p v-if="data.overlap">两池有 {{data.overlap}} 只重叠，分别计入各自股池。</p><p v-for="s in data.sources" :key="s.api">{{s.api}} · {{s.status}} · {{s.fetched_at?new Date(s.fetched_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'未采集'}}</p></details>
 </template>
</section>
</template>
<script setup>
import MarketMoodSummary from './MarketMoodSummary.vue'
import {sectorTone} from './semanticColors.js'
import {useWorkbenchContext} from './workbenchContext.js'
import EmptyState from './EmptyState.vue'
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'
import {ref,computed} from 'vue'
const props=defineProps({day:String,busy:Boolean,compact:Boolean});defineEmits(['stock','open'])
const {mood:data,readOnly,moodFeed:{fields}}=useWorkbenchContext()
const missing=computed(()=>readOnly.value?'—（该日未采）':'—（盘中未采）')
const sector=ref('')
const metricTones={'连板':'violet','空间高度':'violet','前日涨停延续':'teal'}
const metrics=computed(()=>{const d=data.value,ladder=fields.value.ladder,prefix=ladder.missing>0?'已核验样本':'';return [[prefix+'连板',ladder.consecutive,'家','2板及以上'],[prefix+'空间高度',ladder.height,'板','当前涨停池'],['前日涨停延续',d.continuation_rate,'%','两日股池交集']]})
const maxSector=computed(()=>Math.max(1,...(data.value?.sectors||[]).map(s=>s.count||0)))
const maxDaily=computed(()=>Math.max(1,...(data.value?.daily||[]).map(s=>s.limit_up||0)))
const ladder=computed(()=>(data.value?.ladder||[]).map(l=>({...l,stocks:l.stocks.filter(s=>!sector.value||s.industry===sector.value)})).filter(l=>l.stocks.length))
const ladderPager=usePager(()=>ladder.value.flatMap(level=>level.stocks.map(stock=>({level,stock}))),10,{resetOn:[sector,()=>props.day]})
const visibleLevels=computed(()=>{
  const groups=new Map()
  for(const {level,stock} of ladderPager.rows){
    if(!groups.has(level.height))groups.set(level.height,{...level,total:level.stocks.length,stocks:[]})
    groups.get(level.height).stocks.push(stock)
  }
  return [...groups.values()]
})
const points=computed(()=>{const t=data.value?.timeline||[],max=Math.max(1,...t.map(r=>r.count));const seconds=s=>s.split(':').reduce((a,v)=>a*60+Number(v),0),first=t.length?seconds(t[0].time):0,last=t.length?seconds(t.at(-1).time):1;return t.map(r=>`${(seconds(r.time)-first)*400/Math.max(1,last-first)},${70-r.count/max*60}`).join(' ')})
</script>
