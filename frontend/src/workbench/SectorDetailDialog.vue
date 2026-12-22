<template>
  <dialog ref="dialog" class="sector-detail-dialog"
    :aria-label="detail ? '板块详情 · '+detail.title : '板块详情'"
    @cancel.prevent="emit('close')" @click.self="backdrop">
    <article v-if="detail" class="sector-card">
      <header class="sector-card-head">
        <div>
          <p>{{ detail.context }}</p>
          <h2>{{ detail.title }} <small v-if="detail.code">{{ detail.code }}</small></h2>
        </div>
        <button type="button" autofocus aria-label="关闭板块详情" @click="emit('close')">
          <span aria-hidden="true">×</span>
        </button>
      </header>
      <div class="sector-card-body">
        <dl class="sector-values">
          <div v-for="metric in detail.metrics" :key="metric.label">
            <dt>{{ metric.label }}</dt>
            <dd :class="metric.tone">{{ metric.value }}</dd>
          </div>
        </dl>
        <div class="sector-overlay-row">
          <button type="button" class="sector-kline-btn" @click="klineOpen=true">板块K线图 · {{ detail.title }}</button>
          <button type="button" class="sector-overlay-pick" :aria-pressed="picked"
            :title="'在个股分时图上叠加「'+detail.title+'」成分等权中位线（本地聚合，非官方指数）'"
            @click="toggleOverlay({kind:'sector', name:detail.title})">
            {{picked?'取消叠加分时':'＋ 叠加到分时图'}} · {{detail.title}}
          </button>
        </div>
        <dl class="sector-times">
          <div><dt>交易日</dt><dd><time :datetime="detail.day">{{ detail.day }}</time></dd></div>
          <div><dt>{{ detail.timeLabel }}</dt><dd><time v-if="detail.at" :datetime="detail.at">{{ sectorTimeText(detail.at) }}</time><template v-else>未记录</template></dd></div>
          <div v-if="detail.archiveAt"><dt>面板归档时间</dt><dd><time :datetime="detail.archiveAt">{{ timestamp(detail.archiveAt) }}</time></dd></div>
        </dl>
        <section v-if="memberQuery" class="sector-members" aria-label="当日板块成分">
          <p v-if="!members" role="status">正在读取当日成分…</p>
          <template v-else-if="members.status==='error'">
            <p role="status">{{ members.reason }} <button type="button" class="wb-button small" @click="loadMembers(memberQuery)">重试</button></p>
          </template>
          <p v-else-if="members.status==='missing'" role="status">{{ members.reason }}</p>
          <template v-else>
            <h3>{{ members.label }} <small>{{ members.status==='partial'?'已核验 ':'' }}{{ members.items.length }} 只</small></h3>
            <small v-if="members.source_at">成分截面 {{ sectorTimeText(members.source_at) }}</small>
            <p v-if="members.reason">{{ members.reason }}</p>
            <small v-else-if="members.received_at">{{members.received_at.slice(0,10)>detail.day?'盘后补录':'采集时间'}} {{ sectorTimeText(members.received_at) }}</small>
            <input v-if="members.items.length>10 || memberSearch" v-model.trim="memberSearch" type="search"
              aria-label="筛选板块成分" placeholder="查名称或代码"/>
            <button v-for="row in memberPager.rows" :key="row.code" type="button" class="sector-member"
              :data-member-code="row.code" @click="openMember(row,$event.currentTarget)">
              <strong>{{ row.name || row.code }}</strong>
              <template v-if="detail.peerQuery">
                <span>{{row.time}}</span><b :class="row.pct>0?'wb-up':row.pct<0?'wb-down':''">{{row.pct>0?'+':''}}{{row.pct.toFixed(2)}}%</b>
              </template>
              <span>{{ row.code }} ›</span>
            </button>
            <p v-if="memberSearch && !memberPager.total">没有匹配的成分股</p>
            <PagerBar v-if="memberPager.total>10" :pager="memberPager"/>
          </template>
        </section>
      </div>
    </article>
  </dialog>
  <SectorKDialog :anchor-day="detail?.day" v-if="klineOpen" :name="detail?.title || ''" @close="klineOpen=false"/>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import axios from 'axios'
import { checkedSectorMembers, sectorTimeText, timestamp } from './marketPanelModel.js'
import {industryPeers} from './sectorDirections.js'
import {unpackScreen} from './screenViews.js'
import { usePager } from './pager.js'
import { useChartOverlay } from './workbenchContext.js'
import PagerBar from './PagerBar.vue'
import SectorKDialog from './SectorKDialog.vue'

const props = defineProps({detail: {type: Object, default: null}})
const { overlay: chartOverlay, toggleOverlay } = useChartOverlay()
const picked = computed(() => chartOverlay.value?.kind === 'sector' && chartOverlay.value.name === props.detail?.title)
const emit = defineEmits(['close','stock'])
const dialog = ref(null)
let opener
const members=ref(null),memberSearch=ref('')
const klineOpen=ref(false)
const memberQuery=computed(()=>props.detail?.peerQuery || props.detail?.memberQuery)
let quotes=null
const memberPager=usePager(computed(()=>members.value?.items || []),10,{
  sort:()=>props.detail?.peerQuery?(a,b)=>b.pct-a.pct:null,
  filter:()=>{const q=memberSearch.value;return q ? r=>r.code.includes(q) || String(r.name||'').includes(q) : null},
})
let pending

async function loadMembers(query) {
  pending?.abort()
  pending=null
  members.value=null
  if(!query)return
  const controller=new AbortController()
  pending=controller
  try {
    if(props.detail?.peerQuery){
      const phase=query.phase
      if(!quotes || quotes.day!==query.day || quotes.phase!==phase || Date.now()-quotes.at>30000) {
        const {data}=await axios.get('/api/workbench/screen',{params:{day:query.day,phase,mode:'short',view:'table'},signal:controller.signal,timeout:7000})
        if(pending!==controller)return
        if(data.date!==query.day)throw new Error('报价日期不符')
        quotes={day:query.day,phase,at:Date.now(),rows:unpackScreen(data).rows}
      }
      members.value=industryPeers(quotes.rows,query)
      return
    }
    const {data}=await axios.get('/api/workbench/sector-members',{params:query,signal:controller.signal,timeout:4500})
    if(pending===controller)members.value=checkedSectorMembers(query,data)
  } catch {
    if(pending===controller)members.value={status:'error',reason:'本地成分读取失败',items:[]}
  } finally {
    if(pending===controller)pending=null
  }
}

watch(memberQuery,query=>{
  memberSearch.value=''
  memberPager.reset()
  loadMembers(query)
},{immediate:true})

function openMember(stock,button) {
  const detail=props.detail, element=dialog.value, body=element?.querySelector('.sector-card-body')
  if(!memberQuery.value || !element?.open || !body)return
  const scrollTop=body.scrollTop
  element.close()
  emit('stock',{
    code:stock.code,name:stock.name,day:detail.day,
    onClose(){
      if(props.detail!==detail || !element.isConnected || element.open)return
      element.showModal()
      if(button.isConnected)button.focus({preventScroll:true})
      body.scrollTop=scrollTop
    }
  })
}

function dismiss() {
  if (!dialog.value?.open) return
  dialog.value.close()
  if (opener?.isConnected) opener.focus({preventScroll: true})
  opener = null
}

function backdrop(event) {
  const rect = dialog.value.getBoundingClientRect()
  if (event.clientX < rect.left || event.clientX > rect.right ||
      event.clientY < rect.top || event.clientY > rect.bottom) emit('close')
}

watch([dialog, () => props.detail], ([element, detail]) => {
  if (!detail) return dismiss()
  if (element && !element.open) {
    opener = document.activeElement
    element.showModal()
  }
}, {flush: 'post'})

onBeforeUnmount(()=>{pending?.abort();pending=null;dismiss()})
</script>

<style scoped>
.sector-detail-dialog {
  position: fixed;
  inset: 50% auto auto 50%;
  transform: translate(-50%,-50%);
  width: min(720px, calc(100vw - 48px));
  max-width: none;
  max-height: calc(100dvh - 48px);
  margin: 0;
  padding: 0;
  overflow: hidden;
  box-sizing: border-box;
  color: var(--text);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 12px;
  box-shadow: 0 12px 40px rgb(9 18 33 / 25%);
}
.sector-detail-dialog::backdrop { background: rgb(12 22 38 / 36%); }
:global(html:has(.sector-detail-dialog[open])) { overflow: hidden; scrollbar-gutter: stable; }
.sector-card { display: flex; flex-direction: column; max-height: calc(100dvh - 50px); }
.sector-card-head {
  display: flex; align-items: center; justify-content: space-between; gap: 16px;
  flex: none; padding: 16px 20px; background: var(--surface-2); border-bottom: 1px solid var(--line);
}
.sector-card-head p { margin: 0 0 4px; color: var(--text-2); font-size: 13px; }
.sector-card-head h2 { margin: 0; color: var(--text); font-size: 22px; line-height: 1.25; overflow-wrap: anywhere; }
.sector-card-head h2 small { color: var(--text-2); font: 13px var(--wb-font, sans-serif); }
.sector-card-head button {
  flex: none; display: grid; place-items: center; width: 40px; height: 40px;
  border: 1px solid var(--line); border-radius: 8px; background: var(--surface);
  color: var(--text-2); font: inherit; font-size: 24px; cursor: pointer;
}
.sector-card-head button:is(:hover,:focus-visible) { color: var(--accent); border-color: var(--accent); }
.sector-card-body { padding: 16px 20px; min-height: 0; overflow: auto; overscroll-behavior: contain; }
.sector-values { display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); gap: 16px; margin: 0; }
.sector-card dt { color: var(--text-2); font-size: 13px; line-height: 1.45; }
.sector-card dd { margin: 0; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.sector-values dd { margin-top: 4px; font-size: 19px; font-weight: 650; line-height: 1.35; }
.sector-times { display: grid; gap: 4px; margin: 16px 0 0; padding-top: 12px; border-top: 1px solid var(--line); }
.sector-times div { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.sector-times dd { color: var(--text-2); text-align: right; font-size: 13px; }
.sector-members { display: grid; gap: 6px; margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--line); }
.sector-members :is(h3,p) { margin: 0; }
.sector-members h3 { font-size: 15px; }
.sector-members :is(small,p) { color: var(--text-2); font-size: 13px; }
.sector-members input { min-height: 36px; width: 100%; box-sizing: border-box; background: var(--surface-2); color: var(--text); border: 1px solid var(--line); border-radius: 6px; padding-inline: 8px; }
.sector-member { min-height: 36px; display: flex; align-items: center; justify-content: space-between; gap: 8px; border: 1px solid var(--line); border-radius: 6px; padding: 4px 8px; color: var(--text); background: var(--surface-2); cursor: pointer; }
.sector-member span { color: var(--text-2); font-variant-numeric: tabular-nums; }
@media (min-width:701px){
  .sector-values{grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
  .sector-values dd{font-size:17px}
  .sector-member:has(b){display:grid;grid-template-columns:1.4fr 1fr 1fr 1fr;text-align:right;padding-inline:16px}
  .sector-member strong{text-align:left}
}
@media (max-width: 700px) {
  .sector-member{font-size:12px;gap:4px}
  :global(html:has(.sector-detail-dialog[open])) { scrollbar-gutter: auto; }
  .sector-detail-dialog {
    inset: auto 0 0; width: 100%; max-height: 80dvh; transform: none;
    border-radius: 16px 16px 0 0; border-bottom: 0;
  }
  .sector-card { max-height: calc(80dvh - 2px); }
  .sector-card-body { padding-bottom: max(16px, env(safe-area-inset-bottom)); }
}
.sector-overlay-row{margin:8px 0 0}
.sector-overlay-pick{min-height:32px;padding:4px 10px;border:1px solid var(--line);border-radius:6px;background:transparent;color:var(--text-2);font:inherit;font-size:12px;cursor:pointer}
.sector-overlay-pick[aria-pressed=true],.sector-overlay-pick:hover{border-color:var(--overlay);color:var(--overlay)}
.sector-kline-btn{margin-right:8px;min-height:32px;padding:4px 10px;border:1px solid var(--line);border-radius:6px;background:transparent;color:var(--accent);font:inherit;font-size:12px;cursor:pointer}
.sector-kline-btn:hover{border-color:var(--accent);background:var(--accent-soft)}
</style>
