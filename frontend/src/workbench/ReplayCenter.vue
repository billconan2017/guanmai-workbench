<template><div class="replay-space"><div class="research-heading"><div><span class="section-kicker">RESEARCH LAB</span><h2>回溯研究 <HelpTip>历史数据用于验证规则；包括训练段的结果不能视作独立实盘业绩。每日虚拟账户结果请到“模拟账户”查看。</HelpTip></h2></div><span class="quiet-tag">研究结果 · 非实时收益</span></div><nav class="research-tabs" aria-label="回溯分类"><button v-for="t in tabs" :key="t[0]" :class="{active:tab===t[0]}" @click="tab=t[0]">{{t[1]}}</button></nav><template v-if="tab==='session'"><ArchiveAccount :day="day" :account="account" @stock="$emit('stock',$event)"/><section class="wb-panel"><div class="wb-panel-title"><h3>当日决策</h3><span>{{day}}</span></div><PagedList scroll :items="decisions" :reset-key="[day,tab].join('|')" v-slot="{rows: pageRows}"><div v-for="d in pageRows" :key="d.signal_id || d.code" class="decision-compact-row"><button class="wb-text-button" @click="$emit('stock',{code:d.code,day})">{{d.name || d.code}} <small>{{d.code}}</small></button><b>{{decisionLabel(d)}}</b><span :title="d.reason">{{shortReason(d.reason)}}</span></div></PagedList><EmptyState v-if="!decisions.length" compact title="当日暂无已归档决策。"/></section></template><ShortMonthly v-else-if="tab==='monthly'"/><ExtendedHolds v-else-if="tab==='holds'"/><template v-else-if="tab==='recent'"><RecentReplay primary/><EntryFilterAudit/></template><template v-else-if="tab==='context'"><MarketConfirmV3/><PortfolioResearch/></template><template v-else-if="tab==='evidence'"><StrategyEvidence/><PaperObserver/></template><template v-else><details class="wb-panel"><summary>策略迭代与退出对照</summary><EvolvedV2/><EvolvedResearch/><FiveDayExits/><HotSectorExits/><StrategyWalkforward/></details><details class="wb-panel"><summary>扩大样本与持有研究</summary><ExpandedResearch/><HoldingResearch/><ContextReplay/></details><SampleResearch endpoint="/api/workbench/limit-lhb-iteration" title="涨停＋龙虎榜超短研究"/><details class="wb-panel"><summary>早期基准与旧策略</summary><LegacyReplay/><SampleResearch/><ExitStudy/></details></template></div></template>
<script setup>
import {decisionLabel} from './executionStatus.js'
import EmptyState from './EmptyState.vue'
import PagedList from './PagedList.vue'
import {ref,computed} from 'vue'
import ArchiveAccount from './ArchiveAccount.vue'
import {useWorkbenchContext} from './workbenchContext.js'
import {shortReason} from './displayText.js'
defineEmits(['stock'])
const {day,account}=useWorkbenchContext()
const decisions=computed(()=>account.value?.days?.find(d=>d.day===day.value)?.decisions || [])
import HelpTip from './HelpTip.vue'
import ExtendedHolds from './ExtendedHolds.vue'
import ShortMonthly from './ShortMonthly.vue'
import PortfolioResearch from './PortfolioResearch.vue'
import MarketConfirmV3 from './MarketConfirmV3.vue'
import EvolvedV2 from './EvolvedV2.vue'
import EvolvedResearch from './EvolvedResearch.vue'
import FiveDayExits from './FiveDayExits.vue'
import HotSectorExits from './HotSectorExits.vue'
import StrategyWalkforward from './StrategyWalkforward.vue'
import ExpandedResearch from './ExpandedResearch.vue'
import SampleResearch from './SampleResearch.vue'
import ContextReplay from './ContextReplay.vue'
import HoldingResearch from './HoldingResearch.vue'
import EntryFilterAudit from './EntryFilterAudit.vue'
import ExitStudy from './ExitStudy.vue'
import StrategyEvidence from './StrategyEvidence.vue'
import LegacyReplay from './LegacyReplay.vue'
import RecentReplay from './RecentReplay.vue'
import PaperObserver from './PaperObserver.vue'
const tab=ref('session'),tabs=[['session','当日回放'],['monthly','月度表现'],['holds','持仓时间'],['recent','近期回放'],['context','市场环境'],['evidence','证据核验'],['archive','研究归档']]
</script>
