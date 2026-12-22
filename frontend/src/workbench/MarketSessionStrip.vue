<template>
  <details v-if="recent.length" class="wb-panel market-session-strip" :open="open" @toggle="open=$event.target.open">
    <summary>近 {{recent.length}} 日股池对照 <small>{{recent[0].day}} — {{recent.at(-1).day}}</small></summary>
    <div class="session-strip-days">
      <article v-for="r in recent" :key="r.day">
        <strong>{{r.day.slice(5)}}</strong>
        <dl><div><dt>涨停</dt><dd class="wb-up">{{r.limit_up??'—（该日未采）'}}</dd></div>
        <div><dt>炸板 · 情绪日汇总</dt><dd class="break-count">{{r.broken??'—（该日未采）'}}</dd></div>
        <div><dt>跌停</dt><dd class="wb-down">{{r.limit_down??'—（该日未采）'}}</dd></div></dl>
      </article>
    </div>
  </details>
</template>
<script setup>
import {computed,ref,onMounted,onUnmounted} from 'vue'
import {useWorkbenchContext} from './workbenchContext.js'
const props=defineProps({day:{type:String,required:true}})
const {mood}=useWorkbenchContext()
const recent=computed(()=>(mood?.value?.daily||[]).filter(row=>row.day<=props.day).slice().sort((a,b)=>a.day.localeCompare(b.day)).slice(-5))
const roomy=window.matchMedia('(min-width: 1300px) and (min-height: 1000px)')
const open=ref(roomy.matches)
function update(e){open.value=e.matches}
onMounted(()=>roomy.addEventListener('change',update))
onUnmounted(()=>roomy.removeEventListener('change',update))
</script>
<style scoped>
.market-session-strip summary{font-size:14px;font-weight:600;cursor:pointer}
.market-session-strip summary small{font-size:12px;color:var(--text-2);margin-left:8px;font-weight:400}
.session-strip-days{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px;margin-top:12px}
.session-strip-days article{padding:8px 12px;background:var(--surface-2);border:1px solid var(--line-soft);border-radius:var(--corner)}
.session-strip-days dl{margin:6px 0 0}.session-strip-days dl div{display:flex;align-items:center;justify-content:space-between;padding:6px 0;border-top:1px solid var(--line-soft)}
.session-strip-days dt{font-size:12px;color:var(--text-2)}.session-strip-days dd{font-weight:600;margin:0}.break-count{color:var(--warn)}
</style>
