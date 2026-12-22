<template><section v-if="data?.ready" class="wb-panel"><h3>v2再验证 · 不追价与均线过滤</h3><p class="wb-notice">{{data.decision}}</p><p class="wb-footnote">本轮修正：上涨且有成交量的单价卖出日，不再一律视为受阻，仍不保证真实成交。同方案五种退出用共同样本；完整入选与受阻统计保留。</p>
 <div class="wb-mode"><button v-for="(s,i) in data.splits" :key="s.label" :class="{active:index===i}" @click="index=i">{{s.label}}</button><select v-model="policy"><option v-for="p in policies" :key="p" :value="p">{{label(p)}}</option></select></div>
 <PagedList :items="active.variants" :reset-key="[index,policy].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>方案</th><th>入选 / 共同样本</th><th>平均净变化</th><th>中位数</th><th>盈利占比</th><th>去掉最大盈利后的均值*</th><th>按日重采样区间</th></tr></thead><tbody><tr v-for="v in pageRows" :key="v.variant"><td>{{v.label}}</td><td>{{v.selected}} / {{v.common_count}}</td><td>{{pct(row(v).mean_net_pct)}}</td><td>{{pct(row(v).median_net_pct)}}</td><td>{{pctPoint(row(v).win_rate)}}</td><td>{{pct(row(v).without_best_mean)}}</td><td>{{row(v).day_interval?.map(pct).join(' ~ ')||'不足20个入场日'}}</td></tr></tbody></table></div></PagedList>
 <p class="wb-footnote">*仅检验结果是否依赖一笔大盈利，实际均值仍包含这笔，不删除盈利或亏损。成本假设0.4个百分点；“不追价”限制参考买价不高于首5分钟收盘，均线取消组同时移除均线评分。不同方案样本仍不同。</p>
 <details><summary>相较v1，新增与剔除的股票 · 固定T+5</summary><PagedList :items="active.variants" :reset-key="[index,policy].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>方案</th><th>新增有效 / 净变化</th><th>剔除盈利 / 亏损</th><th>剔除有效 / 净变化</th></tr></thead><tbody><tr v-for="v in pageRows" :key="v.variant"><td>{{v.label}}</td><td>{{v.added_t5.count}} / {{pct(v.added_t5.mean_net_pct)}}</td><td>{{v.removed_t5.wins}} / {{v.removed_t5.losses}}</td><td>{{v.removed_t5.count}} / {{pct(v.removed_t5.mean_net_pct)}}</td></tr></tbody></table></div></PagedList></details>
 <details><summary>完整入选退出状态及限制</summary><PagedList :items="active.variants" :reset-key="[index,policy].join('|')" v-slot="{rows: pageRows}"><div v-for="v in pageRows" :key="v.variant"><b>{{v.label}}</b><p class="wb-footnote">跨分段边界排除 {{v.boundary_excluded}}笔；当前退出方案：{{JSON.stringify(v.all_rows.find(r=>r.policy===policy)?.statuses)}}</p></div></PagedList><p v-for="s in data.limitations" :key="s" class="wb-footnote">{{s}}</p></details>
</section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,computed,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),index=ref(2),policy=ref('close5'),policies=['close1','close3','close5','tp3_sl5','tp5_sl5'],active=computed(()=>data.value?.splits[index.value]),row=v=>v.rows.find(r=>r.policy===policy.value),pct=v=>v==null?'—':Number(v).toFixed(2)+'%',label=k=>k.startsWith('close')?'第'+k.slice(5)+'日收盘':k.replace(/^tp(\d+)_sl(\d+)$/,'止盈$1% / 止损$2%')
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/evolved-v2')).data}catch{data.value=null}})
</script>
