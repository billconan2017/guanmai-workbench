<template>
  <section class="minute-coverage" aria-label="全市场分钟覆盖" :data-state="state">
    <span><i aria-hidden="true"/>全市场分钟覆盖</span>
    <strong v-if="count!=null">{{ label }} {{ count.toLocaleString('zh-CN') }} / {{ total }} 只（当日 A 股名单）</strong>
    <strong v-else>{{ label }}<template v-if="result?.universe_n"> · 名单 {{ total }} 只</template></strong>
    <small v-if="warning" :title="detail">{{warning.card}}</small>
    <small v-else-if="result?.minute" :title="detail">源分钟 {{localTime(result.minute).slice(11,16)}} · 核对 {{localTime(result.as_of).slice(11,19)}}</small>
    <small v-else-if="result?.status==='stale'">当日尚无已写入的源分钟</small>
    <div v-if="result?.tiers?.minute" class="coverage-tiers" :title="'同一分钟 '+localTime(result.tiers.minute).slice(11,16)+' · 仅计当日名单内有效价格'">
      <span>原始 <b>{{result.tiers.ok}}</b></span>
      <span>含补齐 <b>{{result.tiers.with_backfill}}</b></span>
      <span>含前值延续（仅供核对） <b>{{result.tiers.with_repeat}}</b></span>
    </div>
    <button v-if="fault && localRead" class="wb-button small" type="button" @click="read">重读分钟仓</button>
  </section>
</template>
<script setup>
import {computed,onUnmounted,ref,watch} from 'vue'
import axios from 'axios'
import {localTime} from './system/inspectionModel.js'
import {useLiveInterval,useWorkbenchContext} from './workbenchContext.js'

const emit=defineEmits(['coverage'])
const props=defineProps({day:{type:String,required:true},coverage:Object,localRead:Boolean})
const {marketFeed}=useWorkbenchContext()
const warning=computed(()=>marketFeed?.warning.value)
const saved=ref(null), fault=ref(false)
let request
const result=computed(()=>props.localRead?saved.value:props.coverage)
const state=computed(()=>warning.value?'stale':fault.value?'error':result.value?.status||'loading')
const count=computed(()=>{
  if(warning.value)return marketFeed.snapshot.value?.fresh_n ?? null
  if(fault.value)return null
  if(state.value==='archive'||state.value==='closed')return result.value?.minute ? result.value.valid_n : null
  return result.value?.fresh_n
})
const label=computed(()=>({live:'新鲜报价',partial:'部分覆盖',stale:warning.value?'滞后 · 新鲜报价':'新鲜行情偏少',closed:'休市 · 末次有效',
  archive:'归档 · 末次有效',error:'本地读取失败',missing:'名单或分钟未就绪',loading:'读取中'})[state.value])
const total=computed(()=>result.value?.universe_n?.toLocaleString('zh-CN')||'未知')
const detail=computed(()=>result.value?'当日 A 股名单去重；同一源分钟入仓 '+result.value.recorded_n+' 只，有效 '+result.value.valid_n+
  ' 只。连续交易时仅计源时间在最近 '+result.value.max_age_seconds+' 秒内的有效报价。':'')
async function read(){
  if(!props.localRead||request)return
  const controller=new AbortController()
  request=controller
  try{
    const {data}=await axios.get('/api/workbench/market-minute-coverage',{params:{day:props.day},signal:controller.signal,timeout:6000})
    if(!controller.signal.aborted && data.day===props.day){saved.value=data;fault.value=false;emit('coverage',data)}
  }catch{if(!controller.signal.aborted)fault.value=true}
  finally{if(request===controller)request=null}
}
watch(()=>[props.day,props.localRead],()=>{request?.abort();request=null;saved.value=null;fault.value=false;read()},{immediate:true})
useLiveInterval(read,15000)
onUnmounted(()=>request?.abort())
</script>
<style scoped>
.minute-coverage{display:flex;align-items:center;gap:8px 16px;flex-wrap:wrap;background:var(--surface-2);border:1px solid var(--line);border-radius:10px;padding:8px 12px;color:var(--text);font-size:14px}
.minute-coverage span{display:inline-flex;align-items:center;gap:8px}.minute-coverage i{width:8px;height:8px;border-radius:50%;background:var(--text-3)}
.minute-coverage small{font-size:12px;color:var(--text-2)}.minute-coverage[data-state=live] i{background:var(--down)}
.minute-coverage[data-state=partial] i{background:var(--warn)}.minute-coverage:is([data-state=stale],[data-state=error]) i{background:var(--up)}
.coverage-tiers{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:12px;color:var(--text-2)}.coverage-tiers b{color:var(--text);font-variant-numeric:tabular-nums}
</style>
