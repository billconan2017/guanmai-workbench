<template>
  <section class="wb-panel blogger-review">
    <div class="wb-panel-title">
      <h3>淘股吧观点 <HelpTip>目前跟踪 jl韭菜抄家。观点与板块、龙虎榜、竞价数据交叉核验。</HelpTip></h3>
      <button type="button" class="wb-button small" @click="load">刷新存档</button>
    </div>
    <div class="blogger-toolbar">
      <div class="wb-mode">
        <button v-if="!readOnly" :class="{active:latest}" @click="latest=true">最新观点（含周末）</button>
        <button :class="{active:!latest}" @click="latest=false">所选日期 {{ day }}</button>
      </div>
      <small v-if="data" class="blogger-count">近期有效 {{ data.available_count }} 篇 · 更新 {{ data.collector?.checked_at || '待采集' }}
        <HelpTip>存档 {{ data.total || 0 }} 篇，最近采集成功 {{ data.collector?.fetched || 0 }} 篇，失败 {{ data.collector?.errors || 0 }} 篇。</HelpTip>
      </small>
    </div>
    <EmptyState v-if="error" :title="error" compact/>
    <LoadingSkeleton v-if="!data && !error" label="正在读取观点存档…"/>
    <template v-if="data">
      <ul v-if="data.articles.length && !expanded" class="blogger-summary" aria-label="观点摘要">
        <li v-for="a in data.articles.slice(0,3)" :key="a.url">
          <time>{{ a.published_at?.slice(0,10) }}</time><a :href="a.url" :title="a.title" target="_blank" rel="noopener noreferrer">{{ a.title }}</a>
        </li>
      </ul>
      <EmptyState v-else-if="!data.articles.length" title="所选日期暂无可展示的观点存档" compact/>
      <button type="button" class="blogger-toggle" :aria-expanded="expanded" @click="expanded=!expanded">{{ expanded?'收起全文':'展开全文' }}</button>
      <div v-if="expanded" class="blogger-body" tabindex="0" aria-label="观点与复盘线索">
        <table v-if="pager.total" class="wb-table">
          <thead><tr><th>原文 / 发布时间</th><th>提及方向</th><th>复盘线索</th><th>时效</th></tr></thead>
          <tbody><tr v-for="a in pager.rows" :key="a.url">
            <td><a :href="a.url" :title="a.title" target="_blank" rel="noopener noreferrer">{{ a.title }}</a><small class="stamp">{{ a.published_at }}</small></td>
            <td>{{ a.themes.join('、') || '未匹配固定词表' }}</td>
            <td><div v-for="(words,k) in a.mentions" :key="k"><small v-if="words.length">{{ k }} · {{ words.join('、') }}</small></div></td>
            <td>{{ a.state }}<small class="stamp" v-if="a.image_count">含 {{ a.image_count }} 张图，图中文字未提取</small></td>
          </tr></tbody>
        </table>
        <PagerBar :pager="pager"/>
        <details><summary>怎样用于每日复盘</summary><p class="wb-footnote">先看市场情绪、成交活跃度和涨停梯队，再将正文提及方向与板块资金、龙虎榜交叉核验。国内外事件查原始来源，基金持仓区分报告期与披露日。次晨仍需竞价与开盘承接确认。</p><p v-for="s in data.notes" :key="s" class="wb-footnote">{{ s }}</p><p class="wb-footnote">{{ data.collector?.history_index_status }}</p></details>
      </div>
    </template>
  </section>
</template>

<script setup>
import {useArchiveRefresh} from './liveArchiveRefresh.js'
import {ref,watch,onScopeDispose} from 'vue'
import axios from 'axios'
import {useWorkbenchContext} from './workbenchContext.js'
import HelpTip from './HelpTip.vue'
import EmptyState from './EmptyState.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'

const {readOnly}=useWorkbenchContext()
const props=defineProps({day:String})
const data=ref(null),error=ref(''),latest=ref(!readOnly.value),expanded=ref(false)
const pager=usePager(()=>data.value?.articles||[],10,{resetOn:[latest,()=>props.day]})
const busy=ref(false)
useArchiveRefresh('blogger-review',()=>({day:props.day}),{report:data,busy,error})
let request
async function load(){
  request?.abort()
  const current=request=new AbortController()
  busy.value=true
  try{
    const response=await axios.get('/api/workbench/blogger-review',{params:latest.value?{}:{day:props.day},signal:current.signal,timeout:14000})
    if(!current.signal.aborted){
      if(!latest.value && response.data?.day!==props.day)throw new Error('日期不匹配')
      data.value=response.data;error.value=''
    }
  }catch{if(!current.signal.aborted)error.value='观点存档读取失败'}
  finally{if(request===current)busy.value=false}
}
watch(readOnly,locked=>{if(locked)latest.value=false},{flush:'sync'})
watch([()=>props.day,latest],()=>{data.value=null;error.value='';expanded.value=false;load()},{immediate:true})
onScopeDispose(()=>request?.abort())
</script>

<style scoped>
.blogger-review {min-width:0}
.blogger-toolbar {display:flex;align-items:baseline;flex-wrap:wrap;gap:8px 16px}
.blogger-count,.stamp,.blogger-summary time {color:var(--text-2);font-size:13px}
.blogger-summary {list-style:none;display:grid;gap:4px;margin:8px 0;padding:0}
.blogger-summary li {display:flex;align-items:baseline;gap:12px;min-width:0}
.blogger-summary time {flex:none;font-variant-numeric:tabular-nums}
.blogger-summary a {white-space:nowrap;text-overflow:ellipsis;overflow:hidden}
.blogger-review a,.blogger-toggle {color:var(--accent)}
.blogger-toggle {border:0;background:transparent;padding:8px 0;font:inherit;cursor:pointer}
.blogger-body {max-height:320px;min-width:0;overflow:auto;overscroll-behavior:contain}
.blogger-body table {table-layout:fixed;width:100%}
.blogger-body td {vertical-align:top;white-space:normal;overflow-wrap:anywhere}
.blogger-body th:first-child {width:32%}
.blogger-body th:nth-child(2) {width:15%}
.stamp {display:block;margin-top:4px}
</style>
