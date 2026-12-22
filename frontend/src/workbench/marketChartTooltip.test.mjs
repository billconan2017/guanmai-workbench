import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'

// Regression for cross-date tooltip overlap when zooming/panning the daily chart.
//
// Root cause (echarts 5.6): MarketChart.draw() uses setOption(..., notMerge=true),
// which recreates the model (replaceAll -> brandNew -> __requireNewView) and thus
// a NEW TooltipView on every redraw. TooltipView.dispose() does NOT clear the
// pending _keepShow timeout (_refreshUpdateTimeout). That callback only checks
// api.isDisposed() (the api is shared, never disposed), so the OLD view replays
// manuallyShowTip with its stale _lastX/_lastY/_lastDataByCoordSys and re-adds a
// ZRText for the OLD date into the same zrender — stacking stale tooltips on top
// of the new one. Reproduced in-browser: 8 tooltips / 3 distinct dates after
// wheel-zoom + drag-pan; with the fix: at most 1.
//
// The contract: draw() must invalidate the old view's replay coordinates BEFORE
// setOption, via hideTip (manuallyHideTip nulls _lastX/_lastY/_lastDataByCoordSys,
// making any pending keepShow callback a no-op). A source-level assertion is used
// because the bug lives in echarts' timer lifecycle, which cannot run under
// node:test (env.node short-circuits TooltipView.render).
const src=readFileSync(new URL('./MarketChart.vue',import.meta.url),'utf8')

test('draw() hides the tooltip before the notMerge setOption rebuild',()=>{
 const draw=src.slice(src.indexOf('function draw(){'))
 assert.ok(draw.length>0,'draw() must exist')
 const hideAt=draw.indexOf('hide()')
 const setOptionAt=draw.indexOf('chart.setOption(')
 assert.ok(hideAt>=0,'draw() must call hide() to invalidate stale tooltip replay')
 assert.ok(setOptionAt>hideAt,'hide() must run BEFORE chart.setOption so the old TooltipView cannot revive its tooltip')
})

test('hide() dispatches hideTip and axisPointer leave',()=>{
 const hide=src.slice(src.indexOf('function hide(){'),src.indexOf('function outside('))
 assert.match(hide,/type:'hideTip'/,'hideTip -> manuallyHideTip clears _lastX/_lastY/_lastDataByCoordSys')
 assert.match(hide,/type:'updateAxisPointer',currTrigger:'leave'/,'cross axisPointer labels must be cleared too')
})

test('datazoom redraw goes through draw() so the guard covers wheel/drag/slider',()=>{
 assert.match(src,/chart\.on\('datazoom'[^]*?draw\(\)/,'datazoom handler must redraw via draw()')
})

test('分时主线只有一条：柚子叠加已删，指数/板块叠加保留',()=>{
 assert.doesNotMatch(src,/youziPts|youziOn|youziMinute|柚子分时|yuzi-overlay/,'MarketChart 不得再直拉柚子画第二条叠加线')
 assert.doesNotMatch(src,/\/youzi/,'MarketChart 不得再请求柚子端点')
 assert.match(src,/useChartOverlay/,'指数/板块叠加（本地聚合）保留')
 assert.match(src,/minuteTip/,'tooltip 仍走分腿来源标注')
})
