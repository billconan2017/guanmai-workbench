<template>
  <section class="wb-panel">
    <div class="wb-panel-title"><div><h3>数据管理</h3><span>业务记录 · 行情仓库 · 真实交易 · 备份归档</span></div><button class="wb-button small" @click="load">检查状态</button></div>
    <div v-if="data" class="storage-summary"><span>业务库 <b>{{data.business_status==='ready'?'正常':'连接异常'}}</b></span><span>日线仓库 <b>{{data.symbols}} 只</b></span><span>真实交易台账 <b>{{data.trade_ledger_present?'已保留':'待核对'}}</b></span><span>最近备份 <b>{{data.latest_backup?.created_at?.slice(0,16).replace('T',' ')||'暂无已核验备份'}}</b></span></div>
    <p v-if="data?.historical?.records" class="wb-footnote">已接入历史日线 {{data.historical.records.toLocaleString()}} 条 · {{data.historical.start}} 至 {{data.historical.end}} · {{data.historical.status==='ready'?'索引正常':'索引需更新'}}（含来源重复记录，不代表全时段无缺口）</p>
    <form class="coverage-form" @invalid.capture="explainInvalid" @input="clearCoverage" @submit.prevent="checkCoverage"><label>股票<input v-model="code" pattern="[0-9]{6}" maxlength="6" required placeholder="六位代码" aria-label="历史覆盖股票代码"/></label><label>开始<input v-model="start" type="date" :max="end || undefined" required aria-label="历史覆盖开始日期"/></label><label>结束<input v-model="end" type="date" :min="start || undefined" required aria-label="历史覆盖结束日期"/></label><button class="wb-button small" :disabled="busy">{{busy?'核验中…':'检查本地缺口'}}</button><button data-action="write" v-if="coverage?.missing?.length && coverage.gap_status==='checked'" type="button" class="wb-button small primary" :disabled="readOnly || busy" :title="readOnly ? '历史记录只读' : undefined" @click="fillMissing">补齐缺失日线</button></form>
    <p v-if="coverage" class="wb-footnote">{{coverage.code}} · 应有 {{coverage.expected}} 个交易日 · 已核验仓库 {{coverage.verified_days}} 日 · 仅历史库有 {{coverage.archive_only_days}} 日 · 已核验停牌 {{coverage.suspended_days}} 日 · {{coverage.gap_status==='checked'?'本地缺少':'存在不可读库，疑似缺少'}} {{coverage.missing.length}} 日。历史库记录仍需核对复权。</p>
    <p v-if="message" class="wb-footnote">{{message}}</p><p v-if="error" class="wb-footnote" role="alert">{{error}}</p>
    <details v-if="data"><summary>存储与备份位置</summary><p class="wb-footnote">统一入口：{{data.management_root}}</p><p class="wb-footnote">备份：{{data.latest_backup?.path||'暂无'}}。{{data.note}}</p></details>
  </section>
</template>
<script setup>
import {useWorkbenchContext} from './workbenchContext.js'
import {ref,onMounted} from 'vue'
import axios from 'axios'
const {readOnly}=useWorkbenchContext()
const data=ref(),error=ref(''),message=ref(''),coverage=ref(),busy=ref(false),code=ref(''),start=ref(''),end=ref('')
async function load(){try{data.value=(await axios.get('/api/workbench/storage-management')).data;if(!end.value&&data.value.coverage_end){end.value=data.value.coverage_end;start.value=end.value.slice(0,4)+'-01-01'}if(error.value==='暂时无法读取管理状态')error.value=''}catch{error.value='暂时无法读取管理状态'}}
let revision=0
function clearCoverage(){++revision;coverage.value=null;error.value='';message.value=''}
function explainInvalid(event){
 const field=event.target
 if(!/^[0-9]{6}$/.test(code.value)){error.value='请输入 6 位数字股票代码，再检查本地缺口。';return}
 if(field.validity.rangeUnderflow || field.validity.rangeOverflow)error.value='开始日期应早于或等于结束日期。'
 else if(field.type==='date')error.value='请填写开始与结束日期。'
 else error.value='请输入 6 位数字股票代码，再检查本地缺口。'
}
async function checkCoverage(){
 const request=++revision
 busy.value=true;error.value='';message.value='';coverage.value=null
 try{
  const result=await axios.get('/api/workbench/history-coverage/'+code.value,{params:{start:start.value,end:end.value}})
  if(request===revision)coverage.value=result.data
 }catch(e){if(request===revision)error.value=e.response?.data?.detail||'历史覆盖检查失败'}
 finally{busy.value=false}
}
async function fillMissing(){if(readOnly.value)return;const request=coverage.value;if(!request)return;busy.value=true;error.value='';try{const r=await axios.post('/api/workbench/daily-backfill',{start:request.start,end:request.end,codes:[request.code],retry:true});coverage.value=(await axios.get('/api/workbench/history-coverage/'+request.code,{params:{start:request.start,end:request.end}})).data;message.value=r.data.items[0]?.status==='complete'?'日线补齐并核验通过':'本轮调用结束，仍需核对接口返回与上市日期'}catch(e){error.value=e.response?.data?.detail||'补齐调用失败，已保存数据保持不变'}finally{busy.value=false}}
onMounted(load)
</script>
<style scoped>
.storage-summary{display:flex;flex-wrap:wrap;gap:12px 24px;font-size:12px;color:#587083}.storage-summary b{color:#304d63;margin-left:6px}summary{font-size:12px;color:#587083;cursor:pointer;margin-top:10px}.coverage-form{display:flex;gap:8px;flex-wrap:wrap;align-items:end;margin-top:10px}.coverage-form label{display:flex;gap:5px;align-items:center;font-size:12px;color:#587083}.coverage-form input{padding:5px 7px;border:1px solid #cbd7df;border-radius:5px;background:#fff;color:#304d63;font-size:12px;width:135px}.coverage-form input[pattern]{width:90px}
</style>
