<template>
  <div class="youzi-page">
    <section class="wb-panel yz-head-panel">
      <div class="wb-panel-title">
        <div>
          <h3>柚子行情 · {{ day }}</h3>
          <span>
            <b v-if="current?.fetched_live" class="yz-badge">实时拉取</b>
            <b v-else-if="current?.stale" class="yz-badge">已过期</b>
            <template v-else>本地收件</template>
            · {{ displayTime(current?.as_of || current?.received_at) }}
            <template v-if="status"> · 今日采集 {{ status.calls_today ?? '—' }} 次</template>
          </span>
        </div>
        <div class="yz-head-actions">
          <button type="button" class="wb-button small" :disabled="busy" @click="reload()">{{ busy ? '读取中…' : '刷新当前页' }}</button>
        </div>
      </div>
      <nav class="yz-tabs" aria-label="柚子数据模块">
        <button v-for="t in tabs" :key="t.id" type="button" :aria-pressed="tab===t.id" :class="{active:tab===t.id}" @click="pick(t.id)">{{ t.label }}</button>
      </nav>
    </section>

    <p v-if="error" class="wb-notice error" role="status">{{ error }}</p>
    <p v-else-if="waiting" class="wb-footnote" role="status">正在补齐，2 秒后重读（{{ waiting }}/6）</p>
    <p v-else-if="current?.status==='missing' || current?.stale" class="wb-footnote" role="status">{{ current.reason || '该日暂无归档' }}</p>

    <!-- 日K榜单 -->
    <template v-if="tab==='rank'">
      <p v-if="rank && rank.status==='empty'" class="wb-footnote">{{ rank.reason || '该日柚子全市场日K尚未发布' }}</p>
      <template v-else-if="rank && rank.status==='ready'">
        <section class="wb-metrics yz-metrics">
          <article><label>上涨 / 下跌 / 平</label><strong><span class="wb-up">{{ rank.summary.up ?? '—' }}</span><em>/</em><span class="wb-down">{{ rank.summary.down ?? '—' }}</span><em>/</em>{{ rank.summary.flat ?? '—' }}</strong><small>{{ rank.summary.breadth_source==='breadth'?'全站':'柚子' }}样本 {{ rank.summary.pool_total }} 只 · {{ displayTime(rank.summary.breadth_as_of) }}</small></article>
          <article><label>涨停 / 跌停</label><strong>{{ rank.summary.limit_up }}<em>/</em>{{ rank.summary.limit_down }}</strong><small>收盘价触及涨跌停价（柚子日K自带 high_limit/low_limit）</small></article>
          <article><label>停牌 / ST</label><strong>{{ rank.summary.paused }}<em>/</em>{{ rank.summary.st }}</strong><small>来自 is_paused / is_st 标记</small></article>
          <article><label>成交额（全市场合计）</label><strong class="amount-value">{{ money(rank.summary.amount_total) }}</strong><small>含涨跌停价 {{ rank.summary.with_limit_prices }} 只</small></article>
        </section>
        <div class="yz-grid2">
          <section class="wb-panel">
            <div class="wb-panel-title"><div><h3>涨幅前 {{ rank.rankings.top_gainers.length }}</h3><span>按当日涨跌幅排序</span></div></div>
            <table class="wb-table">
              <thead><tr><th>代码</th><th>收盘</th><th>涨幅</th><th>成交额</th><th>涨停价</th></tr></thead>
              <tbody>
                <tr v-for="r in rank.rankings.top_gainers" :key="'g'+r.code">
                  <td>{{ r.code }} <small v-if="r.is_st">ST</small></td>
                  <td>{{ price(r.close) }}</td>
                  <td :class="tone(r.pct)">{{ pct(r.pct) }}</td>
                  <td class="amount-value">{{ money(r.amount) }}</td>
                  <td>{{ price(r.high_limit) }}</td>
                </tr>
              </tbody>
            </table>
          </section>
          <section class="wb-panel">
            <div class="wb-panel-title"><div><h3>跌幅前 {{ rank.rankings.top_losers.length }}</h3><span>按当日涨跌幅倒数排序</span></div></div>
            <table class="wb-table">
              <thead><tr><th>代码</th><th>收盘</th><th>跌幅</th><th>成交额</th><th>跌停价</th></tr></thead>
              <tbody>
                <tr v-for="r in rank.rankings.top_losers" :key="'l'+r.code">
                  <td>{{ r.code }} <small v-if="r.is_st">ST</small></td>
                  <td>{{ price(r.close) }}</td>
                  <td :class="tone(r.pct)">{{ pct(r.pct) }}</td>
                  <td class="amount-value">{{ money(r.amount) }}</td>
                  <td>{{ price(r.low_limit) }}</td>
                </tr>
              </tbody>
            </table>
          </section>
          <section class="wb-panel">
            <div class="wb-panel-title"><div><h3>成交额前 {{ rank.rankings.top_amount.length }}</h3><span>含换手率</span></div></div>
            <table class="wb-table">
              <thead><tr><th>代码</th><th>收盘</th><th>涨幅</th><th>成交额</th><th>换手</th></tr></thead>
              <tbody>
                <tr v-for="r in rank.rankings.top_amount" :key="'a'+r.code">
                  <td>{{ r.code }}</td><td>{{ price(r.close) }}</td>
                  <td :class="tone(r.pct)">{{ pct(r.pct) }}</td>
                  <td class="amount-value">{{ money(r.amount) }}</td>
                  <td>{{ num(r.turnover_rate) }}%</td>
                </tr>
              </tbody>
            </table>
          </section>
          <section class="wb-panel">
            <div class="wb-panel-title"><div><h3>涨停名单 <small>{{ rank.rankings.limit_up.length }} 只</small></h3><span>收盘价 ≥ 涨停价 · 与量脉涨停池不同口径</span></div></div>
            <p v-if="!rank.rankings.limit_up.length" class="wb-footnote">无</p>
            <div v-else class="yz-chips">
              <span v-for="r in rank.rankings.limit_up" :key="'u'+r.code">{{ r.code }} <b>{{ price(r.close) }}</b></span>
            </div>
            <div class="wb-panel-title yz-sub-title"><div><h3>跌停名单 <small>{{ rank.rankings.limit_down.length }} 只</small></h3></div></div>
            <p v-if="!rank.rankings.limit_down.length" class="wb-footnote">无</p>
            <div v-else class="yz-chips">
              <span v-for="r in rank.rankings.limit_down" :key="'d'+r.code">{{ r.code }} <b>{{ price(r.close) }}</b></span>
            </div>
            <p v-if="rank.rankings.paused.length" class="wb-footnote">停牌 {{ rank.rankings.paused.length }} 只：{{ rank.rankings.paused.slice(0, 30).join('、') }}</p>
          </section>
        </div>
      </template>
      <p v-else-if="!busy" class="wb-footnote">暂无数据</p>
    </template>

    <!-- 涨跌停池 -->
    <template v-if="tab==='pool'">
      <section class="wb-panel">
        <div class="wb-panel-title">
          <div>
            <h3>{{ poolKind === 'zt' ? '柚子涨停池' : poolKind === 'dt' ? '柚子跌停池' : '柚子炸板池' }} <small v-if="pool">{{ pool.count }} 只</small></h3>
            <span>柚子 api_stock_zdt_real_dc（不含 ST）· 与量脉 stockpool_* 属不同口径，仅作交叉核验</span>
          </div>
          <nav class="yz-kinds">
            <button v-for="k in [['zt','涨停'],['dt','跌停'],['zb','炸板']]" :key="k[0]" type="button" :aria-pressed="poolKind===k[0]" :class="{active:poolKind===k[0]}" @click="setPoolKind(k[0])">{{ k[1] }}</button>
          </nav>
        </div>
        <p v-if="pool && pool.status === 'error'" class="wb-footnote">{{ pool.reason }}</p>
        <div v-else-if="pool && pool.rows?.length" class="wb-table-scroll">
          <table class="wb-table">
            <thead><tr><th>代码</th><th>名称</th><th>涨跌幅</th><th>最新价</th><th>成交额</th><th>换手</th><th>封板资金</th><th>连板数</th><th>炸板次数</th><th>首次封板</th><th>涨停统计</th></tr></thead>
            <tbody>
              <tr v-for="r in pool.rows" :key="r.code">
                <td>{{ r.code }}</td><td>{{ r.name }}</td>
                <td :class="tone(r['涨跌幅'])">{{ pct(r['涨跌幅']) }}</td>
                <td>{{ price(r['最新价']) }}</td>
                <td class="amount-value">{{ money(r['成交额']) }}</td>
                <td>{{ num(r['换手率']) }}%</td>
                <td class="amount-value">{{ money(r['封板资金']) }}</td>
                <td>{{ num(r['连板数']) }}</td><td>{{ num(r['炸板次数']) }}</td>
                <td>{{ r['首次封板时间'] || '—' }}</td><td>{{ r['涨停统计'] || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else-if="!busy && pool" class="wb-footnote">该池当日无记录</p>
      </section>
    </template>

    <!-- 板块资金 -->
    <template v-if="tab==='fund'">
      <section class="wb-panel">
        <div class="wb-panel-title">
          <div>
            <h3>同花顺{{ fundKind === 'industry' ? '行业' : '概念' }}资金 <small v-if="fund">{{ fund.count }} 个</small></h3>
            <span>净额、流入、流出单位为亿元</span>
          </div>
          <nav class="yz-kinds">
            <button v-for="k in [['industry','行业'],['concept','概念']]" :key="k[0]" type="button" :aria-pressed="fundKind===k[0]" :class="{active:fundKind===k[0]}" @click="setFundKind(k[0])">{{ k[1] }}</button>
          </nav>
        </div>
        <template v-if="fund && fund.status === 'ready'">
          <div class="yz-grid2">
            <div>
              <h4 class="yz-h4">净流入前 {{ fund.summary.top_inflow.length }}</h4>
              <table class="wb-table">
                <thead><tr><th>板块</th><th>涨幅</th><th>净额(亿)</th><th>公司家数</th><th>领涨股</th></tr></thead>
                <tbody>
                  <tr v-for="r in fund.summary.top_inflow" :key="'i'+r.code">
                    <td>{{ r.name }} <small>{{ r.code }}</small></td>
                    <td :class="tone(r.pct)">{{ pct(r.pct) }}</td>
                    <td :class="tone(r.net)">{{ num(r.net) }}</td>
                    <td>{{ num(r.companies) }}</td>
                    <td>{{ r.leader || '—' }} <small v-if="r.leader_pct != null" :class="tone(r.leader_pct)">{{ pct(r.leader_pct) }}</small></td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div>
              <h4 class="yz-h4">净流出前 {{ fund.summary.top_outflow.length }}</h4>
              <table class="wb-table">
                <thead><tr><th>板块</th><th>涨幅</th><th>净额(亿)</th><th>公司家数</th><th>领涨股</th></tr></thead>
                <tbody>
                  <tr v-for="r in fund.summary.top_outflow" :key="'o'+r.code">
                    <td>{{ r.name }} <small>{{ r.code }}</small></td>
                    <td :class="tone(r.pct)">{{ pct(r.pct) }}</td>
                    <td :class="tone(r.net)">{{ num(r.net) }}</td>
                    <td>{{ num(r.companies) }}</td>
                    <td>{{ r.leader || '—' }} <small v-if="r.leader_pct != null" :class="tone(r.leader_pct)">{{ pct(r.leader_pct) }}</small></td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
          <p class="wb-footnote">当日 {{ fund.summary.date }} · 净额合计 {{ num(fund.summary.net_total) }} 亿 · 净流入 {{ fund.summary.inflow_count }} 个 / 净流出 {{ fund.summary.outflow_count }} 个 · 源时间 {{ fund.rows[0]?.update_time || '—' }}</p>
        </template>
        <p v-else-if="fund && fund.status === 'empty'" class="wb-footnote">{{ fund.reason }}</p>
        <p v-else-if="fund && fund.status === 'error'" class="wb-footnote">{{ fund.reason }}</p>
      </section>
    </template>

    <!-- 全市场资金（个股主力/超大/大/中/小单净额） -->
    <template v-if="tab==='mfund'">
      <section class="wb-panel">
        <div class="wb-panel-title">
          <div>
            <h3>全市场资金 <small v-if="mfund?.count">{{ mfund.count }} 只</small></h3>
            <span>累计至 {{ displayTime(mfund?.as_of) }}</span>
          </div>
        </div>
        <p v-if="mfund && mfund.status === 'empty'" class="wb-footnote">{{ mfund.reason }}</p>
        <p v-else-if="mfund && mfund.status === 'error'" class="wb-footnote">{{ mfund.reason }}</p>
        <template v-else-if="mfund && mfund.status === 'ready'">
          <section class="wb-metrics yz-metrics">
            <article><label>主力净额合计</label><strong :class="tone(mfund.summary.main_net_total)">{{ money(mfund.summary.main_net_total) }}</strong><small>全市场 {{ mfund.count }} 只 · 源日期 {{ mfund.summary.date || mfund.day }}</small></article>
            <article><label>主力净流入前 10 合计</label><strong class="wb-up">{{ money(mfund.summary.top_inflow.reduce((a, r) => a + (r.main || 0), 0)) }}</strong><small>按主力净额降序</small></article>
            <article><label>主力净流出前 10 合计</label><strong class="wb-down">{{ money(mfund.summary.top_outflow.reduce((a, r) => a + (r.main || 0), 0)) }}</strong><small>按主力净额升序</small></article>
            <article><label>源时间</label><strong class="amount-value yz-small-strong">{{ mfund.rows?.[0]?.uptime || '—' }}</strong><small>柚子逐只快照时间</small></article>
          </section>
          <div class="yz-grid2">
            <div>
              <h4 class="yz-h4">主力净流入前 {{ mfund.summary.top_inflow.length }}</h4>
              <div class="wb-table-scroll">
                <table class="wb-table">
                  <thead><tr><th>代码</th><th>名称</th><th>最新</th><th>涨跌幅</th><th>主力净额</th><th>净占比</th></tr></thead>
                  <tbody>
                    <tr v-for="r in mfund.summary.top_inflow" :key="'mi'+r.code">
                      <td>{{ r.code }}</td><td>{{ r.name }}</td>
                      <td>{{ price(r.price) }}</td>
                      <td :class="tone(r.pct)">{{ pct(r.pct) }}</td>
                      <td class="amount-value" :class="tone(r.main)">{{ money(r.main) }}</td>
                      <td :class="tone(r.main_pct)">{{ num(r.main_pct) }}%</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
            <div>
              <h4 class="yz-h4">主力净流出前 {{ mfund.summary.top_outflow.length }}</h4>
              <div class="wb-table-scroll">
                <table class="wb-table">
                  <thead><tr><th>代码</th><th>名称</th><th>最新</th><th>涨跌幅</th><th>主力净额</th><th>净占比</th></tr></thead>
                  <tbody>
                    <tr v-for="r in mfund.summary.top_outflow" :key="'mo'+r.code">
                      <td>{{ r.code }}</td><td>{{ r.name }}</td>
                      <td>{{ price(r.price) }}</td>
                      <td :class="tone(r.pct)">{{ pct(r.pct) }}</td>
                      <td class="amount-value" :class="tone(r.main)">{{ money(r.main) }}</td>
                      <td :class="tone(r.main_pct)">{{ num(r.main_pct) }}%</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>
          <p class="wb-footnote">{{ mfund.note }}<template v-if="mfund.cached"> · 读本地归档</template></p>
        </template>
      </section>
    </template>

    <!-- 分钟K -->
    <template v-if="tab==='minute'">
      <section class="wb-panel">
        <div class="wb-panel-title">
          <div><h3>柚子分钟K <small>{{ minute?.['count'] ? minute['count'] + ' 根' : '' }}</small></h3>
          <span>柚子 api_stock_xmin_today · 个股 6 位、指数 8 位(1.000001/0.399001) 用 | 分隔，最多 20 个 · 1 分钟仅当日，其他周期近 30 个交易日</span></div>
        </div>
        <form class="yz-form" @submit.prevent="loadMinute">
          <input v-model.trim="q.codes" placeholder="代码，如 600171|1.000001" aria-label="分钟K代码" />
          <select v-model="q.minutePeriod" aria-label="分钟K周期">
            <option v-for="p in ['1','5','15','30','60','120']" :key="p" :value="p">{{ p }} 分钟</option>
          </select>
          <button class="wb-button small primary" :disabled="busy">查询</button>
        </form>
        <p v-if="minute?.status === 'error'" class="wb-footnote">{{ minute.reason }}</p>
        <template v-else-if="minute?.ok">
          <p class="wb-footnote">{{ minute.note }} · 返回 {{ minute.count }} 根</p>
          <div v-for="(rows, code) in minute.series" :key="code" class="yz-series">
            <h4 class="yz-h4">{{ code }} <small>{{ rows.length }} 根 · {{ rows[0]?.t.slice(11, 16) }} → {{ rows.at(-1)?.t.slice(11, 16) }}</small></h4>
            <div class="wb-table-scroll">
              <table class="wb-table">
                <thead><tr><th>时间</th><th>开</th><th>高</th><th>低</th><th>收</th><th>量</th><th>额</th></tr></thead>
                <tbody>
                  <tr v-for="r in rows.slice(-12).reverse()" :key="r.t">
                    <td>{{ r.t.slice(5, 16) }}</td><td>{{ price(r.open) }}</td><td>{{ price(r.high) }}</td>
                    <td>{{ price(r.low) }}</td><td>{{ price(r.close) }}</td><td>{{ qty(r.volume) }}</td>
                    <td class="amount-value">{{ money(r.amount) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </template>
      </section>
    </template>

    <!-- 个股K -->
    <template v-if="tab==='kline'">
      <section class="wb-panel">
        <div class="wb-panel-title">
          <div><h3>柚子个股 / 指数 K线 <small>{{ kline?.['count'] ? kline['count'] + ' 根' : '' }}</small></h3>
          <span>柚子 api_stock_kline_dc · 日线可查上市以来，1 分钟仅最新交易日，其他分钟近 30 个交易日 · 最多 10 个代码</span></div>
        </div>
        <form class="yz-form" @submit.prevent="loadKline">
          <input v-model.trim="q.kCodes" placeholder="代码，如 600171|1.000001" aria-label="K线代码" />
          <select v-model="q.kPeriod" aria-label="K线周期">
            <option v-for="p in ['1','5','15','30','60','1d','W','M']" :key="p" :value="p">{{ p }}</option>
          </select>
          <select v-model="q.kTy" aria-label="K线类型">
            <option v-for="t in ['个股','指数','etf','lof']" :key="t" :value="t">{{ t }}</option>
          </select>
          <label class="yz-date">起 <input type="date" v-model="q.kStart" /></label>
          <label class="yz-date">止 <input type="date" v-model="q.kEnd" /></label>
          <button class="wb-button small primary" :disabled="busy">查询</button>
        </form>
        <p v-if="kline?.status === 'error'" class="wb-footnote">{{ kline.reason }}</p>
        <template v-else-if="kline?.ok">
          <p class="wb-footnote">{{ kline.note }} · 返回 {{ kline.count }} 根</p>
          <div v-for="(rows, code) in kline.series" :key="code" class="yz-series">
            <h4 class="yz-h4">{{ code }} <small>{{ rows.length }} 根 · {{ rows[0]?.t }} → {{ rows.at(-1)?.t }}</small></h4>
            <div class="wb-table-scroll">
              <table class="wb-table">
                <thead><tr><th>日期</th><th>开</th><th>高</th><th>低</th><th>收</th><th>涨跌幅</th><th>成交量(手)</th><th>成交额</th><th>换手</th></tr></thead>
                <tbody>
                  <tr v-for="r in rows.slice(-15).reverse()" :key="r.t">
                    <td>{{ r.t }}</td><td>{{ price(r.open) }}</td><td>{{ price(r.high) }}</td>
                    <td>{{ price(r.low) }}</td><td>{{ price(r.close) }}</td>
                    <td :class="tone(r.pct)">{{ pct(r.pct) }}</td>
                    <td>{{ qty(r.volume) }}</td><td class="amount-value">{{ money(r.amount) }}</td>
                    <td>{{ num(r.turnover_rate) }}%</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </template>
      </section>
    </template>
  </div>
</template>

<script setup>
import { computed, onUnmounted, reactive, ref, watch } from 'vue'
import axios from 'axios'
import { useWorkbenchContext } from './workbenchContext.js'

const props = defineProps({ day: { type: String, required: true }, autoRefresh: { type: Boolean, default: true } })
const ctx = useWorkbenchContext()
const base = computed(() => (ctx.readOnly?.value ? '/api/review/youzi' : '/api/live/youzi'))

const tabs = [
  { id: 'rank', label: '全市场日K榜单' },
  { id: 'pool', label: '涨跌停池' },
  { id: 'fund', label: '行业/概念资金' },
  { id: 'mfund', label: '全市场资金' },
  { id: 'minute', label: '分钟K' },
  { id: 'kline', label: '个股K' },
]
const tab = ref('rank')
const busy = ref(false), error = ref('')
const status = ref(null), rank = ref(null), pool = ref(null), fund = ref(null), mfund = ref(null), minute = ref(null), kline = ref(null)
const poolKind = ref('zt'), fundKind = ref('industry')
const q = reactive({ codes: '600171|1.000001', minutePeriod: '1', kCodes: '600171', kPeriod: '1d', kTy: '个股', kStart: '', kEnd: '' })
const current = computed(() => ({rank, pool, fund, mfund, minute, kline})[tab.value]?.value)
const waiting = ref(0)
let seq = 0, controller
function displayTime(value) { return value ? String(value).replace('T',' ').slice(0,19) : '时间待核' }

const today = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date())
const isToday = computed(() => props.day === today)

function pct(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : (Number(v) > 0 ? '+' : '') + Number(v).toFixed(2) + '%' }
function num(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toFixed(2) }
function price(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toFixed(2) }
function money(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : (Number(v) / 1e8).toFixed(2) + ' 亿' }
function qty(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toLocaleString('zh-CN', { maximumFractionDigits: 0 }) }
function tone(v) { const n = Number(v); return Number.isFinite(n) && n > 0 ? 'wb-up' : Number.isFinite(n) && n < 0 ? 'wb-down' : '' }

function pick(id) { tab.value = id }

async function loadStatus() {
  try {
    const { data } = await axios.get(base.value + '/status', { timeout: 15000 })
    status.value = data
  } catch { /* 状态区失败不影响主数据 */ }
}

function cancel() {
  ++seq
  controller?.abort()
  busy.value = false; waiting.value = 0; error.value = ''
}

async function query(path, params, target) {
  cancel()
  const id = seq, url = base.value + '/' + path
  controller = new AbortController()
  const {signal} = controller
  busy.value = true
  if (target===minute || target===kline) target.value=null
  try {
    for (let attempt=0; attempt<=6; attempt++) {
      const {data} = await axios.get(url, {params, timeout:9500, signal})
      if (id !== seq) return
      if (data.status !== 'warming') {
        target.value = target===pool ? {...data, rows:[...(data.rows || [])].sort((a,b) =>
          (b['连板数']||0)-(a['连板数']||0) || (b['成交额']||0)-(a['成交额']||0))} : data
        return
      }
      if (attempt===6) {
        error.value = '补齐还未完成，请稍后刷新'
        return
      }
      waiting.value = attempt+1
      await new Promise(resolve => {
        const timer = setTimeout(resolve,2000)
        signal.addEventListener('abort',()=>{clearTimeout(timer);resolve()}, {once:true})
      })
      if (id !== seq) return
    }
  } catch (e) {
    if (id === seq) error.value = typeof e.response?.data?.detail === 'string' ? e.response.data.detail : '读取失败，请稍后重试'
  } finally {
    if (id === seq) { busy.value=false; waiting.value=0; controller=null }
  }
}
function loadRank() { return query('market-daily', {day:props.day,limit:1},rank) }
function loadPool() { return query('limit-pool', {kind:poolKind.value,current:isToday.value?1:0,day:props.day},pool) }
function loadFund() { return query('sector-fund', {kind:fundKind.value,day:props.day},fund) }
function loadMFund() { return query('fund-daily', {day:props.day,limit:1},mfund) }
function loadMinute() { return query('minute', {codes:q.codes,period:q.minutePeriod,day:props.day},minute) }
function loadKline() { return query('stock-kline', {codes:q.kCodes,period:q.kPeriod,ty:q.kTy,
  start:q.kStart||undefined,end:q.kEnd||props.day},kline) }

function loadFor(tabId) {
  if (tabId === 'rank') return loadRank()
  if (tabId === 'pool') return loadPool()
  if (tabId === 'fund') return loadFund()
  if (tabId === 'mfund') return loadMFund()
  return Promise.resolve()
}

function reload() {
  if (tab.value === 'rank') return loadRank()
  if (tab.value === 'minute') return loadMinute()
  if (tab.value === 'kline') return loadKline()
  return loadFor(tab.value)
}

function setPoolKind(k) { if (poolKind.value === k) return; poolKind.value = k; pool.value = null; loadPool() }
function setFundKind(k) { if (fundKind.value === k) return; fundKind.value = k; fund.value = null; loadFund() }

watch(tab, id => {cancel();loadFor(id)})
watch([()=>props.day, base], () => {
  cancel()
  rank.value = null; pool.value = null; fund.value = null; mfund.value = null; minute.value = null; kline.value = null
  loadFor(tab.value)
})
loadStatus()
loadFor(tab.value)
onUnmounted(cancel)
</script>

<style scoped>
.youzi-page{display:grid;gap:14px}
.yz-head-panel{margin-bottom:0}
.yz-badge{background:var(--warn-soft);color:var(--warn);padding:2px 6px;border-radius:6px}
.yz-head-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.yz-tabs{display:flex;flex-wrap:wrap;gap:6px;border-top:1px solid var(--line);padding-top:12px}
.yz-tabs button,.yz-kinds button{border:1px solid var(--line);background:var(--surface-2);color:var(--text-2);border-radius:6px;padding:6px 12px;font-size:13px}
.yz-tabs button.active,.yz-kinds button.active{background:var(--accent-soft);color:var(--accent);border-color:var(--accent);font-weight:600}
.yz-kinds{display:flex;gap:6px}
.yz-metrics{margin-bottom:0}
.yz-grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.yz-grid2 .wb-panel{min-width:0}
.yz-h4{margin:0 0 6px;font-size:13px;font-weight:600;color:var(--text-2)}
.yz-h4 small{font-weight:400;color:var(--text-3);margin-left:6px}
.yz-sub-title{margin-top:14px}
.yz-chips{display:flex;flex-wrap:wrap;gap:6px}
.yz-chips span{font-size:12px;background:var(--surface-2);border:1px solid var(--line);border-radius:5px;padding:3px 7px;font-variant-numeric:tabular-nums}
.yz-chips b{font-weight:500;color:var(--text-2);margin-left:4px}
.yz-news{list-style:none;margin:0;padding:0;display:grid;gap:7px;font-size:13px}
.yz-news li{display:flex;gap:10px;align-items:baseline;min-width:0}
.yz-news time{color:var(--text-3);font-size:12px;white-space:nowrap;font-variant-numeric:tabular-nums}
.yz-news a,.yz-news span{color:var(--text);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.yz-news a:hover{color:var(--accent)}
.yz-news small{color:var(--text-3);font-size:12px;white-space:nowrap}
.yz-form{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:10px}
.yz-form input,.yz-form select{border:1px solid var(--line);border-radius:6px;padding:6px 8px;font-size:12px;background:var(--surface);color:var(--text)}
.yz-form input[aria-label]{min-width:200px}
.yz-date{display:flex;align-items:center;gap:4px;font-size:12px;color:var(--text-2)}
.yz-series{margin-top:10px}
.yz-small-strong{font-size:13px}
@media(max-width:1100px){.yz-grid2{grid-template-columns:minmax(0,1fr)}}
</style>
