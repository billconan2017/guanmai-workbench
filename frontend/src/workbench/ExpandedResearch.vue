<template><section class="wb-panel" v-if="data?.ready">
 <h3>扩大样本 · 涨停与承接研究</h3>
 <div class="sample-counts"><span><b>{{data.coverage.stock_days.toLocaleString()}}</b> 个股×信号日</span><span><b>{{data.coverage.unique_codes}}</b> 只股票</span><span><b>{{data.coverage.signal_sessions}}</b> 个信号日</span><span><b>{{data.coverage.minute_reconstructed}} / {{data.coverage.minute_selected}}</b> 分钟重建 / 抽样</span></div>
 <div class="sample-controls"><select v-model="mode"><option value="minute">分钟承接对照</option><option value="daily">全部涨停日线对照</option></select><select v-model="year"><option>2025</option><option>2026</option></select><select v-model="board"><option v-for="b in boards" :key="b">{{b}}</option></select><select v-model.number="hold"><option v-for="h in [1,2,3,5,10]" :value="h" :key="h">持有 {{h}} 个交易日</option></select></div>
 <p class="wb-footnote">{{data.requested_start}} — {{data.requested_end}} · 往返成本假设0.4% · 价格参考，非实际成交收益。不同持有期有效样本可能不同，不能直接判定最佳卖出时间。</p>
 <PagedList :items="rows" :reset-key="[mode,year,board,hold].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>条件</th><th>候选 / 有效</th><th>平均净变化</th><th>盈利占比</th><th>盈利占比区间</th><th>盈利总额 / 亏损总额</th><th>未评估</th><th v-if="mode==='minute'">剔除盈利 / 亏损或持平</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.rule||r.group"><td>{{labels[r.rule||r.group]}}</td><td>{{r.signals}} / {{r.count}}</td><td>{{pct(r.mean_net_pct)}}</td><td>{{pctPoint(r.win_rate)}}</td><td>{{r.win_interval?.map(pctPoint).join(' ~ ')||'—'}}</td><td>{{r.profit_factor??'—'}}</td><td :title="JSON.stringify(r.statuses)">{{r.signals-r.count}}</td><td v-if="mode==='minute'">{{r.removed_winners}} / {{r.removed_losers}}</td></tr></tbody></table></div></PagedList>
 <p class="wb-footnote">{{mode==='minute'?'每个信号日按四类板块分别固定抽取最多5只；首5分钟收阳为基准，新增过滤逐项对照。缺完整竞价及当时市场情绪，未自动替换综合策略。':'全量有效涨停档案去重，不再每日只取前三名；次日开盘涨幅须在−2%至4%，信号日成交额至少1亿元。龙虎榜缺档不能当作未上榜。'}}</p>
 <details><summary>月份覆盖与数据缺口</summary><p>分钟状态：{{stateText}}</p><PagedList :items="data.monthly" :reset-key="[mode,year,board,hold].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>月份</th><th>涨停档案 / 交易日</th><th>个股×日</th><th>分钟重建 / 抽样</th><th>日线T+1有效</th><th>平均净变化</th></tr></thead><tbody><tr v-for="m in pageRows" :key="m.month"><td>{{m.month}}</td><td>{{m.pool_sessions}} / {{m.expected_sessions}}</td><td>{{m.stock_days}}</td><td>{{m.minute_reconstructed}} / {{m.minute_selected}}</td><td>{{m.t1_metrics.count}}</td><td>{{pct(m.t1_metrics.mean_net_pct)}}</td></tr></tbody></table></div></PagedList></details>
 <details><summary>样本口径与限制</summary><p class="wb-footnote">同日、同股样本存在相关性；上表区间未校正这种相关性。排除缺失及疑似无法成交样本可能影响结果，不能当作组合收益。</p><p v-for="s in data.limitations" :key="s" class="wb-footnote">{{s}}</p></details>
</section><p v-else class="wb-footnote">{{error?'扩大样本报告读取失败，请刷新重试。':'扩大样本报告尚未生成。'}}</p></template>
<script setup>
import {pctPoint} from './displayText.js'
import PagedList from './PagedList.vue'
import {ref,computed,onMounted} from 'vue'
import axios from 'axios'
const data=ref(null),error=ref(false),mode=ref('minute'),year=ref('2025'),board=ref('全部'),hold=ref(1)
const boards=['全部','主板','原中小板','创业板','科创板'],labels={baseline:'首5分钟收阳',close70:'收阳＋收盘位置≥70%',surge3:'收阳＋首5分钟涨幅≤3%',all_limits:'全部涨停',lhb_positive:'龙虎榜净买入为正',lhb_lowboard:'净买入为正＋1至2板'}
const states={reconstructed:'重建完成',missing_archive:'缺分钟档案',corrupt_archive:'档案损坏',invalid_minute:'分钟异常',missing_decision_minutes:'关键分钟缺失',minute_daily_mismatch:'日线核对不符',single_price_entry:'参考买点单一价'}
const rows=computed(()=>(data.value?.[mode.value+'_summary']||[]).filter(r=>r.year===year.value&&r.board===board.value&&r.hold===hold.value)),stateText=computed(()=>Object.entries(data.value?.coverage.minute_states||{}).map(([k,v])=>(states[k]||k)+' '+v).join('；')),pct=v=>v==null?'—':Number(v).toFixed(2)+'%'
onMounted(async()=>{try{data.value=(await axios.get('/api/workbench/expanded-strategy-sample')).data}catch{error.value=true}})
</script>
<style scoped>.sample-counts,.sample-controls{display:flex;flex-wrap:wrap;gap:12px;margin:10px 0}.sample-counts span{padding:6px 10px;background:var(--wb-soft,#eef3f8);border-radius:6px}.sample-counts b{font-size:18px;margin-right:5px}.sample-controls select{padding:5px;border:1px solid #b8c7d8;border-radius:4px;background:transparent;color:inherit}</style>
