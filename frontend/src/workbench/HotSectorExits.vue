<template><section v-if="data?.ready" class="wb-panel"><h3>热点延续 · 分歧与退潮</h3>
 <div class="hot-rules"><span><b>延长观察</b>板块仍聚集＋核心有承接</span><span><b>分歧确认</b>首次转弱／连续两日转弱对照</span><span><b>个股优先</b>收盘亏损5%或回撤6%退出条件</span></div>
 <p class="wb-footnote">盘后判断 → 下一交易日开盘参考，遵守T+1；最长5交易日。只延长研究观察，不自动加仓或改变线上退出规则。市场热度目前使用历史涨停档案代理。</p>
 <div class="wb-mode"><button v-for="(s,i) in data.summaries" :key="s.period" :class="{active:index===i}" @click="index=i">{{s.period}}</button></div>
 <p class="wb-footnote">{{active.signals}}笔候选 · {{active.common_count}}笔共同可评估样本 · 五种退出采用同一批股票与日期。往返成本假设0.4个百分点，非账户收益。</p>
 <PagedList :items="active.rows" :reset-key="index" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>退出条件</th><th>平均净变化</th><th>盈利占比</th><th>平均持有交易日</th><th>最差单笔</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.policy"><td>{{r.label}}</td><td>{{pct(r.mean_net_pct)}}</td><td>{{pctPoint(r.win_rate)}}</td><td>{{r.mean_held??'—'}}</td><td>{{pct(r.worst_trade_pct)}}</td></tr></tbody></table></div></PagedList>
 <details><summary>退出原因与未核验样本</summary><PagedList :items="active.rows" :reset-key="index" v-slot="{rows: pageRows}"><p v-for="r in pageRows" :key="r.policy"><b>{{r.label}}</b>：{{statusText(r.statuses)}}<span v-if="r.policy.startsWith('hot')">；共同样本退出：{{statusText(r.exit_reasons)}}</span></p></PagedList></details>
 <details><summary>最近已完成样本 · 看逐日判断</summary><PagedList :items="data.examples" :size="6" :reset-key="index" v-slot="{rows: pageRows}"><details v-for="s in pageRows" :key="s.day+s.code"><summary>{{s.day}} · {{s.name}} {{s.code}} · {{s.theme||'题材未知'}}</summary><p class="wb-footnote">事先确定的核心候选：{{s.leaders.join('、')||'缺失'}}。以下为连续两日转弱方案。</p><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>观察日</th><th>板块涨停</th><th>市场涨停</th><th>核心仍强</th><th>判断</th></tr></thead><tbody><tr v-for="t in s.paths.hot_confirm.trace" :key="t.day"><td>{{t.day}}</td><td>{{t.sector_count??'—'}}</td><td>{{t.market_count??'—'}}</td><td>{{t.core_strong==null?'待核验':t.core_strong?'是':'否'}}</td><td>{{t.reason}}</td></tr></tbody></table></div><p>参考退出 {{s.paths.hot_confirm.exit_day}} · 净变化 {{pct(s.paths.hot_confirm.net_pct)}}</p></details></PagedList></details>
 <details><summary>热点定义与限制</summary><p v-for="s in data.limitations" :key="s" class="wb-footnote">{{s}}</p></details>
</section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,computed,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),index=ref(0),active=computed(()=>data.value?.summaries[index.value]),pct=v=>v==null?'—':Number(v).toFixed(2)+'%'
const labels={reference:'可评估',blocked_proxy:'疑似无法成交',missing_daily:'缺日线',adjustment_gap:'除权衔接异常',unknown_context:'环境待核验',pending:'未到期',stock_risk:'个股风险',market_cooling:'市场转弱',sector_cooling:'板块转弱',core_weak:'核心转弱',time_limit:'持有上限',fixed:'固定退出'},statusText=o=>Object.entries(o).map(([k,v])=>(labels[k]||k)+' '+v).join('；')
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/hot-sector-exits')).data}catch{data.value=null}})
</script>
<style scoped>.hot-rules{display:flex;flex-wrap:wrap;gap:8px}.hot-rules span{padding:8px 12px;background:var(--wb-soft,#eef3f8);border-radius:6px;font-size:12px}.hot-rules b{display:block;font-size:14px;margin-bottom:3px}</style>
