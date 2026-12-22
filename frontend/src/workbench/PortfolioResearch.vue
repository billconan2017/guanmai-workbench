<template>
<details v-if="data?.ready" class="wb-panel">
  <summary>资金约束回放 · 旧版研究 · 10万元 / 最多5只</summary>
  <p class="wb-notice">{{data.decision}}</p><p class="wb-footnote">原研究本金 100,000 元 · 单只≤2万元 · T+1 · 已含费用与滑点。收益独立于当前模拟账户。</p><div class="wb-mode"><button v-for="(s,i) in data.splits" :key="s.label" :class="{active:index===i}" @click="index=i">{{s.label}}</button></div><PagedList :items="data.splits[index].rows" :reset-key="index" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>方案</th><th>持有</th><th>完成笔数</th><th>账户净变化</th><th>最大回撤</th><th>盈利占比</th><th>滑点加倍</th><th>扣除最佳一笔*</th><th>核验</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.key"><td>{{r.label}}</td><td>{{r.hold}}日</td><td>{{r.normal.closed}}</td><td>{{pct(r.normal.return_pct)}}</td><td>{{pct(r.normal.max_drawdown_pct)}}</td><td>{{pctPoint(r.normal.win_rate)}}</td><td>{{pct(r.stress.return_pct)}}</td><td>{{pct(r.normal.without_best_trade_pnl_pct)}}</td><td>{{r.normal.complete&&r.stress.complete?'完整':'存在未决，仅暂估'}}</td></tr></tbody></table></div></PagedList><details><summary>资金规则、跳过原因与数据限制</summary><p v-for="s in data.rules" :key="s" class="wb-footnote">{{s}}</p><p v-for="r in data.splits[index].rows" :key="r.key" class="wb-footnote">{{r.label}} / {{r.hold}}日：跳过 {{JSON.stringify(r.normal.skips)}}；异常 {{JSON.stringify(r.normal.problems)}}；未平仓 {{r.normal.open_positions}}。</p><p v-for="s in data.limitations" :key="s" class="wb-footnote">{{s}}</p></details>
</details>
</template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),index=ref(2),pct=v=>v==null?'—':Number(v).toFixed(2)+'%'
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/portfolio-v4')).data}catch{data.value=null}})
</script>
