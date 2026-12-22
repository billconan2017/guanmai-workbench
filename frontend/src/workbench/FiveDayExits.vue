<template><section v-if="data?.ready" class="wb-panel"><h3>五个可卖交易日 · 卖点与80%目标</h3>
 <p class="wb-notice">{{data.target_passed?'研究目标通过，仍需独立前瞻核验':'未达到80%胜率且扣费盈利的验证目标'}} · {{data.training_selected?'训练选中 '+label(data.training_selected):'训练期没有符合净收益要求的方案，未更新线上规则'}}</p>
 <div class="wb-mode"><button v-for="(s,i) in data.splits" :key="s.label" :class="{active:index===i}" @click="index=i">{{s.label}}</button></div>
 <p class="wb-footnote">{{active.signals}}笔候选 → {{active.common_count}}笔共同可评估样本。买入当天不卖；从下一交易日起计算1—5日。五日内最高价曾出现净盈利窗口：{{pctPoint(active.curve[4].ever_positive_high_rate)}}，这是事后价格上限，不是可兑现胜率。</p>
 <div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>固定卖出日</th><th>收盘平均净变化</th><th>收盘盈利占比</th><th>截至该日曾出现盈利价格</th></tr></thead><tbody><tr v-for="r in active.curve" :key="r.held"><td>第{{r.held}}交易日</td><td>{{pct(r.mean_net_pct)}}</td><td>{{pctPoint(r.win_rate)}}</td><td>{{pctPoint(r.ever_positive_high_rate)}}（非策略胜率）</td></tr></tbody></table></div>
 <details open><summary>止盈止损对照 · 盈利次数与亏损金额一起看</summary><PagedList :items="active.rows.filter(x=>x.policy.startsWith('tp'))" :reset-key="index" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>规则</th><th>净盈利占比</th><th>平均净变化</th><th>盈利总额/亏损总额</th><th>最差单笔</th><th>同日双触发</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.policy"><td>{{label(r.policy)}}</td><td>{{pctPoint(r.win_rate)}}</td><td>{{pct(r.mean_net_pct)}}</td><td>{{r.profit_factor??'—'}}</td><td>{{pct(r.worst_trade_pct)}}</td><td>{{r.ambiguous}}</td></tr></tbody></table></div></PagedList></details>
 <p class="wb-footnote">止盈止损同日触及，日线无法分辨先后，暂按止损优先；尚需分钟级成交路径核验。目标价、止损价并非保证成交价。成本假设0.4个百分点，五日未触发则收盘退出。</p>
 <details><summary>最近样本的五日价格路径</summary><PagedList :items="data.examples" :size="6" :reset-key="index" v-slot="{rows: pageRows}"><details v-for="s in pageRows" :key="s.day+s.code"><summary>{{s.day}} · {{s.name}} {{s.code}} · 参考买价 {{s.entry_price}}</summary><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>可卖日期</th><th>开盘净变化</th><th>收盘净变化</th><th>最高价净变化</th><th>最低价净变化</th></tr></thead><tbody><tr v-for="c in s.curve" :key="c.day"><td>{{c.day}}</td><td>{{pct(c.open_net_pct)}}</td><td>{{pct(c.close_net_pct)}}</td><td>{{pct(c.high_net_pct)}}（事后）</td><td>{{pct(c.low_net_pct)}}（事后）</td></tr></tbody></table></div></details></PagedList></details>
 <details><summary>缺口、受阻与研究限制</summary><p>候选五日状态：{{JSON.stringify(active.window_states)}}；跨分段边界排除 {{active.boundary_excluded}}笔。完整窗口 {{active.complete_windows}}笔，所有规则均可核验 {{active.common_count}}笔。</p><p v-for="(v,k) in active.all_statuses" :key="k" class="wb-footnote">{{label(k)}}：{{JSON.stringify(v)}}</p><p v-for="s in data.limitations" :key="s" class="wb-footnote">{{s}}</p></details>
</section></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,computed,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),index=ref(2),active=computed(()=>data.value?.splits[index.value]),pct=v=>v==null?'—':Number(v).toFixed(2)+'%',label=k=>k.startsWith('close')?'第'+k.slice(5)+'日收盘':k.replace(/^tp(\d+)_sl(\d+)$/,'止盈$1% / 止损$2%')
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/five-day-exits')).data}catch{data.value=null}})
</script>
