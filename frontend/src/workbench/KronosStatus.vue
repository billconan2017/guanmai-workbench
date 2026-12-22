<template>
  <div class="kronos-info">
    <details>
      <summary>Kronos · 5日研究 <span>{{ status }}</span></summary>
      <p v-if="data?.reason">{{ data.reason }}</p>
      <p v-if="available">生成于 {{ available }}（上海时间）{{ data?.target ? '，目标日 ' + data.target : '' }}。{{ data?.backfilled || data?.kind==='retrospective' ? '事后计算，不代表信号日已经可见。' : '' }}</p>
      <p>以信号日收盘价为基准的模型预测涨跌幅，仅供复盘。历史不足 400 根或缺少复权因子时不显示预测。未接入选股或交易。</p>
    </details>
    <button type="button" class="wb-button small" title="仅读取已落盘的研究结果" @click="factor.refresh">重读因子</button>
  </div>
</template>

<script setup>
import {computed} from 'vue'
import {useLiveInterval} from './workbenchContext.js'
const props=defineProps({factor:{type:Function,required:true},scope:{type:String,required:true}})
const data=computed(()=>props.factor.snapshot())
// Read only the published file after the model timer. Historical views never poll.
const wallClock=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hourCycle:'h23'})
useLiveInterval(()=>{
  const hm=wallClock.format(new Date())
  if(data.value?.status==='loading')return
  if([['08:10','08:45'],['17:40','18:15'],['19:40','20:15'],['22:20','22:55']].some(([a,b])=>hm>=a&&hm<b))
    props.factor.refresh()
},300000)
const available=computed(()=>{
  const t=data.value?.available_at || data.value?.built_at
  return t ? new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}).format(new Date(t)) : ''
})
const status=computed(()=>{
  const d=data.value
  if(!d || d.status==='loading')return '读取中'
  if(d.status==='missing')return '本日未发布'
  if(d.status==='error')return '读取失败'
  const c=d.counts?.[props.scope]
  const n=c?.total ? ' · '+c.scored+'/'+c.total+' 只' : ''
  const time=available.value ? available.value.slice(5) : ''
  return (d.kind==='retrospective'?'历史样本 ':d.backfilled?'事后补算 ':'盘后生成 ')+time+n
})
</script>

<style scoped>
.kronos-info{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;margin:6px 0;color:var(--text-2);font-size:13px}
.kronos-info details{min-width:0}
.kronos-info summary{cursor:pointer;line-height:32px;color:var(--accent)}
.kronos-info summary span{color:var(--text-2);margin-left:6px}
.kronos-info p{margin:4px 0;line-height:1.6}
.kronos-info button{flex-shrink:0}
</style>
