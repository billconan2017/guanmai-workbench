<template>
  <div class="market-freshness" :data-freshness="info.state" :aria-label="label">
    <span class="mf-state" :title="sourceTitle"><i aria-hidden="true"/>{{info.label}}</span>
    <button v-if="['lagging','stale'].includes(info.state) && canRefresh && !warning" type="button" class="mf-refresh" @click="emit('refresh')">立即重取</button>
    <details v-if="entries.length" class="mf-gaps">
      <summary :title="sourceTitle"><time v-if="info.stamp && !warning" :datetime="new Date(info.stamp.ms).toISOString()">{{shortStamp}} · </time>{{entries.length}} 项缺口</summary>
      <ul><li v-for="g in entries" :key="g.key"><b v-if="g.source">{{g.source}}</b><span>{{g.reason}}</span><small>{{g.action}}</small></li></ul>
    </details>
    <time v-else-if="info.stamp && !['live','stale'].includes(info.state) && !warning" class="mf-at" :title="sourceTitle" :datetime="new Date(info.stamp.ms).toISOString()">{{shortStamp}}</time>
  </div>
</template>
<script setup>
import {computed, onMounted, onUnmounted, ref, getCurrentInstance} from 'vue'
import {freshness, gapDetails} from './marketFreshness.js'
import {useWorkbenchContext} from './workbenchContext.js'
const props=defineProps({
  at:String, day:String, interval:{type:Number,default:180}, archive:Boolean,
  archiveLabel:{type:String,default:'收盘归档'}, gaps:[Array,Object], loading:Boolean,
  openDay:{type:Boolean,default:undefined}, sectorClock:Boolean, label:{type:String,default:'数据时间'},
})
const emit=defineEmits(['refresh'])
const {isTradeDay,marketFeed}=useWorkbenchContext()
const instance=getCurrentInstance()
const canRefresh=computed(()=>Boolean(instance?.vnode.props?.onRefresh))
const now=ref(Date.now())
let timer
onMounted(()=>{timer=setInterval(()=>{now.value=Date.now()},1000)})
onUnmounted(()=>clearInterval(timer))
const warning=computed(()=>props.archive ? null : marketFeed?.warning.value)
const info=computed(()=>warning.value ? {state:'stale',label:warning.value.card,stamp:warning.value.stamp} :
  freshness({...props,openDay:props.openDay??isTradeDay?.value,now:now.value}))
const entries=computed(()=>gapDetails(props.gaps,props.archive || info.value.state==='archive'))
const shortStamp=computed(()=>{
  const s=info.value.stamp
  return s && (s.date===props.day ? s.clock : s.full)
})
const sourceTitle=computed(()=>warning.value ? '全市场报价 · '+warning.value.card+(props.at?'；'+props.label+' '+props.at:'') : props.label+(info.value.stamp?' '+info.value.stamp.full+'（上海时间）':'待采'))
</script>
<style scoped>
.market-freshness{display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:2px 8px;color:var(--text-2);font-size:12px;line-height:1.5;font-variant-numeric:tabular-nums;min-width:0}
.mf-state{display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.mf-state i{height:7px;width:7px;border-radius:50%;background:var(--text-3)}
[data-freshness="live"] .mf-state i{background:var(--down)}
[data-freshness="stale"] .mf-state{color:var(--warn)}
[data-freshness="stale"] .mf-state i{background:var(--warn)}
[data-freshness="lagging"] .mf-state{color:var(--warn)}
[data-freshness="lagging"] .mf-state i{background:var(--warn)}
[data-freshness="archive"] .mf-state i{background:var(--violet)}
[data-freshness="loading"] .mf-state i{width:10px;height:10px;background:none;border:2px solid var(--line);border-top-color:var(--accent);animation:mf-spin .85s linear infinite}
@keyframes mf-spin{to{transform:rotate(360deg)}}
@media(prefers-reduced-motion:reduce){[data-freshness="loading"] .mf-state i{animation:none}}
.mf-gaps{max-width:100%;min-width:0}
.mf-gaps summary{cursor:pointer;color:var(--warn);width:fit-content;min-height:32px;align-content:center}
.mf-gaps[open]{flex-basis:100%;text-align:start}
.mf-gaps ul{margin:4px 0 0;padding:8px 12px;list-style:none;border:1px solid var(--line);background:var(--surface-2);border-radius:8px}
.mf-gaps li{display:grid;gap:2px;overflow-wrap:anywhere;padding:4px 0}
.mf-gaps li+li{border-top:1px solid var(--line-soft)}.mf-gaps b{color:var(--text);font-weight:550}.mf-gaps small{font-size:12px;color:var(--text-2)}
.mf-at{color:var(--text-2);font-size:12px}
button.mf-refresh{color:var(--accent);font:inherit;background:transparent;border:0;min-height:36px;padding:0 3px;cursor:pointer}
</style>
