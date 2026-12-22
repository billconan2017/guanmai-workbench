<template>
  <span class="tick-pulse" :title="view.detail"><strong v-if="view.degraded">tick 降级 · </strong>{{ view.label }}
    <HelpTip>{{ view.detail }}</HelpTip>
  </span>
</template>
<script setup>
import {ref,watch} from 'vue'
import HelpTip from './HelpTip.vue'
import {formatTickPulse,loadTickPulse} from './tickPulseEvidence.js'
const props=defineProps({decision:{type:Object,required:true}})
const view=ref(formatTickPulse(null))
watch(()=>[props.decision.code,props.decision.signal_inputs_asof],async ([code,asof],_,onCleanup)=>{
  let current=true
  onCleanup(()=>{current=false})
  if (!asof) {
    view.value={degraded:true,label:'大单无时点',detail:'这轮未记录行情读取时点，无法核对当时的大单证据'}
    return
  }
  view.value={label:'读取大单…',detail:'正在读取本轮之前已收到的证据'}
  try {
    const rows=await loadTickPulse(asof)
    if(current) view.value=formatTickPulse(rows.get(code))
  } catch {
    if(current) view.value={degraded:true,label:'大单暂不可读',detail:'本地逐笔证据读取失败'}
  }
},{immediate:true})
</script>
<style scoped>
.tick-pulse{display:inline-flex;align-items:center;gap:4px;font-size:12px;color:var(--text-2);font-variant-numeric:tabular-nums}
</style>
