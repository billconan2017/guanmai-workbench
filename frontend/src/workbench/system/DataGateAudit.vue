<template>
  <section class="monitor-card gate-card" aria-labelledby="gate-title">
    <div class="gate-heading">
      <h2 id="gate-title">策略参数与数据验收</h2>
      <span class="gate-state">{{report?.three_days_pass?'三日达标 · 待复核':'策略迭代冻结'}}</span>
      <span v-if="report?.days?.length">{{report.passing_days}} / 3 个交易日达标</span>
    </div>
    <p v-if="!report?.days?.length" role="status">{{fault?'验收摘要读取失败':loaded?'所选日期尚无三日验收报告':'正在读取三日验收报告…'}}</p>
    <template v-else>
      <div class="gate-table"><table class="monitor-table">
        <thead><tr><th>交易日</th><th v-for="c in report.rows[0].cells" :key="c.key">{{c.title}}</th></tr></thead>
        <tbody><tr v-for="(d,index) in report.days" :key="d.day"><th scope="row">{{d.day.slice(5)}} <small>{{d.closed?'全天':d.elapsed_minutes+' 分钟'}}</small></th>
          <td v-for="c in report.rows[index].cells" :key="c.key" :title="c.detail" :class="c.verdict==='PASS'?'met':'short'">{{c.value}} <small v-if="c.verdict!=='N/A'">{{c.verdict}}</small></td></tr></tbody>
      </table></div>
      <a :href="'/api/review/data-quality-gate.csv?day='+day">下载验收表</a>
      <details><summary>验收口径与观察统计</summary>
        <p v-for="c in report.rows.at(-1).cells" :key="c.key"><b>{{c.title}}</b>　{{c.detail}}</p>
        <p v-if="latest.checks.b.preview_3m">3 分钟观察窗内均有按时样本 {{latest.checks.b.preview_3m.with_all_three}} / {{latest.checks.b.preview_3m.elapsed_windows}} 个股窗口。只用于采样审计。</p>
      </details>
    </template>
    <div class="gate-footer"><span>{{cadenceText(cadence)}}</span>
      <span v-if="cadence?.source_updates!=null">源时间推进 {{cadence.source_updates}} 次</span>
      <span v-if="cadence?.average_interval_seconds!=null">平均间隔 {{cadence.average_interval_seconds}} 秒</span>
      <span v-if="report?.as_of">验收于 {{localTime(report.as_of).slice(5,19)}}</span>
    </div>
  </section>
</template>
<script setup>
import axios from 'axios'
import {computed,onBeforeUnmount,ref,watch} from 'vue'
import {useLiveInterval} from '../workbenchContext.js'
import {cadenceText} from './gateAudit.js'
import {localTime} from './inspectionModel.js'

const props=defineProps({day:{type:String,required:true}})
const report=ref(null),cadence=ref(null),fault=ref(false),loaded=ref(false)
const latest=computed(()=>report.value?.days?.at(-1))
let request
async function refresh(){
  if(request)return
  const controller=new AbortController()
  request=controller
  const options={params:{day:props.day},signal:controller.signal,timeout:15000}
  const reportRequest=axios.get('/api/workbench/data-quality-gate',options).then(({data})=>{
    if(!controller.signal.aborted){report.value=data;fault.value=false}
  }).catch(()=>{if(!controller.signal.aborted)fault.value=true}).finally(()=>{if(!controller.signal.aborted)loaded.value=true})
  const cadenceRequest=axios.get('/api/workbench/feed-cadence',options).then(({data})=>{
    if(!controller.signal.aborted)cadence.value=data
  }).catch(()=>{if(!controller.signal.aborted)cadence.value=null})
  await Promise.all([reportRequest,cadenceRequest])
  if(request===controller)request=null
}
watch(()=>props.day,()=>{request?.abort();request=null;report.value=null;cadence.value=null;fault.value=false;loaded.value=false;refresh()},{immediate:true})
useLiveInterval(refresh,60000)
onBeforeUnmount(()=>request?.abort())
</script>
<style scoped>
.gate-card{display:grid;gap:8px;padding:12px 16px;min-width:0;color:var(--text);border:1px solid var(--line);border-radius:10px;background:var(--surface)}
.gate-heading,.gate-footer{display:flex;align-items:center;flex-wrap:wrap;gap:8px 16px}.gate-heading h2{margin:0;font-size:16px}.gate-heading>span,.gate-footer,.gate-card small,.gate-card details{font-size:13px;color:var(--text-2)}
.gate-heading .gate-state{color:var(--warn);background:var(--warn-soft);padding:4px 8px;border-radius:6px}
.gate-table{min-width:0;overflow:auto}.gate-table table{width:100%;text-align:left;font-variant-numeric:tabular-nums}.gate-table th,.gate-table td{white-space:nowrap}.gate-table .met{color:var(--down)}.gate-table .short{color:var(--warn)}
.gate-card p{margin:4px 0}.gate-card summary{cursor:pointer}
</style>
