<template><section v-if="data?.ready" class="wb-panel"><h3>v3 · 市场广度确认</h3><p class="wb-notice">{{data.decision}}</p><p class="wb-footnote">读取{{data.breadth_coverage.codes_read}}只股票档案 · {{data.breadth_coverage.days}}个交易日 · 每日{{data.breadth_coverage.min_sample}}—{{data.breadth_coverage.max_sample}}只有效行情。前一交易日上涨比例≥45%、跌幅≥5%的股票占比<5%才通过。</p>
 <div class="wb-mode"><button v-for="(s,i) in data.splits" :key="s.label" :class="{active:index===i}" @click="index=i">{{s.label}}</button><select v-model="policy"><option v-for="p in policies" :key="p" :value="p">{{label(p)}}</option></select></div>
 <PagedList :items="active.variants" :reset-key="[index,policy].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>条件</th><th>入选 / 共同样本</th><th>平均净变化</th><th>盈利占比</th><th>中位数</th><th>成本加倍</th><th>按日重采样区间</th></tr></thead><tbody><tr v-for="v in pageRows" :key="v.variant"><td>{{v.label}}</td><td>{{v.selected}} / {{v.common_count}}</td><td>{{pct(row(v).mean_net_pct)}}</td><td>{{pctPoint(row(v).win_rate)}}</td><td>{{pct(row(v).median_net_pct)}}</td><td>{{pct(row(v).stress_mean)}}</td><td>{{row(v).day_interval?.map(pct).join(' ~ ')||'样本不足'}}</td></tr></tbody></table></div></PagedList>
 <p class="wb-footnote">成本假设0.4个百分点，压力测试0.8个百分点。相同方案的退出用共同样本；不同筛选方案样本仍不同，不能把全部差异归因为市场过滤。历史价格研究，非账户收益。</p>
 <details><summary>结果是否依赖少数日期、股票或题材 · 固定T+5</summary><PagedList :items="active.variants" :reset-key="[index,policy].join('|')" v-slot="{rows: pageRows}"><div v-for="v in pageRows" :key="v.variant"><h4>{{v.label}}</h4><p v-for="g in v.concentration_t5" :key="g.dimension" class="wb-footnote">暂去掉贡献最大的{{dims[g.dimension]}} {{g.best_group||'—'}}（{{g.removed_count}}笔），剩余平均净变化 {{pct(g.remaining_mean)}}。</p></div></PagedList><p class="wb-footnote">只作依赖性检查，原统计并未删除这些样本。</p></details>
 <details><summary>固定规则、数据缺口与研究限制</summary><p v-for="s in data.rules" :key="s">{{s}}</p><PagedList :items="active.variants" :reset-key="[index,policy].join('|')" v-slot="{rows: pageRows}"><p v-for="v in pageRows" :key="v.variant" class="wb-footnote">{{v.label}}：跨边界排除{{v.boundary_excluded}}笔；{{JSON.stringify(v.all_rows.find(r=>r.policy===policy)?.statuses)}}</p></PagedList><p v-for="s in data.limitations" :key="s" class="wb-footnote">{{s}}</p></details>
</section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,computed,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),index=ref(2),policy=ref('close5'),policies=['close1','close3','close5','tp3_sl5','tp5_sl5'],active=computed(()=>data.value?.splits[index.value]),row=v=>v.rows.find(r=>r.policy===policy.value),pct=v=>v==null?'—':Number(v).toFixed(2)+'%',label=k=>k.startsWith('close')?'第'+k.slice(5)+'日收盘':k.replace(/^tp(\d+)_sl(\d+)$/,'止盈$1% / 止损$2%'),dims={day:'入场日期',code:'股票',theme:'题材'}
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/market-confirm-v3')).data}catch{data.value=null}})
</script>
