<template>
  <div class="pool-page">
    <FuyaoPanel :day="day" page="pool" @stock="emit('stock',$event)"/>
    <section class="wb-panel limit-pool-panel" aria-label="涨跌停股池">
      <div class="wb-panel-title">
        <div><h3>涨跌停与强势池</h3><span>{{ packet?.day || day }} · 量脉{{ packet?.updated_at ? ' '+packet.updated_at.slice(11,19) : '' }} · 含 ST，与同花顺涨停池分开统计</span></div>
        <nav class="mp-tabs" aria-label="股池">
          <button v-for="t in tabs" :key="t.key" type="button" :aria-pressed="tab === t.key" :class="{selected: tab === t.key}" @click="tab = t.key">{{ t.name }} {{ (rows[t.key] || []).length }}</button>
        </nav>
      </div>
      <p v-if="error" class="wb-footnote" role="status">{{ error }}</p>
      <p v-if="packet && packet.source_errors && Object.keys(packet.source_errors).length" class="wb-footnote">源异常：{{ Object.keys(packet.source_errors).join('、') }}</p>
      <div v-if="!rows[tab]" class="wb-muted">暂无 {{ tabName }} 数据</div>
      <EmptyState v-else-if="!rows[tab].length" compact title="该股池暂无样本"/>
      <div v-else class="mp-scroll pool-scroll">
        <table class="mp-table">
          <thead><tr><th>代码</th><th>名称</th><th>涨幅</th><th>现价</th><th>成交额</th><th>封板资金</th><th>行业</th><th>{{ firstLabel }}</th><th>{{ heightLabel }}</th></tr></thead>
          <tbody>
            <tr v-for="r in pagerRows" :key="r.code" @click="emit('stock', r.code)">
              <td><button type="button" class="wb-text-button stock-name" @click.stop="emit('stock', r.code)">{{ r.code }}</button></td>
              <td>{{ r.name }}</td>
              <td :class="signed(r.change_pct)">{{ pct(r.change_pct) }}</td>
              <td>{{ r.price == null ? '—' : Number(r.price).toFixed(2) }}</td>
              <td class="amount-value">{{ amount(r.turnover) }}</td>
              <td class="amount-value">{{ amount(r.seal_amount) }}</td>
              <td>{{ r.sector || '—' }}</td>
              <td>{{ (r.first_limit || '').replace(/(\d{2})(\d{2})(\d{2})/, '$1:$2:$3') || '—' }}</td>
              <td>{{ r.limit_height ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <PagerBar v-if="rows[tab]?.length" :pager="pager"/>
    </section>
  </div>
</template>
<script setup>
import FuyaoPanel from './FuyaoPanel.vue'
import {computed,onBeforeUnmount,ref,shallowRef,watch} from 'vue'
import axios from 'axios'
import EmptyState from './EmptyState.vue'
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'
import {display, signed} from './marketPanelModel.js'
const props=defineProps({day:{type:String,required:true},autoRefresh:{type:Boolean,default:true}})
const emit=defineEmits(['stock'])
const tabs=[{key:'limit_up',name:'涨停池'},{key:'broken',name:'炸板池'},{key:'limit_down',name:'跌停池'},{key:'strong',name:'强势池'}]
const tab=ref('limit_up'),packet=shallowRef(null),error=ref('')
const rows=computed(()=>({limit_up:packet.value?.limit_up||[],broken:packet.value?.broken||[],limit_down:packet.value?.limit_down||[],strong:packet.value?.strong||[]}))
const tabName=computed(()=>tabs.find(t=>t.key===tab.value)?.name || '')
const firstLabel=computed(()=>tab.value==='limit_down'?'跌停时间':'首封')
const heightLabel=computed(()=>tab.value==='limit_down'?'连续跌停':'连板')
const pager=usePager(computed(()=>rows.value[tab.value]||[]),20,{resetOn:[()=>props.day,tab]})
const pagerRows=computed(()=>pager.rows)
function pct(v){return display(v,'pct')}
function amount(v){return v==null?'—':(Number(v)/1e8).toFixed(2)+'亿'}
let timer
async function load(){
  const day=props.day
  try{
    const {data}=await axios.get('/api/live/mood-snapshot',{params:{day},timeout:8000})
    if(data.day!==day)return
    packet.value=data;error.value=''
  }catch{error.value='股池读取失败'}
}
watch(()=>props.day,()=>{packet.value=null;load()},{immediate:true})
timer=setInterval(()=>{if(props.autoRefresh&&!document.hidden)load()},60000)
onBeforeUnmount(()=>clearInterval(timer))
</script>
<style scoped>
.pool-page{display:grid;gap:14px;align-items:start}
.limit-pool-panel{min-width:0}
.limit-pool-panel .mp-scroll.pool-scroll{max-height:520px;min-height:0}
</style>
