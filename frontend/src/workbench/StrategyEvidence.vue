<template>
 <section v-if="compact" class="strategy-strip"><b>策略验证</b><span v-for="s in data?.strategies?.filter(x=>x.origin==='historical') || []" :key="s.name">{{ s.name.startsWith('主')?'主策略':'对照' }}共同样本 <strong>{{ s.common_count }}</strong></span><span class="strategy-stage">{{ data?.decision ? '固定规则 · 纸面观察' : '读取证据…' }}</span><button class="wb-text-button" @click="$emit('open','replay')">胜率与盈亏比 ↗</button><small v-if="error">{{ error }}</small></section>
 <section v-else class="wb-panel strategy-evidence"><div class="wb-panel-title"><div><h3>策略验证台</h3><span>同样本、扣费后，再比较胜率与盈亏结构</span></div><button class="wb-button small" @click="load">更新统计</button></div>
 <p v-if="error" class="wb-notice error">{{ error }}</p>
 <div class="strategy-tabs"><button v-for="(s,i) in data?.strategies || []" :key="s.name" :class="{active:index===i}" @click="index=i"><b>{{ s.name }}</b><span>{{ s.origin==='prospective'?'实时确认记录':s.origin==='reconstructed'?'近期盘后重建':'历史重建' }} · 共同样本 {{ s.common_count }}</span></button></div>
 <template v-if="selected"><p v-if="selected.period_start" class="wb-footnote">冻结信号 {{selected.period_start}} — {{selected.period_end}} · {{selected.signal_count}}条 / {{selected.signal_days}}个交易日 · 入场参考 {{selected.entry_time}}</p><div class="strategy-verdict"><strong>{{ selected.state_label }}</strong><span>{{ selected.reasons.join(' · ') || '仍需独立验证与组合风险核验' }}</span></div>
 <div class="strategy-kpis"><article><small>共同成熟样本</small><b>{{ selected.common_count }}<em> / 30</em></b></article><article><small>入场日期</small><b>{{ selected.entry_days }}<em> / 20天</em></b></article><article><small>固定T+1胜率</small><b>{{ pctPoint(selected.holds[0].win_rate) }}</b></article><article><small>T+1净期望 / 笔</small><b :class="tone(selected.holds[0].mean_net_pct)">{{ pct(selected.holds[0].mean_net_pct) }}</b></article></div>
 <div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>退出周期</th><th>赢 / 亏 / 平</th><th>胜率 · 95%区间</th><th>净期望 / 笔</th><th>盈亏比</th><th>盈利因子</th><th>最差单笔</th></tr></thead><tbody><tr v-for="r in selected.holds" :key="r.hold"><td>T+{{ r.hold }}</td><td>{{ r.wins }} / {{ r.losses }} / {{ r.flat }}</td><td>{{ pctPoint(r.win_rate) }}<small>{{ r.win_interval ? r.win_interval.map(pctPoint).join('–') : '样本不足' }}</small></td><td :class="tone(r.mean_net_pct)">{{ pct(r.mean_net_pct) }}</td><td>{{ ratio(r.payoff_ratio) }}</td><td>{{ ratio(r.profit_factor) }}</td><td :class="tone(r.worst_trade_pct)">{{ pct(r.worst_trade_pct) }}</td></tr></tbody></table></div>
 <details><summary>各持有期独立样本（不能横向选最优）</summary><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>持有期</th><th>可评估笔数</th><th>正收益比例</th><th>平均净变化</th><th>盈利因子</th></tr></thead><tbody><tr v-for="r in selected.holds" :key="r.hold"><td>T+{{r.hold}}</td><td>{{r.individual_count}}</td><td>{{pctPoint(r.individual_metrics?.win_rate)}}</td><td>{{pct(r.individual_mean)}}</td><td>{{ratio(r.individual_metrics?.profit_factor)}}</td></tr></tbody></table></div><p class="wb-footnote">各行可能包含不同股票；涨跌停无法卖出、证据缺失和未到期不当作0收益。比较持有时长请看上面的共同样本。</p></details>
 <div class="wb-tags"><span v-for="(n,k) in selected.excluded" :key="k">{{ exclusion[k] || k }} {{ n }}</span><span v-if="selected.unconfirmed_signals">未计入实时确认业绩 {{ selected.unconfirmed_signals }} 条</span><span>账户回撤：尚无组合曲线</span></div>
 <details v-if="data?.kronos_lab?.available" class="wb-desk-detail"><summary>Kronos 融合实验（研究，不影响下单）</summary>
  <p>候选 {{ data.kronos_lab.candidates }} · 可评估 {{ data.kronos_lab.evaluated }} · 训练网格 {{ data.kronos_lab.training_grid_size }} 组 / 合格 {{ data.kronos_lab.training_qualified }} 组 · 双留后段通过 {{ data.kronos_lab.holdout_passed }} 组</p>
  <p class="wb-footnote">{{ data.kronos_lab.conclusion }} — {{ data.kronos_lab.decision }}</p>
  <div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>变体</th><th>退出</th><th>门限</th><th>训练笔数</th><th>训练净期望</th><th>训练胜率</th><th>留后段笔数</th><th>留后段净期望</th></tr></thead><tbody>
   <tr v-for="(c,i) in data.kronos_lab.holdout_candidates" :key="i"><td>{{ c.variant }}</td><td>{{ c.exit }}</td><td>{{ (c.gate || []).join(' / ') || '—' }}</td><td>{{ c.training_count ?? '—' }}</td><td :class="tone(c.training_mean_net_pct)">{{ pct(c.training_mean_net_pct) }}</td><td>{{ pct(c.training_win_rate) }}</td><td>{{ c.validation?.count ?? '—' }}</td><td :class="tone(c.validation?.mean_net_pct)">{{ pct(c.validation?.mean_net_pct) }}</td></tr>
  </tbody></table></div>
  <p class="wb-footnote">生成于 {{ data.kronos_lab.generated_at }} · 研究专用，不解除冻结、不写交易代码</p>
 </details>
 <details class="wb-desk-detail"><summary>样本与升级门槛</summary><p>项目门槛：共同成熟样本≥30、覆盖≥20个入场日期、固定T+1净期望为正、盈利因子≥1.2，且无未核验退出。历史重建须再做独立前瞻验证。这里的门槛不是市场通用胜率，也不会自动修改入场规则。</p><p>{{ data.note }}</p><p>数据截至 {{ selected.asof || '前瞻记录当前状态' }} · 生成 {{ selected.generated_at || data.as_of }}。全赢但无亏损样本时，盈亏比与盈利因子显示缺失，不显示无穷大。</p></details></template>
 </section>
</template>
<script setup>
import {pctPoint} from './displayText.js'
import {ref,computed,onMounted,onUnmounted} from 'vue'
import axios from 'axios'
defineProps({compact:Boolean});defineEmits(['open'])
const data=ref(null),error=ref(''),index=ref(0);let alive=true,seq=0
const selected=computed(()=>data.value?.strategies?.[index.value])
const pct=n=>n==null?'—':Number(n).toFixed(2)+'%'
const ratio=n=>n==null?'—':Number(n).toFixed(2)
const tone=n=>n==null?'':n>0?'wb-up':n<0?'wb-down':''
const exclusion={not_entered:'未触发',unknown:'入场待核验',unresolved_exit:'退出未完成/待核验',incomplete_paths:'持有期路径缺失',invalid_t1:'T+1日期异常',duplicate:'重复样本'}
async function load(){const id=++seq;try{const r=await axios.get('/api/workbench/strategy-evidence');if(alive&&id===seq){data.value=r.data;error.value=''}}catch{if(alive&&id===seq)error.value='策略统计暂不可读'}}
onMounted(load);onUnmounted(()=>{alive=false;seq++})
</script>
<style scoped>
.strategy-strip{display:flex;gap:18px;align-items:center;flex-wrap:wrap;background:#eef2f6;border:1px solid #cad3df;border-left:3px solid #315f8e;padding:8px 12px;margin-bottom:10px;font-size:12px;color:#506176}.strategy-strip>b{color:#273e55}.strategy-strip strong{color:#273e55;margin-left:5px}.strategy-strip button{margin-left:auto}.strategy-stage{font-size:12px}.strategy-tabs{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;margin:12px 0}.strategy-tabs button{display:grid;gap:5px;text-align:left;padding:10px;border:1px solid #cad3df;border-radius:5px;background:#edf1f5;color:#33485e}.strategy-tabs button.active{border-color:#315f8e;background:#dfe8f1;box-shadow:inset 3px 0 #315f8e}.strategy-tabs b{font-size:12px}.strategy-tabs span{font-size:12px;color:#52677e}.strategy-verdict{display:flex;align-items:center;gap:16px;background:#ebe7de;padding:10px 12px;color:#735729;font-size:12px}.strategy-verdict strong{white-space:nowrap}.strategy-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;border:1px solid #cad3df;background:#cad3df;margin:12px 0}.strategy-kpis article{padding:12px;background:#f3f5f7;display:grid;gap:8px}.strategy-kpis small{font-size:12px;color:#52677e}.strategy-kpis b{font-size:25px;font-variant-numeric:tabular-nums}.strategy-kpis em{font-size:12px;font-weight:normal;font-style:normal;color:#52677e}@media(max-width:800px){.strategy-tabs,.strategy-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.strategy-verdict{display:block}.strategy-strip{gap:8px}.strategy-strip button{margin-left:0}}
</style>
