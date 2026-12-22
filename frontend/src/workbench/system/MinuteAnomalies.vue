<template>
  <section v-if="active" class="monitor-card minute-anomalies" aria-labelledby="minute-anomaly-title">
    <div class="monitor-title">
      <h2 id="minute-anomaly-title">分钟行情异常</h2>
      <small>{{day}} · 按板块</small>
    </div>
    <LoadingSkeleton v-if="loading" label="正在读取当日异常汇总…"/>
    <EmptyState v-else-if="error" compact title="异常汇总读取失败">
      <button type="button" class="action-secondary" @click="load">重新读取</button>
    </EmptyState>
    <EmptyState v-else-if="data?.status==='missing'" compact title="该交易日缺少本地分钟数据"/>
    <template v-else-if="data?.status==='ready'">
      <div class="monitor-tags">
        <span>连续交易异常 <b>{{format(rows)}} 条</b></span>
        <span>已剔除竞价首分钟 <b>{{format(data.auction_excluded)}} 条</b></span>
      </div>
      <div v-if="data.items.length" class="feed-table-wrap">
        <table class="monitor-table" aria-label="连续交易异常按板块汇总">
          <thead><tr><th scope="col">板块</th><th scope="col">异常条数</th><th scope="col">股票数</th><th scope="col" title="开盘、最高、最低和现价均为空">四价均空</th><th scope="col">首末分钟</th></tr></thead>
          <tbody>
            <tr v-for="item in data.items" :key="item.board">
              <th scope="row">{{boards[item.board] || item.board}}</th>
              <td>{{format(item.rows)}}</td><td>{{format(item.symbols)}}</td><td>{{format(item.all_null_ohlc)}}</td>
              <td>{{item.first_minute}}–{{item.last_minute}}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-else compact title="该日连续交易时段未记录分钟行情异常"/>
    </template>
  </section>
</template>

<script setup>
import {computed,onBeforeUnmount,ref,watch} from 'vue'
import axios from 'axios'
import EmptyState from '../EmptyState.vue'
import LoadingSkeleton from '../LoadingSkeleton.vue'

const props=defineProps({day:{type:String,required:true},active:Boolean})
const boards={'00':'深市主板（00）','60':'沪市主板（60）','30':'创业板（30）','68':'科创板（68）','92':'北交所（92）'}
const numbers=new Intl.NumberFormat('zh-CN')
const format=value=>Number.isInteger(value)?numbers.format(value):'待核'
const data=ref(null),error=ref(false),loading=ref(false)
const rows=computed(()=>data.value?.items.reduce((total,item)=>total+item.rows,0))
let request
async function load(){
  if(request || !props.day || !props.active)return
  const day=props.day,controller=new AbortController()
  request=controller
  loading.value=true
  error.value=false
  try{
    const result=await axios.get('/api/workbench/minute-anomalies',{params:{day},signal:controller.signal,timeout:12000})
    if(controller.signal.aborted || day!==props.day)return
    if(result.data?.day!==day || !['missing','ready'].includes(result.data.status) ||
       (result.data.status==='ready' && !Array.isArray(result.data.items)))throw new Error('invalid minute audit')
    data.value=result.data
  }catch{
    if(!controller.signal.aborted)error.value=true
  }finally{
    if(request===controller){loading.value=false;request=null}
  }
}
watch([()=>props.day,()=>props.active],([day,active],[previousDay])=>{
  if(day!==previousDay){
    request?.abort()
    request=null
    data.value=null
    error.value=false
    loading.value=false
  }
  if(active && !data.value && !error.value)load()
},{immediate:true})
defineExpose({load})
onBeforeUnmount(()=>request?.abort())
</script>
<style scoped>
.minute-anomalies{grid-column:1/-1;min-width:0}
.minute-anomalies .monitor-tags{margin-block:8px 12px}
.minute-anomalies .monitor-table td,.minute-anomalies .monitor-table th{height:40px;font-variant-numeric:tabular-nums}
.minute-anomalies .monitor-table tbody th{background:transparent;color:var(--text)}
</style>
