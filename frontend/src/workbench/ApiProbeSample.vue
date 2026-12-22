<template>
  <div class="probe-result">
    <button class="wb-button small" type="button" :aria-expanded="open" @click="toggle">{{open?'收起实测样本':'查看最近实测样本'}}</button>
    <section v-if="open" aria-label="最近实测样本" aria-live="polite">
      <p v-if="busy">正在读取本地样本…</p>
      <p v-else-if="failure">{{failure}} <button class="wb-button small" type="button" @click="read">重读</button></p>
      <template v-else-if="sample?.rows?.length">
        <h4>{{name}} · 实测样本</h4>
        <p>采集 {{stamp(sample.fetched_at)}} · {{sample.source_date_basis || '源日期'}} {{sample.first_date || '源表未提供'}}{{sample.last_date && sample.last_date!==sample.first_date?' 至 '+sample.last_date:''}} · 共 {{sample.total_rows}} 条</p>
        <p v-if="parameters">本次调用参数 <code>{{parameters}}</code></p>
        <div class="wb-table-scroll">
          <table class="wb-table"><thead><tr><th v-for="key in columns" :key="key" :title="key">{{fields?.[key] || key}}</th></tr></thead>
            <tbody><tr v-for="(row,i) in preview" :key="i"><td v-for="key in columns" :key="key" :title="value(row[key])">{{value(row[key])}}</td></tr></tbody>
          </table>
        </div>
        <details v-if="sample.rows.length"><summary>查看样本返回字段</summary><pre>{{JSON.stringify(sample.rows,null,2)}}</pre></details>
      </template>
      <p v-else-if="sample?.verified_zero">一字板 0 只 · 交易日 {{sample.params?.tradeDate}} · 采集 {{stamp(sample.fetched_at)}}</p>
      <p v-else>{{sample?.message || '尚未留存可展示的实测样本'}}</p>
    </section>
  </div>
</template>
<script setup>
import {computed,ref,watch,onUnmounted} from 'vue'
import axios from 'axios'
const props=defineProps({api:{type:String,required:true},name:String,fields:Object})
const open=ref(false),busy=ref(false),failure=ref(''),sample=ref(null)
let pending
const preview=computed(()=>sample.value?.rows?.slice(0,3)||[])
const columns=computed(()=>[...new Set(preview.value.flatMap(x=>Object.keys(x)))].slice(0,8))
const parameters=computed(()=>Object.entries(sample.value?.params||{}).map(([key,v])=>key+'='+v).join(' · '))
const value=v=>v==null?'缺失':typeof v==='object'?JSON.stringify(v):String(v)
const stamp=v=>v?String(v).slice(0,19).replace('T',' '):'时间待核验'
function cancel(){pending?.abort();pending=null}
async function read(){
 cancel()
 const request=new AbortController()
 pending=request;busy.value=true;failure.value=''
 try{
   const {data}=await axios.get('/api/workbench/data-sample/'+encodeURIComponent(props.api),{signal:request.signal})
   if(!request.signal.aborted)sample.value=data
 }catch{
   if(!request.signal.aborted)failure.value='本地样本读取失败'
 }finally{
   if(pending===request){busy.value=false;pending=null}
 }
}
function toggle(){open.value=!open.value;if(open.value && !sample.value)read();else if(!open.value){cancel();busy.value=false}}
watch(()=>props.api,()=>{cancel();open.value=false;sample.value=null;failure.value='';busy.value=false})
onUnmounted(cancel)
</script>
<style scoped>
.probe-result{margin:8px 0}.probe-result section{margin-top:8px;padding:12px;background:var(--surface-2);border:1px solid var(--line);border-radius:10px}
.probe-result h4,.probe-result p{margin:4px 0 8px}.probe-result p,.probe-result details{font-size:13px;color:var(--text-2)}
.probe-result .wb-table-scroll{max-height:200px}.probe-result td{max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.probe-result pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:280px;overflow:auto}
</style>
