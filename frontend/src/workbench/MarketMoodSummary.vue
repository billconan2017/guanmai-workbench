<template>
  <section class="summary-card mood-summary" :class="{'mood-summary-wide':wide}" aria-label="市场情绪摘要">
    <div class="summary-title">
      <h3>市场情绪</h3>
      <span v-if="fields.poolAt" class="mood-pool-clock">股池最近核验 <time :datetime="fields.poolAt">{{timestamp(fields.poolAt)}}</time></span>
      <MarketFreshness :day="day" :at="fields.stamp" :archive="readOnly" :archive-label="snapshot?.snapshot_scope==='last_available' ? '最后可核验截面' : '历史快照'" :interval="180"
        :loading="loading" :gaps="fields.gaps" @refresh="refresh"/>
    </div>
    <div class="mood-summary-body">
      <div class="mood-summary-breadth" :title="breadthHint()">
        <div class="mood-summary-verdict"><strong v-if="fields.state" class="mood-summary-state">{{ fields.state }}</strong>
        <span v-if="fields.breadth!=null">上涨占比 {{ fields.breadth }}%</span></div>
        <div v-if="fields.sample.value>0 && fields.up.value!=null && fields.down.value!=null" class="breadth-track" role="img"
          :aria-label="'上涨 '+fields.up.value+' 只，下跌 '+fields.down.value+' 只'">
          <i class="rise" :style="{width:100*fields.up.value/fields.sample.value+'%'}"/>
          <i class="fall" :style="{width:100*fields.down.value/fields.sample.value+'%'}"/>
        </div>
        <div v-if="waitingForBreadth" role="status">等待全市场快照 · 每 5 秒查本地</div>
        <div v-else class="breadth-legend">
          <b class="wb-up" data-mood-field="up">上涨 {{ fields.up.value ?? missing }}</b>
          <b class="wb-down" data-mood-field="down">下跌 {{ fields.down.value ?? missing }}</b>
        </div>
        <small v-if="!waitingForBreadth">有效样本 {{ fields.sample.value == null ? missing : fields.sample.value+' 只' }}</small>
      </div>
      <dl class="summary-market-stats">
        <div v-for="metric in metrics" :key="metric.label" :data-tone="metric.tone" :title="hint(metric)">
          <dt>{{ metric.label }} <small v-if="metric.key==='broken' && metric.at">· {{brokenBasis(metric)}}</small></dt>
          <dd class="count-badge" :data-mood-field="metric.key">
            {{ metric.value==null ? (metric.note || missing) : metric.value + metric.unit }}
            <small v-if="metric.value!=null && metric.note"> · {{ metric.note }}</small>
          </dd>
        </div>
      </dl>
    </div>
    <slot/>
  </section>
</template>
<script setup>
import {computed} from 'vue'
import MarketFreshness from './MarketFreshness.vue'
import {useWorkbenchContext,useLiveInterval} from './workbenchContext.js'
import {minuteSessionOpen} from './marketFreshness.js'
import {moodMetricRows} from './moodFields.js'
import {timestamp} from './marketPanelModel.js'
defineProps({wide:Boolean})
const {day,readOnly,autoRefresh,session,clockTick,moodFeed:{fields,refresh,refreshMissing,loading,snapshot}} = useWorkbenchContext()
const liveSession=computed(()=>autoRefresh.value && minuteSessionOpen(session.value,day.value,clockTick.value))
const waitingForBreadth=computed(()=>liveSession.value && !fields.value.sample.value)
useLiveInterval(()=>{if(liveSession.value)refreshMissing()},5000)
const metrics = computed(()=>moodMetricRows(fields.value))
const missing = computed(()=>readOnly.value ? '—（该日未采）' : '—（盘中未采）')
function brokenBasis(metric) {
 const time=timestamp(metric.at)
 return (metric.source==='anomaly_emotion_cycle'?'情绪日汇总':'股池快照')+' '+time.slice(11,19)
}
function hint(f) {return [f.source, f.at && '采集 '+timestamp(f.at)].filter(Boolean).join(' · ')}
// v9 I段：宽度口径提示（池范围/平盘处理/数据时间），来自 market-mood 响应的 breadth_caliber。
const breadthCaliber = computed(()=>snapshot.value?.breadth_caliber
  || '全站唯一权威口径 breadth.py：全市场含北交所；剔除停牌（价格≤0）/旧时间/无涨幅；平盘单列不并入涨跌')
function breadthHint() {return [hint(fields.value.up), breadthCaliber.value,
  snapshot.value?.as_of && '数据时间 '+timestamp(snapshot.value.as_of)].filter(Boolean).join(' · ')}
</script>
<style scoped>
.mood-summary .summary-title{align-items:flex-start;flex-wrap:wrap}
.mood-pool-clock{font-size:12px;color:var(--text-2);font-variant-numeric:tabular-nums}
.mood-summary .summary-title h3{margin-right:auto}
.mood-summary-verdict{display:flex;align-items:baseline;flex-wrap:wrap;column-gap:12px}
.mood-summary .breadth-legend{margin:8px 0}
.mood-summary-wide .mood-summary-body{display:grid;grid-template-columns:minmax(180px,1fr) minmax(270px,2fr);gap:24px}
.mood-summary-wide .summary-market-stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));margin:0;gap:12px;align-content:center}
.mood-summary-wide .summary-market-stats>div{display:grid;align-content:center;gap:8px;border:0}
@media(max-width:750px){.mood-summary-wide .mood-summary-body{display:block}.mood-summary-wide .summary-market-stats{margin:12px 0}}
@media(max-width:700px){
  .mood-summary{padding:8px 10px}
  .mood-summary .summary-title{gap:4px;flex-wrap:nowrap;align-items:center}
  .mood-summary .summary-title h3{font-size:14px}
  .mood-summary .mood-pool-clock{display:none!important}
  .mood-summary .summary-title .market-freshness{margin-left:0}
  .mood-summary .mood-summary-body{gap:4px}
  .mood-summary-verdict{column-gap:6px}
  .mood-summary .breadth-legend{margin:4px 0}
  .mood-summary .summary-market-stats{grid-template-columns:repeat(3,minmax(0,1fr));gap:4px}
  .mood-summary .summary-market-stats>div{gap:2px}
  .mood-summary .summary-market-stats dt{font-size:11px}
  .mood-summary .summary-market-stats dd{font-size:15px}
  .breadth-track{height:10px}
}
</style>
