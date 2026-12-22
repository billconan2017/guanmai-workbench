<template>
  <dialog ref="dlg" class="sk-dialog" :aria-label="(resolved?.name || query || '板块')+' 板块K线'" @cancel.prevent="close" @click.self="backdrop">
    <article class="sk-card">
      <header class="sk-head">
        <div>
          <small>{{ resolved ? (resolved.kind === 'concept' ? '概念' : '行业') + ' · ' + resolved.code : '板块K线' }}</small>
          <h2>{{ resolved?.name || query || '板块' }}</h2>
        </div>
        <nav class="sk-tabs" aria-label="板块K线周期">
          <button v-for="p in periods" :key="p.id" type="button" :aria-pressed="period===p.id" :class="{selected:period===p.id}" @click="setPeriod(p.id)">{{ p.label }}</button>
        </nav>
        <button type="button" class="sk-close" aria-label="关闭板块K线" @click="close">×</button>
      </header>

      <div v-if="catalog.length" class="sk-pick">
        <label>切换板块
          <select :value="resolved?.code || ''" @change="pickCode($event.target.value)">
            <option value="" disabled>选择行业 / 概念…</option>
            <optgroup label="行业">
              <option v-for="i in industries" :key="i.code" :value="i.code">{{ i.name }}（{{ i.code }}）</option>
            </optgroup>
            <optgroup label="概念">
              <option v-for="c in concepts" :key="c.code" :value="c.code">{{ c.name }}（{{ c.code }}）</option>
            </optgroup>
          </select>
        </label>
        <small v-if="catalogDay">本地板块目录 · {{ catalogDay }}</small>
      </div>

      <p v-if="anchorDay && last?.t && String(last.t).slice(0,10)!==anchorDay" class="sk-note sk-warn" role="status">
        所选日期 {{anchorDay}} · 板块图截至 {{last.t}}，与所选日不同
      </p>
      <p v-if="notice" class="sk-note sk-warn" role="status">{{ notice }}</p>
      <p v-if="error" class="sk-note" role="status">{{ error }}</p>
      <div v-if="candidates.length" class="sk-cands" role="status">
        <p class="sk-note">同花顺板块目录没有「{{ query }}」；相近板块，点选查看：</p>
        <button v-for="c in candidates" :key="c.code" type="button" class="wb-button small" @click="pickCode(c.code)">{{ c.name }} · {{ c.kind === 'concept' ? '概念' : '行业' }}</button>
      </div>
      <p v-else-if="loading" class="sk-note" role="status">正在读取板块K线…</p>

      <div v-if="rows.length" class="sk-body">
        <div class="sk-quote">
          <strong>{{ fmt(last?.close) }}</strong>
          <span v-if="changePct != null" :class="tone(changePct)">{{ signed(changePct) }}</span>
          <small>{{ period === '1d' ? rows[0].t + ' → ' + last.t : last.t }} · {{ rows.length }} 根 · 来源 柚子/同花顺板块指数</small>
        </div>
        <svg :viewBox="`0 0 ${CW} ${CH}`" class="sk-svg" :class="period === '1d' ? '' : tone(changePct)" role="img"
          :aria-label="(resolved?.name || query) + ' 板块K线'" @mousemove="hoverAt" @mouseleave="hover=null">
          <line v-for="g in grid" :key="g.y" :x1="0" :x2="CW" :y1="g.y" :y2="g.y" stroke="var(--line)" stroke-width=".5" opacity=".6"/>
          <template v-if="period === '1d'">
            <template v-for="b in candles" :key="b.t">
              <line :x1="b.x" :x2="b.x" :y1="b.hi" :y2="b.lo" :stroke="b.up ? 'var(--up)' : 'var(--down)'" stroke-width="1"/>
              <rect :x="b.x - b.w / 2" :y="b.top" :width="b.w" :height="b.body" :fill="b.up ? 'var(--up)' : 'var(--down)'" opacity=".85"/>
            </template>
          </template>
          <template v-else>
            <path :d="linePath" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>
            <circle v-if="hover" :cx="hover.x" :cy="hover.y" r="3.5" fill="currentColor"/>
            <line v-if="hover" :x1="hover.x" :x2="hover.x" :y1="0" :y2="CH" stroke="currentColor" stroke-width=".6" opacity=".5"/>
          </template>
        </svg>
        <footer class="sk-axis"><span v-for="t in xTicks" :key="t.x">{{ t.label }}</span></footer>
        <p v-if="hover" class="sk-hover">{{ hover.label }} · 收 {{ fmt(hover.close) }}<template v-if="hover.pct != null"> · {{ signed(hover.pct) }}</template></p>
      </div>
      <p v-else-if="!loading && !error" class="sk-note">该板块在所选周期没有可读的K线</p>

      <footer class="sk-foot">
        <button type="button" class="wb-button small" :disabled="!resolved" @click="overlayToggle">
          {{ overlaid ? '取消叠加到个股分时' : '叠加到个股分时图' }}
        </button>
        <span v-if="!resolved" class="sk-note">本地板块目录没有匹配到该名称，请在上方选择</span>
      </footer>
    </article>
  </dialog>
</template>

<script setup>
import {decodeBars} from './localBars.js'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import axios from 'axios'
import { useChartOverlay } from './workbenchContext.js'

const props = defineProps({ anchorDay: {type:String,default:''}, name: { type: String, default: '' }, code: { type: String, default: '' } })
const emit = defineEmits(['close'])
const dlg = ref(null)
const { overlay, toggleOverlay } = useChartOverlay()

const periods = [{ id: '1', label: '分时' }, { id: '5', label: '5分' }, { id: '1d', label: '日K' }]
const period = ref('1')
const CW = 960, CH = 240
const rows = ref([]), loading = ref(false), error = ref(''), notice = ref(''), hover = ref(null)
const catalog = ref([]), industries = ref([]), concepts = ref([]), catalogDay = ref(null)
const resolved = ref(null)
const candidates = ref([])
const query = computed(() => props.name || props.code)
const last = computed(() => rows.value[rows.value.length - 1] || null)
const overlaid = computed(() => Boolean(overlay.value && overlay.value.kind === 'sector' && resolved.value && overlay.value.name === resolved.value.name))
let seq = 0, opener = null, retryTimer

function fmt(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : (Math.abs(Number(v)) >= 1000 ? Number(v).toFixed(2) : Number(v).toFixed(2)) }
function signed(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : (Number(v) > 0 ? '+' : '') + Number(v).toFixed(2) + '%' }
function tone(v) { const n = Number(v); return Number.isFinite(n) && n > 0 ? 'up' : Number.isFinite(n) && n < 0 ? 'down' : '' }

const changePct = computed(() => {
  const list = rows.value
  if (!list.length) return null
  if (period.value === '1d') {
    const b = list[list.length - 1]
    const prev = list.length > 1 ? list[list.length - 2].close : b.prev_close
    return prev ? (b.close / prev - 1) * 100 : null
  }
  const base = list[0].prev_close
  return base ? (list[list.length - 1].close / base - 1) * 100 : null
})

function geometry() {
  const list = rows.value
  if (!list.length) return { hi: 0, lo: 1 }
  if (period.value === '1d') {
    const hi = Math.max(...list.map(b => b.high ?? b.close)), lo = Math.min(...list.map(b => b.low ?? b.close))
    return { hi, lo: lo === hi ? hi - 1 : lo }
  }
  const hi = Math.max(...list.map(b => b.close)), lo = Math.min(...list.map(b => b.close))
  return { hi, lo: lo === hi ? hi - 1 : lo }
}
const scale = computed(geometry)
const yOf = v => (CH - 12) - (v - scale.value.lo) / (scale.value.hi - scale.value.lo) * (CH - 24)

const candles = computed(() => {
  const list = rows.value
  if (!list.length) return []
  const w = Math.max(1.5, Math.min(10, (CW - 20) / list.length * .62))
  return list.map((b, i) => {
    const x = 10 + (i + .5) * ((CW - 20) / list.length)
    const o = b.open ?? b.close, h = b.high ?? b.close, l = b.low ?? b.close, c = b.close
    const top = yOf(Math.max(o, c)), bot = yOf(Math.min(o, c))
    return { t: b.t, x, w, up: c >= o, hi: yOf(h), lo: yOf(l), top, body: Math.max(1, bot - top) }
  })
})
const linePath = computed(() => {
  const list = rows.value
  if (!list.length || period.value === '1d') return ''
  return list.map((b, i) => {
    const x = 10 + (i + .5) * ((CW - 20) / list.length)
    return (i ? 'L' : 'M') + x.toFixed(1) + ' ' + yOf(b.close).toFixed(1)
  }).join('')
})
const grid = computed(() => [0, .25, .5, .75, 1].map(f => ({ y: 12 + (CH - 24) * (1 - f) })))
const xTicks = computed(() => {
  const list = rows.value
  if (!list.length) return []
  const pick = [0, Math.floor(list.length / 2), list.length - 1].filter((v, i, a) => a.indexOf(v) === i)
  return pick.map(i => ({ x: i, label: period.value === '1d' ? list[i].t : String(list[i].t).slice(11, 16) }))
})

function hoverAt(event) {
  const list = rows.value
  if (!list.length || period.value === '1d') return
  const box = event.currentTarget.getBoundingClientRect()
  const i = Math.max(0, Math.min(list.length - 1, Math.round((event.clientX - box.left) / box.width * (list.length - 1))))
  const b = list[i]
  const base = list[0].prev_close
  hover.value = { x: 10 + (i + .5) * ((CW - 20) / list.length), y: yOf(b.close), close: b.close,
    label: String(b.t).slice(11, 16) || b.t, pct: base ? (b.close / base - 1) * 100 : null }
}

async function loadCatalog() {
  try {
    const { data } = await axios.get('/api/workbench/sector-catalog', { timeout: 20000 })
    industries.value = data.industries || []
    concepts.value = data.concepts || []
    catalog.value = [...industries.value, ...concepts.value]
    catalogDay.value = data.day || null
    if (!resolved.value && (props.name || props.code)) resolve(props.name || props.code)
  } catch { /* 目录读取失败时仍可凭代码读取板块K线 */ }
}
function resolve(text) {
  if (!text) return
  // 只做精确匹配：同花顺行业（光学光电子/电子化学品…）与页面上的申万一级行业名（电子/计算机…）
  // 不是同一套分类，包含匹配会把「电子」错配成「光学光电子」。找不到就列相近条目让用户选。
  const exact = catalog.value.find(x => x.name === text || x.code === text)
  if (exact) {
    resolved.value = { code: exact.code, name: exact.name, kind: exact.kind }
    candidates.value = []
    return
  }
  candidates.value = catalog.value
    .filter(x => x.name.includes(text) || text.includes(x.name))
    .sort((a, b) => (b.name.startsWith(text) - a.name.startsWith(text)) || a.name.length - b.name.length)
    .slice(0, 8)
}
function pickCode(code) {
  const hit = catalog.value.find(x => x.code === code)
  if (!hit) return
  resolved.value = { code: hit.code, name: hit.name, kind: hit.kind }
  candidates.value = []
  load()
}

async function load(attempt=0) {
  clearTimeout(retryTimer)
  const id = ++seq
  const code = resolved.value?.code || (/^\d{6}$/.test(props.code) ? props.code : '')
  error.value = ''
  if (!code) {
    rows.value = []
    if (catalog.value.length && query.value) { resolve(query.value); if (resolved.value?.code) return load() }
    error.value = resolved.value ? '' : (candidates.value.length ? '' : '本地板块目录没有匹配到该名称，请在上方选择板块')
    loading.value = false
    return
  }
  loading.value = true
  try {
    const result = await axios.get('/api/workbench/sector-kline', { params: { code, format:'compact', period: period.value, days: period.value === '1d' ? 120 : 240 }, timeout: 45000 })
    if (id !== seq) return
    const data=decodeBars(result.data,'rows')
    if (data?.status==='warming' && attempt<5){
      notice.value='正在补齐板块数据'
      rows.value=[]
      retryTimer=setTimeout(()=>{if(id===seq)load(attempt+1)},2000)
      return
    }
    if (!data?.ok) {
      if (period.value !== '1d') {
        // 分钟级板块K线上游偶发失败：自动退日K，并在图上明确说明，不留空框
        period.value = '1d'
        notice.value = '分时/分钟线暂不可用（' + (data?.reason || '上游查询错误') + '），已切到日K'
        return load()
      }
      error.value = data?.reason || '柚子板块K线暂不可用'
      rows.value = []
      return
    }
    if(data.as_of)notice.value=[data.fetched_live?'实时拉取':data.stale?'上次收件':'本地收件',data.as_of].join(' · ')
    rows.value = (data.rows || []).filter(r => r.close != null)
    if (resolved.value && data.name) resolved.value = { ...resolved.value, name: data.name }
  } catch (e) {
    if (id === seq) { rows.value = []; error.value = typeof e.response?.data?.detail === 'string' ? e.response.data.detail : '板块K线读取失败' }
  } finally { if (id === seq) loading.value = false }
}

function setPeriod(p) { if (period.value === p) return; period.value = p; hover.value = null; notice.value = ''; load() }
function overlayToggle() {
  if (!resolved.value) return
  toggleOverlay({ kind: 'sector', name: resolved.value.name, code: resolved.value.code })
}
function close() { emit('close') }
function backdrop(event) {
  const rect = dlg.value?.getBoundingClientRect()
  if (!rect) return
  if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) close()
}
function esc(e) { if (e.key === 'Escape') close() }

watch(() => [props.name, props.code], () => { resolved.value = null; rows.value = []; if (catalog.value.length) resolve(props.name || props.code); load() })

onMounted(() => {
  opener = document.activeElement
  if (dlg.value && !dlg.value.open) dlg.value.showModal()
  loadCatalog().then(() => { if (!resolved.value) resolve(props.name || props.code); load() })
  window.addEventListener('keydown', esc)
})
onBeforeUnmount(() => { ++seq; clearTimeout(retryTimer); window.removeEventListener('keydown', esc); if (opener?.isConnected) opener.focus({ preventScroll: true }) })
</script>

<style scoped>
.sk-cands{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.sk-cands .sk-note{flex-basis:100%;margin:0}
.sk-dialog{border:0;padding:0;background:transparent;max-width:min(96vw,1080px);width:100%;color:var(--text)}
.sk-dialog::backdrop{background:rgba(10,18,32,.55)}
.sk-card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px 16px;box-shadow:0 12px 40px rgba(10,20,40,.28)}
.sk-head{display:flex;align-items:center;gap:12px}
.sk-head>div{flex:1;min-width:0}
.sk-head small{color:var(--text-3);font-size:12px}
.sk-head h2{margin:2px 0 0;font-size:18px}
.sk-tabs{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
.sk-tabs button{border:0;background:transparent;padding:5px 12px;font:inherit;font-size:13px;color:var(--text-2);cursor:pointer}
.sk-tabs button.selected{background:var(--accent-soft);color:var(--accent);font-weight:700}
.sk-close{border:0;background:transparent;font-size:22px;line-height:1;color:var(--text-2);cursor:pointer;padding:0 4px}
.sk-pick{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:8px;font-size:12px;color:var(--text-2)}
.sk-pick select{font:inherit;font-size:12px;max-width:min(80%,360px);background:var(--surface-2);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:3px 6px}
.sk-body{margin-top:8px}
.sk-quote{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;font-variant-numeric:tabular-nums;margin-bottom:4px}
.sk-quote strong{font-size:20px}
.sk-quote span{font-size:14px;font-weight:600}
.sk-quote small{color:var(--text-3);font-size:12px}
.sk-quote .up,.sk-svg.up{color:var(--up)}
.sk-quote .down,.sk-svg.down{color:var(--down)}
.sk-svg{width:100%;height:auto;display:block}
.sk-axis{display:flex;justify-content:space-between;color:var(--text-3);font-size:12px;padding:2px 0 0}
.sk-hover{margin:2px 0;font-size:12px;color:var(--text-2);font-variant-numeric:tabular-nums}
.sk-note{margin:4px 0 0;font-size:12px;color:var(--text-2)}
.sk-warn{color:var(--warn, #d9a441)}
.sk-foot{display:flex;align-items:center;gap:10px;margin-top:10px;flex-wrap:wrap}
</style>
