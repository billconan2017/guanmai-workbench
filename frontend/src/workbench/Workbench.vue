<template>
  <div class="wb-shell wb-compact context-workbench" :data-context="mode" :data-page="page" :data-layout="pageLayout" :data-nav-group="groupName" :data-feed-phase="readOnly?'archive':feedWarning?'stale':marketFeed.snapshot.value?.phase">
    <aside class="wb-sidebar" aria-label="主导航">
      <a class="wb-brand" href="/">
        <svg class="wb-brand-mark" viewBox="0 0 40 40" aria-hidden="true">
          <defs><linearGradient id="brandFill" x2="1" y2="1"><stop stop-color="#4396ff"/><stop offset="1" stop-color="#2753e4"/></linearGradient></defs>
          <rect width="40" height="40" rx="11" fill="url(#brandFill)"/>
          <path d="M7 27 15 18 21 23 33 10" stroke="#fff" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
          <path d="M13 30v-2m6 2v-1m6 1v-5m6 5V19" stroke="#93f1e3" stroke-width="3" stroke-linecap="round"/>
        </svg>
        <div>观脉<small>A股研究终端</small></div>
      </a>
      <button class="mobile-nav-toggle wb-button" type="button" aria-controls="workbench-nav" :aria-expanded="navOpen" @click="navOpen=!navOpen">
        <svg width="18" height="18" viewBox="0 0 20 20" aria-hidden="true" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
          <path :d="navOpen?'M4 4l12 12 M4 16L16 4':'M3 4h14 M3 10h14 M3 16h14'"/>
        </svg>{{navOpen?'收起导航':'工作区导航'}}
      </button>
      <nav id="workbench-nav" class="wb-topnav" :class="{'mobile-open':navOpen}" aria-label="工作区" @keydown.esc="navOpen=false; $event.currentTarget.previousElementSibling.focus()">
        <template v-for="group in visibleNavGroups" :key="group.name">
          <div class="wb-nav-label" :data-group="group.name">{{group.name}}</div>
          <button v-for="n in group.items" :key="n.key" :data-group="group.name" :class="['wb-nav',{active:page===n.key}]" :aria-current="page===n.key?'page':undefined" @click="navigate(n.key)">
            <svg v-if="n.key==='monitor'" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true">
              <path d="M21 10a9 9 0 1 1-7-7 M17 11a5 5 0 1 1-4-4 M12 12l8-8"/><circle cx="12" cy="12" r="1"/>
            </svg>
            <NavIcon v-else :name="n.key"/><span>{{n.name}}</span>
          </button>
        </template>
      </nav>
    </aside>
    <main class="wb-main">
      <div v-if="feedBanner" class="feed-warning" data-feed-phase="stale" role="status">
        <i aria-hidden="true"/><strong>{{feedBanner.label}}</strong>
        <span>最近截面 {{feedBanner.sourceLabel || '待采'}}</span>
        <button type="button" :disabled="readOnly || marketFeed.busy.value || feedBanner.probing" :title="writeHint" @click="marketFeed.retry">
          {{readOnly?'历史记录只读':feedBanner.probing || marketFeed.busy.value ? '探测中' : '点击重试'}}
        </button>
        <small v-if="readOnly">实盘状态截至 {{marketFeed.snapshot.value?.as_of?.slice(11,19)}}</small>
        <small v-else-if="marketFeed.feedback.value">{{marketFeed.feedback.value}}</small>
        <small v-else-if="feedBanner.wait>0">{{feedBanner.retryTime}} 后探测</small>
      </div>
      <header class="context-bar" :class="band" :title="mode==='review'?'顶部色带按所选日的账户盈亏着色':undefined">
        <div class="context-switch" aria-label="工作模式">
          <button aria-label="实时模式" :aria-pressed="!readOnly" @click="switchContext('live')"><i/>实时</button>
          <button aria-label="复盘模式" :aria-pressed="readOnly" @click="switchContext('review')"><i/>复盘</button>
        </div>
        <div class="context-date">
          <label class="session-date">
            <svg viewBox="0 0 20 20" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true">
              <rect x="2" y="4" width="16" height="14" rx="3"/><path d="M2 9h16M6 2v4m8-4v4"/>
            </svg>
            <time :datetime="day">{{day}}</time>
            <input :aria-label="readOnly?'复盘日期':'交易日期'" type="date" :value="day" :max="today" @change="chooseDay"/>
          </label>
          <span v-if="readOnly">历史快照</span>
        </div>
        <div v-if="!readOnly" class="context-clock"><time>{{ shClock.format(clockTick) }}</time><span v-if="holiday" class="context-readonly">休市</span><label v-else class="context-refresh"><input v-model="autoSync" type="checkbox"/>自动刷新</label></div>
        <div class="context-account"><span><small>模拟权益</small><b>{{ money(shownEquity) }}</b></span><span><small>{{ readOnly?'当日盈亏':'今日盈亏' }}</small><b :class="tone(dayAccount?.daily_pnl)">{{ signedMoney(dayAccount?.daily_pnl) }}</b></span></div>
        <span class="context-risk" :class="{paused:paused===true}" :title="riskHint"><i/>{{ riskLabel }}</span>
        <div class="context-health" aria-label="数据健康"><span v-for="lamp in lamps" :key="lamp.key" :title="lamp.title" :aria-label="lamp.title"><i :class="lamp.state"/>{{lamp.label}}</span></div>
      </header>
      <div class="context-heading"><div class="page-title-line">
        <h1>{{ navigation.find(n=>n.key===page)?.name }}</h1>
        <span v-if="isForward && !readOnly" class="forward-badge">含次日信息</span>
        <span v-else-if="holiday && !readOnly && day!==today" class="session-origin">最近交易日 · {{ day.slice(5) }}</span>
      </div>
        <div class="context-tools"><StockLookup :day="day" @stock="openResearchStock"/><button v-if="pageSources[page] && !['dragon','capital','sector','monitor'].includes(page)" class="wb-button" @click="openPageSource(pageSources[page][0])">{{pageSources[page][1]}} ↗</button><span v-if="readOnly" class="context-readonly">历史记录只读</span>
          <span v-if="modePage" class="wb-mode"><button :class="{active:strategyStyle==='short'}" @click="setStyle('short')">短线</button><button :class="{active:strategyStyle==='trend'}" @click="setStyle('trend')">趋势</button></span>
          <button data-action="write" v-if="page==='screen' && strategyStyle==='short'" class="wb-button primary" :disabled="readOnly||busy" :title="writeHint" @click="collect(phase)">{{ busy ? '采集中…' : '同步'+phaseName(phase)+'数据' }}</button>
        </div>
      </div>
      <div :key="[mode,day,page].join('|')" class="context-content">
        <div class="page-frame">
          <div v-if="slowPage && !panelPages.has(page) || message || error || (job && busy)" class="page-fixed">
            <LoadingSkeleton v-if="slowPage && !panelPages.has(page)" label="正在读取页面数据…" class="page-skeleton"/>
      <div v-if="message" class="wb-notice" role="status">{{ message }}<button @click="message=''">×</button></div>
      <div v-if="error" class="wb-notice error" role="alert">{{ error }} <button @click="reloadAll">重试</button></div>
      <div v-if="job && busy" class="wb-job"><span class="wb-spinner"></span><b>正在核对接口与写入数据</b><span>{{ job.progress }}/{{ job.total || '…' }}</span><progress :value="job.progress" :max="job.total || 1"/></div>
          </div>
          <div v-if="!calendarReady" class="page-body">
            <div v-if="sessionError" class="wb-notice error" role="alert">交易日历暂不可读 <button class="wb-button" @click="refreshSession">重试</button></div>
            <LoadingSkeleton v-else label="正在核对交易日…"/>
          </div>
          <div v-else class="page-body">
      <nav v-if="page==='mood'" class="wb-tabs research-tabs screen-tabs" aria-label="情绪视图">
        <button v-for="tab in moodSections" :key="tab.key" :aria-pressed="moodSection===tab.key" :data-tab="tab.key" :data-pool="tab.key" :class="{active:moodSection===tab.key}" @click="tab.key==='diary'?navigate('diary'):setStudyPanel(tab.key)">{{ tab.name }}</button>
      </nav>
      <LiveMarketViews v-if="['dragon','capital','sector','monitor'].includes(page)" :page="page" :day="day" :mode="mode" :auto-refresh="autoRefresh" @stock="openResearchStock" @archive-day="openArchiveDay" @screen="openTodayPool" @source="openPageSource"/>
      <template v-else-if="page==='diary'">
        <nav class="wb-tabs screen-tabs diary-nav" aria-label="涨停日记视图">
          <button v-for="(label,key) in diaryPages" :key="key" :aria-pressed="studyPanel===key"
            :data-tab="key" @click="setStudyPanel(key)">{{label}}</button>
        </nav>
        <DiaryValidation v-if="studyPanel==='validation'" :day="day" @stock="openResearchStock"/>
        <LimitDiary v-else :day="day" :panel="studyPanel" @panel="setStudyPanel"
          @date="openArchiveDay" @stock="openResearchStock" @open="openWorkflow"/>
      </template>
      <MarketPanel v-else-if="panelPages.has(page) && (page!=='mood' || moodSection!=='breadth')" :page="page" :day="day" :mode="mode" :auto-refresh="autoRefresh" :mood-view="moodSection" @stock="openResearchStock" @archive-day="openArchiveDay">
        <template #mood-wire>
          <NasFeed feed="finance" live :preview-count="10" :auto="autoSync || holiday" @more="navigate('wire')"/>
        </template>
      </MarketPanel>
      <IndustryLivePanel v-else-if="page==='industry'" :day="day" :auto-refresh="autoRefresh" @stock="openResearchStock"/>
      <LimitPoolPanel v-else-if="page==='pool'" :day="day" :auto-refresh="autoRefresh" @stock="openResearchStock"/>
      <LiveFundFlowPanel v-else-if="page==='fundflow'" :day="day" :auto-refresh="autoRefresh"/>
      <NewsPage v-else-if="page==='news' || page==='wire'" :key="page" :live="page==='wire'" :auto="autoSync || holiday" :day="page==='wire'?today:day" @date="openArchiveDay"/>
      <NasFeed v-if="page==='overview' && !readOnly" feed="finance" compact live :auto="autoSync || holiday" @more="navigate('wire')"/>
      <nav v-if="page==='screen' && strategyStyle==='short'" aria-label="标的工作台视图" class="wb-tabs research-tabs screen-tabs">
        <button v-for="item in screenSections" :key="item.key" :aria-pressed="screenSection===item.key" :class="{active:screenSection===item.key}" @click="screenSection=item.key">{{ item.name }}</button>
      </nav>
      <div v-if="page==='screen' && strategyStyle==='short' && screenSection==='filters'" class="wb-phasebar"><button v-for="(p,i) in phases" :key="p.key" :class="{active:phase===p.key}" @click="setPhase(p.key)"><b>0{{ i+1 }}</b><span>{{ p.title }}<small>{{ p.subtitle }}</small></span><em v-if="i<2">→</em></button><div class="wb-phase-status"><span class="wb-dot"></span>{{ data?.previous_date ? '前一交易日 '+data.previous_date : '交易日历待准备' }}</div></div>
      <div v-if="data?.is_trade_day===false" class="wb-notice">{{ day }} 休市</div>
      <div v-if="modePage && strategyStyle==='short' && data?.entry_policy && page==='screen' && screenSection==='filters'" class="wb-notice"><strong>{{ entryLabel }}</strong><HelpTip>短线买入仅限早盘，持仓遵守T+1。</HelpTip></div>

      <MarketMood v-if="page==='mood' && moodSection==='breadth'" :day="day" :busy="busy" @stock="openResearchStock"/>
      <MarketSessionStrip v-if="['mood','auction','sector'].includes(page)" :day="day"/>
      <template v-if="page==='screen' && strategyStyle==='short' && screenSection==='filters'">
        <MarketMinuteCoverage v-if="phase!=='pre'" :day="day" :coverage="data?.market_minute_coverage"/>
      </template>

      <section v-if="page==='screen' && strategyStyle==='short' && screenSection==='filters'" :data-phase="phase==='live' && feedWarning?'stale':phase" class="wb-panel wb-screen-panel">
        <div class="wb-panel-title"><div><h3>{{ atClose?'收盘筛选':phaseName(phase) }} · 研究名单</h3><span>{{ groupHint }} <HelpTip>短线按原规则筛选。待确认须有策略跟踪、有效信号、我的观察、强势池或前日榜单等依据。休市按同日收盘价复核，仅供研究。实际决策见策略跟踪名单。</HelpTip></span></div><div class="wb-inline"><button class="wb-button danger" :disabled="!hasCustomFilters" @click="resetFilters()">重置筛选</button><button data-action="write" class="wb-button primary" :title="writeHint" :disabled="readOnly || busy || !historyCodes.length" @click="collect('history',historyCodes)">补齐待计算20只日线</button></div></div>
        <DisclosureNotice :rows="observationRows" @stock="openResearchStock"/>
        <nav class="wb-triage screen-groups" :aria-busy="loading" aria-label="候选分组">
          <button v-for="(label,key) in groupLabels" :key="key" type="button" :data-group="key" :aria-pressed="tier===key" @click="tier=key">
            {{label}} <b>{{data?.date===day ? groups[key].length : '…'}}</b>
          </button>
        </nav>
        <div class="wb-filterbar"><input aria-label="搜索股票" v-model="search" placeholder="⌕ 代码、名称、概念"/><select aria-label="候选范围" v-model="scope"><option value="all">全部股票</option><option value="pool">{{ phase==='pre'?'前日涨停':'当日涨停' }}</option><option value="strong">强势池</option><option value="saved">我的观察</option></select><select aria-label="行业筛选" v-model="industry"><option value="">全部行业</option><option v-for="s in industryOptions" :key="s.name" :value="s.name">{{ s.name }}（{{ s.count }}）</option></select><label><input type="checkbox" v-model="excludeST"/>排除ST / 退市标记</label><button class="wb-preset" @click="preset">{{ strategyStyle==='short' ? '应用：活跃强势' : '应用：趋势完整' }}</button></div>
        <nav v-if="tier==='pending' && pendingBreakdown.size" class="pending-reasons" aria-label="按未达条件筛选">
          <button type="button" :aria-pressed="!pendingReason" @click="pendingReason=''">全部 {{groups.pending.length}}</button>
          <button v-for="[reason,count] in pendingBreakdown" type="button" :key="reason" :aria-pressed="pendingReason===reason" @click="pendingReason=reason">{{reason}} · {{count}}</button>
        </nav>
        <div v-if="tier==='focus' && phase!=='pre' && watchSignals.length" class="minute-watch-signals">
          <strong>盘中形态</strong>
          <button v-for="s in watchSignals" :key="s.code" type="button" :title="[s.signal_inputs_asof?.slice(11,19),s.reason].filter(Boolean).join(' · ')" @click="openResearchStock(s.code)">
            {{ s.name || s.code }} <span :class="['minute-watch-badge',s.signal_level]">{{ s.signal_level==='confirmed'?'确认':'预信号' }}</span>
          </button>
        </div>
        <div class="wb-filter-numbers"><label>最低规则分 <input aria-label="最低规则分" type="number" min="0" max="100" v-model.number="minScore"/></label><label>{{ phase==='pre' ? '抢筹成交额 ≥' : '成交额 ≥' }} <input aria-label="最低成交额亿元" type="number" min="0" step="0.5" v-model.number="minAmount"/>亿</label><label>{{ phase==='pre' ? '抢筹涨幅' : '涨幅' }} <input aria-label="最低涨幅" type="number" v-model.number="minPct"/>至<input aria-label="最高涨幅" type="number" v-model.number="maxPct"/>%</label><label v-if="phase!=='pre'">量比 ≥ <input aria-label="最低量比" type="number" min="0" step="0.2" v-model.number="minVolume"/></label><button class="wb-text-button" @click="showRules=!showRules">{{ showRules ? '收起' : '查看' }}评分公式 ↗</button></div>
        <div v-if="showRules" class="wb-rules"><strong>规则 {{ data?.rule_version }}</strong><p>{{ strategyStyle==='trend' ? 'MA20>MA60：30分；价格>MA20：25分；MA20比五日前上升：25分；价格突破此前20日最高价：20分。日线必须覆盖至前一交易日且至少65条。' : phase==='pre' ? '抢筹成交额÷5000万，上限40分；抢筹涨幅÷5%，上限30分；抢筹委托额÷1亿，上限30分。负值对应0分。' : '成交额÷5亿，上限30分；量比÷3，上限25分；涨幅÷5%，上限25分；价格不低于开盘价20分。前三项均截断至0—各自上限。' }}</p><p>{{ data?.note }} 人气与行业只作旁证，未核验的资金指标不参与评分。</p></div>
        <div v-if="loading" class="wb-empty"><span class="wb-spinner"></span>正在读取本地证据…</div>
        <EmptyState v-else-if="!filtered.length" :title="day+' · '+phaseName(phase)+(data?.total?'没有匹配当前条件的标的':'尚无可用候选')" :detail="data?.total ? '切换分组或调整筛选条件。' : readOnly ? '所选交易日没有这个阶段的候选记录。' : '可用右上方同步按钮获取本阶段数据。'"/>
        <div v-else class="wb-table-scroll page-scroll"><table class="wb-table"><thead><tr><th>标的 / 方向</th><th :aria-sort="sort==='score'?(sortDescending?'descending':'ascending'):undefined"><button @click="sortScreen('score')">规则分 {{sort==='score'?(sortDescending?'↓':'↑'):''}}</button></th><th>{{ phase==='pre' ? '抢筹涨幅' : atClose?'收盘 / 涨幅':'现价 / 涨幅' }}</th><th :aria-sort="sort==='amount'?(sortDescending?'descending':'ascending'):undefined"><button @click="sortScreen('amount')">{{ phase==='pre' ? '抢筹成交额' : '成交额 / 量比' }} {{sort==='amount'?(sortDescending?'↓':'↑'):''}}</button></th><th>证据与风险</th><th>操作</th></tr></thead><tbody><tr v-for="r in screenPager.rows" :key="r.code" :class="{selected:selected?.code===r.code}" @click="openStock(r)"><td><button type="button" class="wb-text-button stock-name" :aria-label="r.name+' '+r.code+' 行情'" @click.stop="openStock(r)"><strong>{{ r.name }}</strong></button><small>{{ r.code }} <span v-if="r.industry" :class="sectorTone(r.industry_code || r.industry)" :title="industryHint(r)">{{ r.industry }}</span></small></td><td><div class="wb-score"><b>{{ r.score ?? '—' }}</b><div><i :style="{width:(r.score || 0)+'%'}"></i></div></div><small v-if="disclosure.byCode.has(r.code)" class="wb-amber" :title="disclosure.byCode.get(r.code).title">公告风险</small><small v-else>{{groupLabels[r.decision.tier]}}</small></td><td><strong v-if="phase!=='pre'">{{ price(r.price) }}</strong><span :class="tone(phase==='pre'?r.auction_pct:r.pct_chg)">{{ pct(phase==='pre'?r.auction_pct:r.pct_chg) }}</span></td><td><strong class="amount-value">{{ amount(phase==='pre'?r.auction_amount:r.amount) }}</strong><small v-if="phase!=='pre'">量比 {{ r.volume_ratio ?? '—' }} · 换手 {{ pct(r.turnover) }}</small></td><td><div class="wb-tags"><span v-if="r.decision.evidence && !r.strong && !r.in_pool && !r.tags?.includes('前日龙虎榜')" class="track-evidence">{{ r.decision.evidence }}</span><span v-if="r.in_pool" class="red">{{ phase==='pre' ? '前日涨停' : '涨停池' }} {{ r.consecutive || '' }}</span><span v-if="r.strong">{{ phase==='pre' ? '前日强势' : '强势池' }}</span><span v-if="r.tags?.includes('前日龙虎榜')">前日龙虎榜</span><span v-if="r.popularity">人气 #{{ r.popularity }}</span><span v-if="strategyStyle==='trend' && r.trend.ma20" class="green">MA20 {{ r.trend.ma20 }}</span></div><small v-if="disclosure.byCode.has(r.code)" class="reason-ellipsis wb-amber" :title="disclosure.byCode.get(r.code).detail">{{disclosure.byCode.get(r.code).title}}</small><small v-else class="reason-ellipsis" :data-tier="r.decision.tier" :title="r.decision?.reason || r.risks[0] || r.freshness.label">{{ r.decision?.reason || r.risks[0] || r.freshness.label }}</small></td><td><button data-action="write" class="wb-button small primary" :title="writeHint" :disabled="readOnly" @click.stop="savePlan(r)">{{ savedCodes.has(r.code) ? '已观察' : '＋ 观察' }}</button></td></tr></tbody></table></div>
        <PagerBar :pager="screenPager"/>

      </section>

      <template v-if="page==='screen' && strategyStyle==='short' && screenSection==='filters'">
        <section class="wb-metrics">
          <article><label>{{ phase==='pre' ? '抢筹上涨 / 下跌' : '上涨 / 下跌' }}</label><strong><span class="wb-up">{{ data?.market.up ?? '—' }}</span><em>/</em><span class="wb-down">{{ data?.market.down ?? '—' }}</span></strong><small>{{ phase==='pre' ? '竞价样本 · breadth口径' : '全市场 · breadth口径' }}<HelpTip label="涨跌家数口径说明">全站唯一权威口径 breadth.py：全市场含北交所；剔除停牌（价格≤0）、旧时间、无涨幅；平盘单列不并入涨跌。数据时间 {{ data?.market.as_of ? timestamp(data.market.as_of) : '待核' }}{{ data?.market.pool_total ? ' · 有效样本 '+data.market.pool_total+' 只' : '' }}{{ data?.market.flat!=null ? ' · 平盘 '+data.market.flat+' 只' : '' }}。</HelpTip></small></article>
          <article><label>{{ phase==='pre' ? '前日涨停 / 跌停' : '涨停 / 跌停' }}</label><strong>{{ data?.market.limit_up ?? '—' }}<em>/</em>{{ data?.market.limit_down ?? '—' }}</strong><small>独立股池 · {{ data?.context_date }}</small></article>
          <article><label>{{ phase==='pre' ? '前日炸板记录' : '炸板记录' }}</label><strong class="wb-amber">{{ data?.market.broken ?? '—' }}</strong><small>股池记录 · {{ data?.health?.find(h=>h.api==='stockpool_broken_board')?.fetched_at?.slice(11,19)||'时间待核' }}</small></article>
          <article><label>{{ phase==='pre' ? '抢筹成交额' : '成交额' }}</label><strong class="amount-value">{{ amount(data?.market.amount) }}</strong><small>{{ quoteLabel }}</small></article>
        </section>
        <section class="screen-market-context"><div class="wb-context-grid"><section class="wb-panel"><div class="wb-panel-title"><h3>盘面温度分布</h3><span>{{ phase==='pre'?'抢筹样本 · 竞价涨幅':breadthPrevious?'上次有效截面 · '+breadthPrevious:'按当前快照涨跌幅' }}</span></div>
          <p v-if="!bins.length" role="status" :aria-busy="loading">{{ loading?'正在读取涨跌幅…':phase==='pre'?'暂无可核验的竞价涨幅':'尚无本日可核验的涨跌幅' }}</p><div v-else class="wb-breadth"><div v-for="bin in bins" :key="bin.label"><strong>{{ bin.count }}</strong><div :style="{height:Math.max(3,bin.count/maxBin*55)+'px',background:bin.color}"></div><small>{{ bin.label }}</small></div></div></section>
          <section class="wb-panel"><div class="wb-panel-title"><h3>{{ phase==='pre' ? '竞价方向' : '涨停行业线索' }}</h3><span>{{ phase==='pre' ? '竞价涨幅' : '池内数量，不等于板块强度' }}</span></div><div class="wb-sector-strip"><component v-for="s in sectors" :is="phase==='pre'?'span':'button'" :key="s.name" :type="phase!=='pre'?'button':undefined" @click="phase!=='pre' && (industry=industry===s.name?'':s.name)" :class="[sectorTone(s.code||s.name),{selected:industry===s.name}]"><span>{{ s.name }}</span><b>{{ s.value }}</b></component><EmptyState v-if="!sectors.length" title="该阶段尚无有效板块证据"/></div></section></div></section>
      </template>
      <ExecutionDesk v-if="page==='screen' && strategyStyle==='short' && screenSection==='decisions'" id="decision-candidates" :day="day" @open="openWorkflow" @stock="openResearchStock"/>
      <template v-if="page==='plans'"><ObservationPlans :plans="plans" :day="day" @refresh="loadPlans" @stock="openResearchStock"/><details open class="wb-panel plans-statistics"><summary>策略整体统计与自动观察记录</summary><PaperObserver/></details></template>

      <div v-if="page==='review'" class="review-report-layout">
        <DailyReview :day="day" @stock="openResearchStock" @open="openWorkflow"/>
        <aside class="review-companion">
          <ShadowPanel compact read-only :day="day" @inspect="openWorkflow('execution','shadow')"/>
          <section class="wb-panel review-breadth">
            <div class="wb-panel-title"><h3>市场广度</h3><button class="wb-text-button review-mood-link" @click="openWorkflow('mood','breadth')">情绪与梯队 ↗</button></div>
            <div v-if="breadthSnapshot" class="review-breadth-values">
              <div class="breadth-dial" :style="{'--rise-end':breadthSnapshot.rise+'%','--fall-start':breadthSnapshot.fallStart+'%'}">
                <div><strong>{{breadthSnapshot.pct}}%</strong><small>上涨占比</small></div>
              </div>
              <dl>
                <div><dt>上涨</dt><dd class="wb-up">{{number(breadthSnapshot.up)}}</dd></div>
                <div><dt>下跌</dt><dd class="wb-down">{{number(breadthSnapshot.down)}}</dd></div>
                <div><dt>有效样本</dt><dd>{{number(breadthSnapshot.sample)}}</dd></div>
              </dl>
            </div>
            <EmptyState v-else compact title="市场广度待核验"/>
          </section>
          <BloggerReview :day="day"/>
          <div class="wb-panel review-notebook">
            <div class="wb-panel-title"><h3>复盘笔记 <HelpTip>笔记按日期保存在当前浏览器。摘要保留缺项标记。</HelpTip></h3>
              <button class="wb-button small" @click="exportReview">导出摘要 ↓</button></div>
            <textarea v-if="!readOnly||reviewNote" :disabled="readOnly" :title="writeHint" v-model="reviewNote" @input="saveReviewNote" placeholder="记录主线、分歧与次日验证条件…"></textarea>
            <p v-else class="wb-muted">当日暂无本地笔记</p>
          </div>
        <details class="wb-panel review-detail review-evidence">
          <summary>盘后证据清单 <small>{{ data?.market?.limit_up ?? '—' }} 条涨停 / {{ data?.market?.limit_down ?? '—' }} 跌停 / {{ data?.market?.broken ?? '—' }} 炸板（股池记录）</small></summary>
          <button data-action="write" class="wb-button primary" :title="writeHint" :disabled="readOnly || busy" @click="setPhase('review'); collect('review')">采集盘后数据</button><div v-for="h in data?.health.filter(x=>['stockpool_limit_up','stockpool_limit_down','stockpool_broken_board','anomaly_emotion_cycle','lhb_daily'].includes(x.api))" :key="h.api" class="wb-check-row"><span>{{ h.name }}</span><b :class="'status-'+h.status">{{ h.status==='untested'?'本日未采集':statusName(h.status) }}</b><small>{{ h.rows }}条</small></div>
        </details>
        </aside>
        <ReviewBoard :day="day" @stock="openResearchStock"/>
      </div>
      <SystemInspection v-if="page==='system'" :day="day" @open="openSystemPage" @stock="openLedgerStock"/>
      <DataWorkspace v-if="page==='data'" :key="dataSource" :initial-api="dataSource" @open-source="openPageSource"  :health="data?.health||[]" :day="day" :busy="busy" @collect="collect"/>
      <SimulationAccount v-if="['execution','portfolio'].includes(page)" @stock="openLedgerStock" @inspect="openResearchStock" @date="openArchiveDay"/><StrategyCenter v-if="page==='strategy' && strategyStyle==='short'" :day="day" @open="openWorkflow" @stock="openResearchStock"/><ReplayCenter v-if="page==='replay' && strategyStyle==='short'" @stock="openLedgerStock"/><OverviewSummary v-if="page==='overview' && strategyStyle==='short'" :day="day" @stock="openLedgerStock" @open="openWorkflow"/>
      <Research v-if="page==='research' && strategyStyle==='short'" :day="day" :mode="strategyStyle" :busy="busy" @collect="collect" @stock="openResearchStock"/>
      <TrendWorkspace v-if="modePage && strategyStyle==='trend'" :day="day" :page="page" :busy="busy" @stock="openTrendStock" @collect="collect" @saved="loadPlans"/>
          </div>
        </div>
      </div>
      <footer class="wb-footer"><span>观脉 · 研究与观察系统</span><span>{{ day }} / {{ modePage ? (strategyStyle==='short'?'短线':'趋势') : '共享记录' }} · 源时间与采集时间分别记录</span></footer>
    </main>
    <div v-if="selected" class="wb-drawer-backdrop" @click.self="closeStock">
      <aside ref="stockDialog" class="wb-drawer" role="dialog" aria-modal="true" aria-labelledby="stock-chart-title" tabindex="-1"
        @keydown.esc.stop="closeStock" @keydown.tab="keepDialogFocus">
        <header class="stock-chart-head">
          <div><small>个股行情 · {{selected.code}} · {{stockDay}}</small><h2 id="stock-chart-title">{{selected.name}}</h2></div>
          <button class="wb-close" type="button" aria-label="关闭个股行情" @click="closeStock">×</button>
        </header>
        <div class="stock-drawer-grid">
          <QuoteTerminal :code="selected.code" :day="stockDay" :archive-only="stockDay!==day" :preferred-at="selectedTrade?.at" :confirm-time="selectedTrade?.at?.slice(0,10)===stockDay?(selectedTrade?.evidence?.gate?.bar?.t||selectedTrade?.trigger_at)?.slice(11,16):undefined" :revision="chartRevision" @view="chartView=$event"/>
          <div class="stock-side">
            <FiveLevelPanel v-if="stockDay===day" :day="stockDay" :code="selected.code" embedded :auto-refresh="autoRefresh"/>
          </div>
        </div>
        <div v-if="selectedTrade?.at?.slice(0,10)===stockDay" class="wb-panel"><h3>模拟{{selectedTrade.side==='buy'?'买入':'卖出'}} · {{selectedTrade.at.slice(11,19)}} · {{selectedTrade.price}} 元</h3><TradeEvidence :order="selectedTrade"/></div>
        <p v-if="selected.source_at" class="wb-footnote">{{phase==='pre'?'竞价截面':'选股截面'}} {{selected.source_at}}<template v-if="selected.score!=null"> · 规则分 {{selected.score}}</template></p>
        <details v-if="stockDay===day" class="wb-chart-note"><summary>手动更新</summary><div class="wb-inline"><button data-action="write" class="wb-button small primary" :title="writeHint" :disabled="readOnly || busy" @click="collect('intraday',[selected.code])">更新分时</button><button data-action="write" class="wb-button small primary" :title="writeHint" :disabled="readOnly || busy" @click="collect('history',[selected.code])">补齐日线</button><button data-action="write" class="wb-button small primary" :title="writeHint" :disabled="readOnly || busy || day!==today" @click="collect('watchquote',[selected.code])">刷新个股行情</button></div><button data-action="write" class="wb-button small primary" :title="writeHint" :disabled="readOnly || busy" @click="collect('execution',[selected.code])">补采此股早盘分钟线与涨跌停价</button></details><p class="wb-footnote">图表用于查看后续表现；不改写历史候选。未核验复权口径的数据不用于收益计算。</p><DataExplorer v-if="stockDay===day" :stock-code="selected.code" :day="day"/><template v-if="stockDay===day"><h3>为什么得到这个分数？</h3><div v-if="!selected.factors?.length" class="wb-rules">当前没有完整评分依据，请先核验所选日期的数据。</div><div v-for="f in selected.factors" :key="f.label" class="wb-factor"><div><strong>{{ f.label }}</strong><small>{{ typeof f.value==='number' ? number(f.value) : f.value || '字段缺失' }}</small></div><b>{{ f.points ?? '—' }} / {{ f.max }}</b><progress :value="f.points || 0" :max="f.max"/></div><div class="wb-tags"><span v-for="r in selected.risks" :key="r" class="amber">{{ r }}</span></div><h3>记录我的观察理由</h3><textarea :disabled="readOnly" :title="writeHint" v-model="planNote" placeholder="例如：关注板块持续性，等待回踩确认；记录失效条件…"></textarea><button data-action="write" class="wb-button primary full" :title="writeHint" :disabled="readOnly" @click="savePlan(selected,planNote)">保存观察计划与当前依据</button><p class="wb-footnote">同日、同模式、同阶段重复保存不会覆盖原始依据。</p></template></aside></div>
  </div>
</template>
<script setup>
import {ref,shallowRef,computed,watch,provide,nextTick,onMounted,onUnmounted} from 'vue'
import axios from 'axios'
import {screenView,unpackScreen} from './screenViews.js'
import {marketBins} from './marketBins.js'
import {useMarketFeed} from './useMarketFeed.js'
import QuoteTerminal from './QuoteTerminal.vue'
import FiveLevelPanel from './FiveLevelPanel.vue'
import {rememberStock} from './currentStock.js'
import IndustryLivePanel from './IndustryLivePanel.vue'
import LimitPoolPanel from './LimitPoolPanel.vue'
import LiveFundFlowPanel from './LiveFundFlowPanel.vue'
import SystemInspection from './SystemInspection.vue'
import {sectorTone} from './semanticColors.js'
import NavIcon from './NavIcon.vue'
import HelpTip from './HelpTip.vue'
import {timestamp} from './marketPanelModel.js'
import NewsPage from './NewsPage.vue'
import PaperObserver from './PaperObserver.vue'
import ObservationPlans from './ObservationPlans.vue'
import {screenGroups} from './selection.js'
import DisclosureNotice from './DisclosureNotice.vue'
import {useDisclosureWatch,visibleGroups,visibleRows} from './disclosureWatch.js'
import DataExplorer from './DataExplorer.vue'
import Research from './Research.vue'
import StockLookup from './StockLookup.vue'
import TrendWorkspace from './TrendWorkspace.vue'
import BloggerReview from './BloggerReview.vue'
import ReviewBoard from './ReviewBoard.vue'
import LimitDiary from './LimitDiary.vue'
import DiaryValidation from './DiaryValidation.vue'
import DailyReview from './DailyReview.vue'
import SimulationAccount from './SimulationAccount.vue'
import ShadowPanel from './ShadowPanel.vue'
import TradeEvidence from './TradeEvidence.vue'
import NasFeed from './NasFeed.vue'
import OverviewSummary from './OverviewSummary.vue'
import {toggledOverlay} from './workbenchContext.js'
import EmptyState from './EmptyState.vue'
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'
import {preferTradable} from './tradable.js'
import StrategyCenter from './StrategyCenter.vue'
import ReplayCenter from './ReplayCenter.vue'
import DataWorkspace from './DataWorkspace.vue'
import MarketMood from './MarketMood.vue'
import ExecutionDesk from './ExecutionDesk.vue'
import './workbench.css'
import './refinement.css'
import './terminal.css'
import LoadingSkeleton from './LoadingSkeleton.vue'
import {usePageLoading} from './pageLoading.js'
import MarketPanel from './MarketPanel.vue'
import LiveMarketViews from './LiveMarketViews.vue'
import {useMoodFields} from './useMoodFields.js'
import MarketSessionStrip from './MarketSessionStrip.vue'
import MarketMinuteCoverage from './MarketMinuteCoverage.vue'
import {visibleWatchSignals} from './minuteEvidence.js'
import {navGroups,navGroupsFor,pagesForMode,defaultPageFor,navigation,historyPages,panelPages,tradingDay,routeContext,validReviewDay,healthSources} from './contextMode.js'
import {setSurface} from './apiSurface.js'
import './context.css'
import './layoutFlow.css'
import './designSystem.css'
import './detailLayout.css'
import './studyViews.css'
import './terminalShell.css'
import './terminalViews.css'
import './screenTriage.css'
import {validPanel,diaryPages} from './studyViews.js'
const SUMMARY_PAGES = new Set(['overview','execution','mood','auction','sector','system','strategy','review','diary'])
const LIST_PAGES = new Set(['screen','research','plans','replay','data','dragon','capital','monitor','industry','pool','fundflow'])
const pageLayout=computed(()=>SUMMARY_PAGES.has(page.value)?'summary':LIST_PAGES.has(page.value)?'list':'summary')
const today=ref(tradingDay())
// Distinguishes a hand-picked history day from the system's live default. Only the
// default rolls forward across midnight or resolves down to the latest trading day.
const initial=routeContext(location.search,today.value)
const hasReviewAnchor=()=>validReviewDay(new URLSearchParams(location.search).get('day'),today.value)
const manualDay=ref(initial.mode==='review' && hasReviewAnchor())
const navOpen=ref(false)
const day=ref(initial.day),mode=ref(initial.mode),page=ref(initial.page)
const strategyStyle=ref('short'),phase=ref(initial.mode==='review'?'review':'live')
const data=shallowRef(null),plans=ref([]),loading=ref(false),busy=ref(false),error=ref(''),message=ref(''),job=ref(null)
const slowPage=usePageLoading([page,day,mode,phase,strategyStyle])
const readOnly=computed(()=>mode.value==='review')
const visibleNavGroups=computed(()=>navGroupsFor(mode.value))
// 共享读模型按当前面请求：进入复盘后不会再有 /api/live 的调用。
watch(mode,m=>setSurface(m),{immediate:true})
const groupName=computed(()=>visibleNavGroups.value.find(g=>g.items.some(n=>n.key===page.value))?.name)
const isForward=computed(()=>['plans','research'].includes(page.value))
const studyPanel=ref(panelFromUrl(initial.page))
const attributionPrefs={daily:ref(false),axis:ref('positions'),desc:ref(false)}
function panelFromUrl(target){return validPanel(target,new URLSearchParams(location.search).get('panel')) || (target==='diary'?'cycle':'')}
function setStudyPanel(value){
 studyPanel.value=validPanel(page.value,value)
 updateRoute(true)
}
const screenSections=[{key:'filters',name:'候选筛选'},{key:'decisions',name:'策略跟踪名单'}]
const screenSection=ref('filters')
const moodSection=computed(()=>validPanel('mood',studyPanel.value)||'summary')
const moodSections=[{key:'summary',name:'情绪与股池'},{key:'breadth',name:'市场广度与连板梯队'},
 {key:'up',name:'涨停股池'},{key:'broken',name:'炸板股池'},{key:'strong',name:'强势股池'},{key:'diary',name:'涨停日记'}]
const modePage=computed(()=>['overview','screen','research','strategy','replay'].includes(page.value))
const writeHint=computed(()=>readOnly.value?'历史记录只读':undefined)
const session=ref(null),sessionError=ref(false)
const holiday=computed(()=>session.value?.today===today.value && session.value.state==='closed')
const autoSync=ref(true),autoRefresh=computed(()=>!readOnly.value&&autoSync.value&&!holiday.value),clockTick=ref(Date.now())
const marketFeed=useMarketFeed(readOnly,autoRefresh,day,clockTick,session)
const feedWarning=marketFeed.warning,feedBanner=marketFeed.banner
const shClock=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'})
const accountLoading=ref(false),accountReadError=ref('')
// 手选复盘日期不滚动。未指定日期时，两种模式都使用交易所日历。
// 未就绪前不发带日期（必填 day）的行情读请求，避免用自然日抢跑（休市日会先用今天发一次）。
const calendarReady=computed(()=>(readOnly.value && (manualDay.value || sessionError.value)) || session.value?.today===today.value)
const disclosureDay=computed(()=>calendarReady.value && !readOnly.value && day.value===today.value &&
 ['overview','screen','execution'].includes(page.value) ? day.value : '')
const disclosure=useDisclosureWatch(disclosureDay,autoRefresh,clockTick)
const moodFeed=useMoodFields(day,mode,page,undefined,calendarReady)
const mood=moodFeed.mood
const breadthSnapshot=computed(()=>{
 const {up,down,sample,breadth}=moodFeed.fields.value
 if(![up.value,down.value,sample.value].every(Number.isInteger)||!sample.value||
    up.value+down.value>sample.value||breadth==null)return null
 return {up:up.value,down:down.value,sample:sample.value,pct:breadth,
   rise:100*up.value/sample.value,fallStart:100-100*down.value/sample.value}
})
const isTradeDay=computed(()=>{
 if(session.value?.today===day.value)return session.value.state==='unknown'?undefined:session.value.is_trade_day
 return data.value?.date===day.value ? data.value.is_trade_day : undefined
})
const account=ref(null),dayAccount=computed(()=>account.value?.days?.find(d=>d.day===day.value))
const liveMinuteWatch=ref([])
let watchRequest
const rawWatchSignals=computed(()=>visibleWatchSignals(dayAccount.value?.decisions,liveMinuteWatch.value,readOnly.value,clockTick.value))
const watchSignals=computed(()=>visibleRows(rawWatchSignals.value,disclosure.value))
async function refreshMinuteWatch(){
 watchRequest?.abort()
 watchRequest=null
 if(page.value!=='screen'||readOnly.value||phase.value!=='live'||strategyStyle.value!=='short'){
   liveMinuteWatch.value=[]
   return
 }
 const controller=new AbortController()
 watchRequest=controller
 try{
   const {data:result}=await axios.get('/api/workbench/minute-watch',{signal:controller.signal,timeout:5000})
   if(!controller.signal.aborted)liveMinuteWatch.value=result.day===day.value?result.items||[]:[]
 }catch{if(!controller.signal.aborted)liveMinuteWatch.value=[]}
 finally{if(watchRequest===controller)watchRequest=null}
}
const shownEquity=computed(()=>readOnly.value?dayAccount.value?.equity:account.value?.equity)
const money=v=>v==null?'—':Number(v).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})
const signedMoney=v=>v==null?'—':(v>0?'+':'')+money(v)
const band=computed(()=>readOnly.value?(dayAccount.value?.daily_pnl>0?'band-up':dayAccount.value?.daily_pnl<0?'band-down':'band-flat'):'')
const basis=computed(()=>dayAccount.value?.pause_basis||account.value?.audit?.find(a=>a.day===day.value&&a.pause_basis)?.pause_basis)
const paused=computed(()=>basis.value?basis.value!=='none':undefined)
const riskLabel=computed(()=>paused.value==null?'风控待核验':paused.value?'已暂停新增':'未触发暂停')
const riskHint=computed(()=>({peak:'权益峰值回撤暂停',daily:'当日亏损暂停',none:'所选日最新规则检查未触发暂停'}[basis.value]||'所选日缺少已记录的暂停判定'))
const lamps=computed(()=>healthSources.map(([key,label])=>{
 if(key==='market_snapshot_all' && feedWarning.value)return {key,label,state:'limited',title:feedWarning.value.label+' · '+feedWarning.value.card}
 const source=mood.value?.sources?.find(s=>s.api===key)
 const valid=['ready','local'].includes(source?.status)
 return {key,label,state:valid?'available':source?'limited':'unknown',title:label+' · '+(source?statusName(source.status):'未核验')+(source?.fetched_at?' · '+formatTime(source.fetched_at):'')}
}))
const pageSources = {
 auction:['auction_morning_grab_amount','竞价原始榜单'],mood:['stockpool_limit_up','涨停池明细'],diary:['stockpool_limit_up','涨停池明细'],
 capital:['flow_main_inflow_rank','主力净流入明细'],dragon:['lhb_daily','龙虎榜原始记录'],
 sector:['auction_morning_sector_pro','竞价板块明细'],monitor:['monitor_new_high','盘中监控原始记录'],strategy:['factors_top','因子排名'],
 review:['lhb_trader_records','游资交易记录'],research:['stockpool_strong','强势股池明细']
}
function sourceInUrl(){
 const name = new URLSearchParams(location.search).get('source') || ''
 return /^[a-z][a-z0-9_]{0,72}$/.test(name) ? name : ''
}
const dataSource=ref(sourceInUrl())
function openPageSource(source,sourceDay){
 if(sourceDay && sourceDay!==day.value){
   if(!validReviewDay(sourceDay,today.value))return
   day.value=sourceDay;mode.value='review';phase.value='review'
 }
 dataSource.value=source
 navigate('data')
}
function updateRoute(push=false,feedOverride){
 const url=new URL(location.href);url.searchParams.set('mode',mode.value);url.searchParams.set('page',page.value)
 if(validPanel(page.value,studyPanel.value) && (page.value!=='strategy' || strategyStyle.value==='short'))url.searchParams.set('panel',studyPanel.value);else url.searchParams.delete('panel')
 if(page.value==='data' && dataSource.value)url.searchParams.set('source',dataSource.value);else url.searchParams.delete('source')
 if(feedOverride)url.searchParams.set('feed',feedOverride)
 else if(!['wire','news'].includes(page.value))url.searchParams.delete('feed')
 if(readOnly.value && calendarReady.value)url.searchParams.set('day',day.value);else url.searchParams.delete('day')
 if(url.href!==location.href)history[push?'pushState':'replaceState'](history.state,'',url)
}
function navigate(target,targetPhase){
 navOpen.value=false
 if(!navigation.some(n=>n.key===target))return
 if(!pagesForMode(mode.value).has(target)){
  // 目标页面属于另一面（实盘/复盘）：一起切换模式，保持导航与接口面一致。
  mode.value=pagesForMode('review').has(target)?'review':'live'
  phase.value=mode.value==='review'?'review':(targetPhase||'live')
  if(mode.value==='live'){manualDay.value=false;today.value=tradingDay();day.value=resolveLiveDay()}
 }
 if(historyPages.has(target)&&!readOnly.value){mode.value='review';phase.value='review'}
 if(['research','review'].includes(target))phase.value='review'
 if(typeof targetPhase==='string'&&['pre','live','review'].includes(targetPhase))phase.value=targetPhase
 if(target!=='data')dataSource.value=''
 if(page.value!==target)selected.value=null
 studyPanel.value=validPanel(target,targetPhase)
 if(target==='strategy' && studyPanel.value)strategyStyle.value='short'
 page.value=target;updateRoute(true);window.scrollTo({top:0,behavior:'instant'})
}
function switchContext(next){
 if(next===mode.value)return
 mode.value=next;phase.value=next==='review'?'review':'live'
 if(next==='live'){manualDay.value=false;today.value=tradingDay();day.value=resolveLiveDay()}
 // 实盘与复盘的页面集合互不重叠：切面时跳到该面的默认页。
 if(!pagesForMode(next).has(page.value)){page.value=defaultPageFor(next);selected.value=null}
 updateRoute(true)
}
function chooseDay(event){
 const date=event.target.value
 if(!validReviewDay(date,today.value)){event.target.value=day.value;return}
 if(date!==day.value)openArchiveDay(date)
}
function openArchiveDay(date){
 if(!validReviewDay(date,today.value))return
 const fromWire=page.value==='wire'
 if(fromWire)page.value='news'
 manualDay.value=true;selected.value=null;mode.value='review';phase.value='review';day.value=date;updateRoute(true,fromWire?'daily':undefined)
}
function restoreRoute(){
 const linked=new URLSearchParams(location.search).get('stock')
 selected.value=null
 dataSource.value=sourceInUrl()
 const r=routeContext(location.search,today.value)
 mode.value=r.mode
 page.value=r.page
 manualDay.value=r.mode==='review' && hasReviewAnchor()
 // A cached calendar will not emit a second change when going back on a holiday.
 day.value=manualDay.value?r.day:resolveLiveDay()
 studyPanel.value=panelFromUrl(r.page)
 if(r.page==='strategy'&&studyPanel.value)strategyStyle.value='short'
 phase.value=r.mode==='review'?'review':'live'
 updateRoute()
 nextTick(()=>openLinkedStock(linked))
}
async function openTodayPool(){
 switchContext('live')
 strategyStyle.value='short'
 screenSection.value='filters'
 navigate('screen','live')
 await nextTick()
 scope.value='pool'
 tier.value='all'
}
async function openSystemPage(target){if(['screen','strategy','research'].includes(target))strategyStyle.value='short';navigate(target)}
const phases=[{key:'pre',title:'竞价确认',subtitle:'前日热点 · 约9:26后'},{key:'live',title:'盘中筛选',subtitle:'行情 · 跟踪'},{key:'review',title:'盘后验证',subtitle:'结果 · 复盘'}]
const phaseName=p=>phases.find(x=>x.key===p)?.title || p
const phaseLabel=computed(()=>phaseName(phase.value))
const search=ref(''),industry=ref(''),scope=ref('all'),excludeST=ref(true),minScore=ref(0),minAmount=ref(0),minPct=ref(-30),maxPct=ref(30),minVolume=ref(0),sort=ref('score'),sortDescending=ref(true),showRules=ref(false)


const entryLabel=computed(()=>{
 if(readOnly.value)return data.value?.entry_policy?.label || '历史入场规则'
 const hm=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(clockTick.value))
 if(day.value===today.value && data.value?.is_trade_day && hm>='11:30')return '早盘新增结束 · 持仓跟踪与次日准备'
 if(day.value===today.value && data.value?.is_trade_day && hm>='09:35')return '早盘动态确认 · 开盘延续 / 回踩转强 / 平台突破'
 return data.value?.entry_policy?.label || '等待交易时段核验'
})
const chartRevision=ref(0)
const selected=ref(null),selectedTrade=ref(null),planNote=ref(''),reviewNote=ref('')
let sequence=0,planSeq=0,timer=null,autoTimer=null,clockTimer=null,disposed=false
const number=v=>Number(v).toLocaleString('zh-CN',{maximumFractionDigits:2})
const price=v=>v==null?'—':Number(v).toFixed(2)
const amount=v=>v==null?'—':Math.abs(v)>=1e8?(v/1e8).toFixed(2)+'亿':Math.abs(v)>=1e4?(v/1e4).toFixed(0)+'万':number(v)
const pct=v=>v==null?'—':(v>0?'+':'')+Number(v).toFixed(2)+'%'
const tone=v=>v>0?'wb-up':v<0?'wb-down':''
const formatTime=v=>v?new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}).format(new Date(v)):'—'
const statusName=s=>({ready:'返回数据',local:'本地降级',empty:'返回为空',error:'请求失败',untested:'未实测'})[s] || s
const savedCodes=computed(()=>new Set(plans.value.filter(p=>p.trade_date===day.value && p.mode===strategyStyle.value && p.phase===phase.value).map(p=>p.code)))
const noScreenRows=Object.freeze([])
const screenRows=computed(()=>data.value?.date===day.value ? data.value.rows || noScreenRows : noScreenRows)
const ranked=computed(()=>{
 const list=screenRows.value.filter(r=>{
  const a=phase.value==='pre'?r.auction_amount:r.amount,p=phase.value==='pre'?r.auction_pct:r.pct_chg
  return (!search.value || `${r.code} ${r.name} ${r.tags.join(' ')}`.includes(search.value.trim())) && (!industry.value || r.industry===industry.value) && (!excludeST.value || !/ST|退/i.test(r.name)) && (scope.value==='all' || scope.value==='pool'&&r.in_pool || scope.value==='strong'&&r.strong || scope.value==='saved'&&savedCodes.value.has(r.code)) && (!minScore.value || r.score!=null&&r.score>=minScore.value) && (!minAmount.value || a!=null&&a>=minAmount.value*1e8) && (p==null ? minPct.value===-30&&maxPct.value===30 : p>=minPct.value&&p<=maxPct.value) && (!minVolume.value || r.volume_ratio!=null&&r.volume_ratio>=minVolume.value)
 });return preferTradable(list.sort((a,b)=>(b.score??-1)-(a.score??-1)))
})
const tier=ref('focus')
const atClose=computed(()=>phase.value!=='pre' && data.value?.date===day.value &&
 (data.value.phase==='closed'||data.value.market_minute_coverage?.status==='closed'||day.value<today.value))
const groupLabels=computed(()=>({
 focus:atClose.value?'收盘重点':'重点观察',pending:atClose.value?'待复核':'待确认',
 qualified:'其他达标',incomplete:'待补数据',excluded:'暂不考虑',all:'全部'
}))
// A clock tick only reclassifies the market when a signal actually expires.
const activeSignalCodes=computed(()=>rawWatchSignals.value.map(row=>row.code).join(','))
const researchGroups=computed(()=>screenGroups(ranked.value,{
 phase:phase.value,day:day.value,closed:atClose.value,saved:savedCodes.value,
 decisions:dayAccount.value?.decisions,signalCodes:activeSignalCodes.value.split(',').filter(Boolean)
}))
const groups=computed(()=>visibleGroups(researchGroups.value,disclosure.value))
const observationRows=computed(()=>{
 const risks=disclosure.value.byCode
 if(!risks.size)return noScreenRows
 const rows=researchGroups.value.all.filter(row=>risks.has(row.code))
 return rows.concat(activeSignalCodes.value.split(',').filter(code=>risks.has(code)).map(code=>({code})))
})
const pendingReason=ref('')
const pendingBreakdown=computed(()=>{
 const counts=new Map()
 for (const {decision} of groups.value.pending)
   counts.set(decision.reason,(counts.get(decision.reason)||0)+1)
 return counts
})
watch([tier,phase,day,strategyStyle],()=>{pendingReason.value=''})
watch(pendingBreakdown,counts=>{
 if(!counts.has(pendingReason.value))pendingReason.value=''
})
const filtered=computed(()=>{
 const group=groups.value[tier.value]
 return tier.value==='pending' && pendingReason.value
   ? group.filter(r=>r.decision.reason===pendingReason.value) : group
})
const groupHint=computed(()=>({
 focus:'规则达标中优先看 5 只，每行业最多 2 只',
 pending:'有跟踪依据、数据有效，仅差 1 项条件',
 qualified:'规则已达标，未进重点 5 只',
 incomplete:'缺字段或报价失效，不进入重点与待确认',
 excluded:'未达标、风险受限或跟踪已结束',
 all:'按筛选条件展示全部标的'
})[tier.value])
const userSort=ref(false)
function sortScreen(key){
 userSort.value=true
 sortDescending.value=sort.value===key?!sortDescending.value:true
 sort.value=key
}
function screenOrder(){
 if(!userSort.value)return null
 const key=sort.value==='amount'?(phase.value==='pre'?'auction_amount':'amount'):'score'
 const dir=sortDescending.value?-1:1
 return (a,b)=>a[key]==null?Number(b[key]!=null):b[key]==null?-1:dir*(a[key]-b[key])
}
const screenPager=usePager(filtered,10,{sort:screenOrder,resetOn:[tier,pendingReason,search,industry,scope,excludeST,minScore,minAmount,minPct,maxPct,minVolume,sort,sortDescending,phase,day,strategyStyle]})
const historyCodes=computed(()=>ranked.value.filter(r=>strategyStyle.value!=='trend' || r.score==null).slice().sort((a,b)=>(b.amount||b.auction_amount||0)-(a.amount||a.auction_amount||0)).slice(0,20).map(r=>r.code))
const lastBreadth=ref(null)
const currentBins=computed(()=>marketBins(screenRows.value,phase.value==='pre'?'auction_pct':'pct_chg'))
const breadthPrevious=computed(()=>!readOnly.value && !currentBins.value.length && phase.value==='live' && lastBreadth.value?.day===day.value && feedWarning.value ? lastBreadth.value.time : null)
const bins=computed(()=>breadthPrevious.value?lastBreadth.value.bins:currentBins.value)
watch(currentBins,(rows)=>{
 if(phase.value!=='live'||readOnly.value||!rows.length)return
 const stamp=data.value?.market_minute_coverage?.source_at
 if(stamp?.startsWith(day.value))lastBreadth.value={day:day.value,time:stamp.slice(11,19),bins:rows}
})
const maxBin=computed(()=>Math.max(1,...bins.value.map(b=>b.count)))
const sectors=computed(()=>phase.value==='pre'?(data.value?.auction_sectors||[]).slice(0,8).map(s=>({name:s.bkName,value:pct(Number(s.jjzf))})):(data.value?.industries||[]).slice(0,8).map(s=>({name:s.name,value:s.count+'只'})))
// Whole-market THS taxonomy (90 二级 boards) drives the filter; the pool strip
// above stays date-scoped. Counts are reference membership, not today's heat.
const industryOptions=computed(()=>{
 const groups=data.value?.board_groups
 if(groups?.length)return groups.map(s=>({name:s.board,count:s.count}))
 const taxonomy=data.value?.industry_taxonomy||[]
 if(taxonomy.length)return taxonomy.map(s=>({name:s.name,count:s.count}))
 const counts=new Map()
 for(const r of ranked.value||[])if(r.industry&&r.industry!=='未归类')counts.set(r.industry,(counts.get(r.industry)||0)+1)
 return [...counts].map(([name,count])=>({name,count})).sort((a,b)=>b.count-a.count)
})
function industryHint(r){
 if(r.board_src){
   const source=({fuyao:'同花顺官方补录',ths_local:'同花顺行业快照',youzi:'柚子二级行业',pool_evidence:'当日股池',local_fit:'本地拟合',override:'本地补录'})[r.board_src]||'暂无可核实行业'
   return [source,r.board_as_of?.slice(0,10),r.reference_only?'仅作分类参考':''].filter(Boolean).join(' · ')
 }
 if(!r.industry||r.industry==='未归类')return '行业待归类：本地同花顺快照与当日池证据均未覆盖'
 if(r.industry_source==='stockpool')return '当日涨停/强势池行业口径'
 if(r.industry_source==='sector_of_stock')return '量脉当日个股所属板块（申万口径）'
 return '同花顺二级行业 · 本地参考快照'+(data.value?.industry_taxonomy_note?' · '+data.value.industry_taxonomy_note:'')
}
const quoteLabel=computed(()=>{if(phase.value==='pre')return '早盘抢筹排行，非全市场';if(feedWarning.value)return '行情 '+feedWarning.value.card;const r=data.value?.rows?.find(r=>r.source_at);return r?'报价 '+r.source_at+' · '+r.freshness.label:'快照尚未就绪'})
function openWorkflow(target,section){
 if(target==='mood' && !section)section='breadth'
 if(page.value==='overview' && target==='screen'){
   screenSection.value='decisions'
 }else if(target==='screen')screenSection.value='filters'
 navigate(target,section)
}
const hasCustomFilters=computed(()=>Boolean(pendingReason.value || userSort.value || search.value || industry.value || scope.value!=='all' || minScore.value || minAmount.value || minPct.value!==-30 || maxPct.value!==30 || minVolume.value || !excludeST.value))
function resetFilters(){pendingReason.value='';userSort.value=false;sort.value='score';sortDescending.value=true;search.value='';industry.value='';scope.value='all';minScore.value=0;minAmount.value=0;minPct.value=-30;maxPct.value=30;minVolume.value=0;excludeST.value=true}
function preset(){resetFilters();tier.value='all';minScore.value=strategyStyle.value==='trend'?75:65;if(strategyStyle.value==='short'){minAmount.value=phase.value==='pre'?.1:1;minPct.value=1;maxPct.value=7;if(phase.value!=='pre')minVolume.value=1.2}}
let screenRequest
async function load(background=false){
 if(!calendarReady.value)return
 const view=screenView(page.value,strategyStyle.value,screenSection.value)
 screenRequest?.abort()
 if(!view)return
 const seq=++sequence, controller=new AbortController()
 screenRequest=controller
 loading.value=!background || !data.value
 error.value=''
 try{
   const previous=data.value
   const {data:packet}=await axios.get('/api/workbench/screen',{
     params:{day:day.value,phase:phase.value,mode:'short',view,since_rows:previous?.rows_version || undefined},
     timeout:15000,signal:controller.signal
   })
   if(seq!==sequence || controller.signal.aborted)return
   data.value=unpackScreen(packet,previous)
   if(!background)screenPager.reset()
   if(view==='table' && selected.value && !selected.value.trendRecord && packet.rows){
     const row=data.value.rows.find(item=>item.code===selected.value.code)
     if(row)loadStockEvidence(row.code)
   }
 }catch{
   if(seq===sequence && !controller.signal.aborted)error.value='行情读取失败，可重新读取。'
 }finally{
   if(screenRequest===controller){screenRequest=null;loading.value=false}
 }
}
async function loadPlans(){if(!calendarReady.value)return;if(page.value!=='plans' && (page.value!=='screen' || strategyStyle.value!=='short' || screenSection.value!=='filters'))return;const seq=++planSeq;try{const r=await axios.get('/api/workbench/plans',{params:{day:day.value,view:page.value==='plans'?'full':'codes'}});if(seq===planSeq)plans.value=r.data.items}catch{if(seq===planSeq)message.value='观察计划读取失败，请重试。'}}
async function reloadAll(){if(!calendarReady.value)return;screenRequest?.abort();++sequence;++planSeq;plans.value=[];loading.value=false;selected.value=null;data.value=null;resetFilters();reviewNote.value=localStorage.getItem('guanmai-review-'+day.value)||'';await Promise.all([load(),loadPlans()])}
function setStyle(value){
 if(strategyStyle.value===value)return
 strategyStyle.value=value
 if(page.value==='strategy'){studyPanel.value='';updateRoute()}
 phase.value=value==='trend'||readOnly.value?'review':'live'
}
async function setPhase(v){if(v===phase.value)return;data.value=null;phase.value=v;selected.value=null;resetFilters()}
function rememberJob(value){try{if(value===undefined)return localStorage.getItem('guanmai-active-job');if(value===null)localStorage.removeItem('guanmai-active-job');else localStorage.setItem('guanmai-active-job',value)}catch{return null}}
async function collect(stage,codes=[]){if(readOnly.value||busy.value)return;busy.value=true;message.value='';try{const r=await axios.post('/api/workbench/collect',{day:today.value,stage,codes});if(!r.data.ok){message.value=r.data.message;if(!r.data.job_id){busy.value=false;return}}rememberJob(r.data.job_id);if(!readOnly.value)poll(r.data.job_id)}catch{busy.value=false;message.value='无法启动采集，请检查日期、所选股票与服务状态。'}}
async function poll(id){if(disposed||readOnly.value)return;try{const r=await axios.get('/api/workbench/jobs/'+id);if(disposed||readOnly.value)return;job.value=r.data;if(r.data.status==='running'){timer=setTimeout(()=>poll(id),1600);return}busy.value=false;rememberJob(null);const failures=r.data.results.filter(x=>!['ready','local'].includes(x.status));message.value=failures.length?`采集结束：${failures.length}项为空或失败，请在数据与证据页核对。`:'本批数据已更新。';await Promise.all([load(),loadPlans()]);if(selected.value)chartRevision.value++}catch{busy.value=false;message.value='任务状态暂时不可读，采集可能仍在后台执行。'}}
const chartView=ref('latest')
async function openLedgerStock(r){
 if(r.day&&r.day!==day.value){mode.value='review';day.value=r.day;phase.value='review';updateRoute(true);await nextTick()}
 await openResearchStock(r,r.order)
}
async function openTrendStock(r){await openStock({...r,pct_chg:null,trendRecord:true,freshness:{label:'前复权日线结构'},source_at:r.signal_date,quote_api:r.source,factors:r.factors||[],risks:[r.reason],tags:[]})}
function openResearchStock(stock, order=null){
 const code=typeof stock==='string'?stock:stock?.code
 if(!/^\d{6}$/.test(code))return
 const name=stock?.name || order?.name
 const target=typeof stock?.day==='string' && /^\d{4}-\d{2}-\d{2}$/.test(stock.day) ? stock.day : day.value
 const row=target===day.value && data.value?.date===target && data.value.rows?.find(item=>item.code===code)
 return openStock(row || {code,name:name || code,score:null,price:null,pct_chg:null,
   freshness:{label:'待核验'},factors:[],risks:[],trend:{},tags:[]},order,target,stock?.onClose)
}
const stockDialog=ref(null)
const stockDay=computed(()=>selected.value?.archiveDay || day.value)
let focusOrigin=null,returnToSector=null
async function openStock(row,order=null,target=day.value,onClose=null){
 if(!/^\d{6}$/.test(row?.code))return
 if(!selected.value)focusOrigin=document.activeElement
 selectedTrade.value=order?.code===row.code?order:null
 returnToSector=typeof onClose==='function'?onClose:null
 evidenceRequest?.abort()
 selected.value=target===day.value?row:{...row,archiveDay:target}
 planNote.value=''
 if(target===day.value && !row.trendRecord && (data.value?.columns || (['review','data'].includes(page.value) && data.value)))loadStockEvidence(row.code)
 await nextTick()
 if(selected.value?.code!==row.code)return
 stockDialog.value?.focus({preventScroll:true})
 if(stockDialog.value)stockDialog.value.scrollTop=0
 if(!row.name || row.name===row.code){
   const dayAtOpen=stockDay.value
   try{
     const {data:result}=await axios.get('/api/workbench/quote-search',{params:{day:dayAtOpen,q:row.code},timeout:4000})
     const match=result.items.find(item=>item.code===row.code)
     if(match && dayAtOpen===stockDay.value && selected.value?.code===row.code)
       selected.value={...selected.value,name:match.name}
   }catch{/* A name lookup should never hold up the chart. */}
 }
}
let evidenceRequest
async function loadStockEvidence(code){
 evidenceRequest?.abort()
 const controller=new AbortController()
 evidenceRequest=controller
 const target=day.value
 try{
   const {data:result}=await axios.get('/api/workbench/screen',{
     params:{day:target,phase:phase.value,mode:'short',view:'stock',code},
     signal:controller.signal,timeout:10000
   })
   if(result.row && !controller.signal.aborted && target===stockDay.value && selected.value?.code===code)
     selected.value={...selected.value,...result.row}
 }catch{/* The selected chart remains available when scoring evidence is unavailable. */}
 finally{if(evidenceRequest===controller)evidenceRequest=null}
}
function closeStock(){
 evidenceRequest?.abort()
 const restore=returnToSector, origin=focusOrigin
 returnToSector=null;focusOrigin=null;selected.value=null
 nextTick(()=>{if(selected.value)return;if(restore)restore();else if(origin?.isConnected)origin.focus({preventScroll:true})})
}
function keepDialogFocus(event){
 const nodes=[...(stockDialog.value?.querySelectorAll('button:not(:disabled),select:not(:disabled),input:not(:disabled),textarea:not(:disabled),summary,a[href]')||[])].filter(el=>el.getClientRects().length)
 if(!nodes.length)return
 const first=nodes[0], last=nodes.at(-1), active=document.activeElement
 if(event.shiftKey && (active===stockDialog.value || active===first)){event.preventDefault();last.focus()}
 else if(!event.shiftKey && active===last){event.preventDefault();first.focus()}
}
function openLinkedStock(value){
 if(typeof value!=='string' || !/^\d{6}$/.test(value))return
 // A live deep link must follow exchange-calendar resolution. Otherwise a
 // holiday changes the active day and reloadAll immediately closes the drawer.
 if(calendarReady.value)openResearchStock(value)
}
watch(calendarReady,ready=>{
 if(ready && !selected.value)openLinkedStock(new URLSearchParams(location.search).get('stock'))
},{flush:'post'})
watch(()=>selected.value?.code,code=>{if(code)rememberStock(code)})
watch(()=>selected.value?.code||'',code=>{
 const url=new URL(location.href)
 if(code)url.searchParams.set('stock',code);else url.searchParams.delete('stock')
 if(url.href!==location.href)history.replaceState(history.state,'',url)
})
async function savePlan(r,note=''){if(readOnly.value)return;if(r.trendRecord){try{message.value=(await axios.post('/api/workbench/trend-plans',{day:day.value,code:r.code})).data.message;await loadPlans()}catch(e){message.value=e.response?.data?.detail||'保存失败'}return}try{const res=await axios.post('/api/workbench/plans',{day:today.value,code:r.code,mode:'short',phase:phase.value,note});message.value=res.data.message;await loadPlans()}catch{message.value='保存失败，请重新载入当前证据后重试。'}}
function saveReviewNote(){if(readOnly.value)return;try{localStorage.setItem('guanmai-review-'+day.value,reviewNote.value)}catch{message.value='浏览器无法保存笔记，请导出备份。'}}
function exportReview(){const text=`# ${day.value} 复盘摘要\n\n规则版本：${data.value?.rule_version}\n\n涨停 ${data.value?.market.limit_up??'缺失'} / 跌停 ${data.value?.market.limit_down??'缺失'} / 炸板 ${data.value?.market.broken??'缺失'}\n\n## 接口证据\n${(data.value?.health||[]).map(h=>`- ${h.name}：${statusName(h.status)}，${h.rows} 条`).join('\n')}\n\n## 笔记\n${reviewNote.value}\n\n规则排序不代表预测概率。`;const u=URL.createObjectURL(new Blob([text],{type:'text/markdown;charset=utf-8'}));const a=document.createElement('a');a.href=u;a.download=`观脉复盘-${day.value}.md`;a.click();setTimeout(()=>URL.revokeObjectURL(u),1000)}

// Live default display date: once the exchange calendar is known, a non-trading natural
// day (weekend/holiday) rolls down to the latest trading day, while a trading day stays as-is.
function resolveLiveDay(){
 if(session.value && session.value.state!=='open' && session.value.display_date)return session.value.display_date
 return tradingDay()
}
let sessionRequest
async function refreshSession(){
 if((readOnly.value&&manualDay.value)||session.value?.today===today.value||sessionRequest)return
 const controller=new AbortController()
 sessionRequest=controller
 try{
   const result=await axios.get(readOnly.value?'/api/review/trading-calendar':'/api/workbench/session',{signal:controller.signal,timeout:5000})
   if(!controller.signal.aborted && result.data.today===today.value){
     session.value=result.data
     sessionError.value=false
     if(!manualDay.value && result.data.state!=='open' && result.data.display_date && day.value===result.data.today)day.value=result.data.display_date
     if(readOnly.value)updateRoute()
   }
 }catch{if(!controller.signal.aborted)sessionError.value=true}
 finally{if(sessionRequest===controller)sessionRequest=null}
}
const compactAccount=computed(()=>!['execution','portfolio','system'].includes(page.value))
let accountRequest
function clearAccount(){
 accountRequest?.controller.abort()
 accountRequest=null
 accountLoading.value=false
 accountReadError.value=''
 account.value=null
}
function refreshAccount(){
 if(!calendarReady.value)return
 if(accountRequest)return accountRequest.promise
 const selectedDay=day.value,selectedMode=mode.value
 const controller=new AbortController()
 accountLoading.value=true
 const promise=axios.get('/api/workbench/simulation-account',{
   params:{day:selectedDay,compact:compactAccount.value,active:selectedMode==='live'},signal:controller.signal,timeout:18000
 }).then(({data:result})=>{
   if(!controller.signal.aborted && selectedDay===day.value && selectedMode===mode.value){
     account.value=result
     accountReadError.value=''
   }
 }).catch(()=>{
   if(!controller.signal.aborted)accountReadError.value='本地账户快照读取失败'
 }).finally(()=>{
   if(accountRequest?.controller===controller){accountRequest=null;accountLoading.value=false}
 })
 accountRequest={controller,promise}
 return promise
}
const refreshMood=moodFeed.refresh
const chartOverlay=ref(null)
function toggleChartOverlay(item){chartOverlay.value=toggledOverlay(chartOverlay.value,item)}
provide('workbenchContext',{disclosure,studyPanel,setStudyPanel,attributionPrefs,readOnly,day,clockTick,marketFeed,account,accountLoading,accountReadError,mood,moodFeed,isTradeDay,session,sessionError,refreshSession,autoRefresh,refreshAccount,refreshMood,calendarReady,chartOverlay,toggleChartOverlay})
function headerRefresh(){return Promise.all([refreshAccount(),refreshMood(),refreshSession()])}
function stopTimers(){clearInterval(autoTimer);clearInterval(clockTimer)}
function startTimers(){
 stopTimers();if(readOnly.value)return
 clockTick.value=Date.now()
 clockTimer=setInterval(()=>{clockTick.value=Date.now();const date=tradingDay(clockTick.value);if(today.value!==date){today.value=date;session.value=null;if(!manualDay.value){day.value=date;updateRoute()}}},1000)
 autoTimer=setInterval(()=>{if(!autoRefresh.value||document.hidden)return;headerRefresh();refreshMinuteWatch();if(!busy.value&&!loading.value){load(true);loadPlans()}},30000)
}
watch([mode,day,compactAccount,calendarReady],([m,d,,ready],[previousMode,previousDay,,wasReady])=>{
 clearAccount()
 if(m===previousMode && d===previousDay){
   refreshAccount()
   if(ready && !wasReady)refreshMood()
   return
 }
 moodFeed.clear();selected.value=null;returnToSector=null;focusOrigin=null
 clearTimeout(timer);busy.value=false;message.value='';startTimers();headerRefresh()
 if(!readOnly.value){const id=rememberJob();if(id){busy.value=true;poll(id)}}
})
// A weekend calendar response changes both readiness and the selected day in
// one Vue flush. Fetch the resolved date only once.
watch([page,day,mode,phase,strategyStyle,calendarReady],()=>{reloadAll();refreshMinuteWatch()})
watch(screenSection,()=>{
 if(page.value==='screen'){
   load()
   if(screenSection.value==='filters')loadPlans()
 }
})
onMounted(()=>{const linked=new URLSearchParams(location.search).get('stock');updateRoute();window.addEventListener('popstate',restoreRoute);startTimers();headerRefresh();reloadAll();refreshMinuteWatch();openLinkedStock(linked)
 if(!readOnly.value){const id=rememberJob();if(id){busy.value=true;poll(id)}}
})
onUnmounted(()=>{disposed=true;screenRequest?.abort();evidenceRequest?.abort();watchRequest?.abort();sessionRequest?.abort();moodFeed.clear();clearTimeout(timer);stopTimers();clearAccount();window.removeEventListener('popstate',restoreRoute)})
</script>

<style scoped>
.context-workbench .wb-tabs.diary-nav{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:4px}
.context-workbench .wb-tabs.diary-nav button{min-height:40px;padding:6px 4px;line-height:1.4}
.context-workbench .wb-tabs.diary-nav button[aria-pressed=true]{background:var(--violet-soft);border-color:var(--violet);color:var(--violet);border-radius:7px 7px 0 0;font-weight:650}
@media(max-width:430px){
 .context-workbench .wb-tabs.diary-nav{gap:1px}
 .context-workbench .wb-tabs.diary-nav button{padding-inline:0;font-size:12px}
}
.stock-chart-head{display:flex;align-items:center;justify-content:space-between;gap:12px;padding-bottom:8px}
.stock-chart-head small{font-size:12px;font-variant-numeric:tabular-nums;color:var(--text-2)}
.stock-chart-head h2{margin:2px 0 0;font-size:22px;line-height:1.25;color:var(--text)}
/* 抽屉：分时/K线 在左，五档盘口贴图右侧；窄屏再堆叠。 */
.wb-drawer{width:min(1200px,100%)}
.stock-drawer-grid{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:14px;align-items:start;margin-top:6px}
.stock-side{position:sticky;top:0;display:grid;gap:12px;align-content:start}
.stock-drawer-grid>.five-level-panel{position:sticky;top:0}
@media(max-width:1000px){.stock-drawer-grid{grid-template-columns:1fr}}
.wb-drawer:focus{outline:none}
/* The open modal owns pointer events, including over the sticky feed alert. */
.wb-drawer-backdrop{z-index:80}

.feed-warning{position:sticky;top:0;z-index:54;display:flex;align-items:center;flex-wrap:wrap;gap:4px 12px;padding:4px 12px;min-height:40px;border:1px solid var(--warn);border-radius:8px;background:var(--surface-2);box-shadow:inset 3px 0 var(--warn);color:var(--warn);font-variant-numeric:tabular-nums}
.feed-warning i{width:8px;height:8px;border-radius:50%;background:var(--warn)}
.feed-warning button{min-height:32px;color:inherit;border:1px solid currentColor;border-radius:6px;background:var(--warn-soft);padding:2px 10px}
.feed-warning + .context-bar{position:relative;top:auto}
@media(max-width:700px){.context-workbench:has(.feed-warning) .wb-sidebar{position:relative}}

.minute-watch-signals{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
.minute-watch-signals button{background:var(--surface-2);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:4px 8px}
.minute-watch-badge{font-size:12px;border-radius:6px;padding:2px 6px}
.minute-watch-badge.pre{color:var(--warn);background:var(--warn-soft)}
.minute-watch-badge.confirmed{color:var(--down);background:var(--down-soft)}
</style>
