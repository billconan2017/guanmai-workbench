import test from 'node:test'
import assert from 'node:assert/strict'
import {percentageLabel,priceScale,zoomWindow} from './chartScale.js'
test('percentage coordinates are relative to a known base, missing is not zero',()=>{
 assert.equal(percentageLabel(11,10),'+10.00%')
 assert.equal(percentageLabel(9,10),'-10.00%')
 assert.equal(percentageLabel(10,10),'0.00%')
 assert.equal(percentageLabel(10,null),'—')
})
test('intraday axes share symmetric price ticks and flat sessions remain drawable',()=>{
 const s=priceScale([10,11],10,true)
 assert.ok(Math.abs((s.min+s.max)/2-10)<1e-10)
 assert.equal(percentageLabel(s.min+2*s.interval,10),'0.00%')
 const flat=priceScale([10,10],10,true)
 assert.ok(flat.min<10&&flat.max>10)
})
test('zoom "+" narrows the window on long histories; the floor is candle-count based',()=>{
 // 2026-12-11 audit: 8438-bar history, default last-60 window (~0.70%).
 // The old fixed 2% floor made the first "+" WIDEN the view (0.70% -> 2%)
 // and clamped every later press to a no-op.
 const n=8438,start=100*(n-60)/(n-1),end=100
 const w0=end-start
 const z1=zoomWindow(start,end,0.6,n)
 assert.ok(z1.end-z1.start<w0,'first "+" must zoom IN, not out')
 const z2=zoomWindow(z1.start,z1.end,0.6,n)
 assert.ok(z2.end-z2.start<z1.end-z1.start,'second "+" keeps zooming in')
 // "-" widens back out and stays inside [0,100].
 const back=zoomWindow(z2.start,z2.end,1.6,n)
 assert.ok(back.end-back.start>z2.end-z2.start)
 assert.ok(back.start>=0&&back.end<=100)
})
test('zoom floor keeps at least ~5 candles visible and never exceeds full history',()=>{
 const n=8438
 let w=zoomWindow(99,100,0.6,n)
 for(let i=0;i<20;i++)w=zoomWindow(w.start,w.end,0.6,n)
 const visible=(w.end-w.start)/100*(n-1)+1
 assert.ok(visible>=4.5&&visible<=6,`floor should hold ~5 candles, got ${visible}`)
 const full=zoomWindow(40,60,1.6,10)
 assert.ok(full.end-full.start<=100)
 const tiny=zoomWindow(0,100,0.6,1)
 assert.deepEqual(tiny,{start:0,end:100})
})
import {defaultWindow,axisLabel} from './chartScale.js'
test('multi-day windows fit whole: 5m 240, 1h 440, 4h 110; longer tails keep the cap',()=>{
 assert.deepEqual(defaultWindow('1h',40),{start:0,end:100})
 assert.deepEqual(defaultWindow('4h',10),{start:0,end:100})
 assert.deepEqual(defaultWindow('1h',120),{start:0,end:100})
 assert.deepEqual(defaultWindow('4h',30),{start:0,end:100})
 assert.deepEqual(defaultWindow('1h',440),{start:0,end:100})
 assert.deepEqual(defaultWindow('4h',110),{start:0,end:100})
 assert.deepEqual(defaultWindow('5m',48),{start:0,end:100})
 assert.deepEqual(defaultWindow('5m',240),{start:0,end:100})
 const w=defaultWindow('1h',600)
 assert.ok(w.start>0 && w.end===100)
 const w4=defaultWindow('4h',150)
 assert.ok(w4.start>0 && w4.end===100)
 assert.ok(defaultWindow('5m',300).start>0)
 assert.deepEqual(defaultWindow('trend',241),{start:0,end:100})
})
test('hour axis labels keep the date so adjacent sessions stay distinguishable',()=>{
 assert.equal(axisLabel('1h','2026-12-08 10:30:00'),'12-08 10:30')
 assert.equal(axisLabel('4h','2026-12-08 15:00:00'),'12-08 15:00')
 assert.equal(axisLabel('five','2026-12-08 10:30'),'12-08')
 assert.equal(axisLabel('month','2026-12-08'),'2026-12')
 assert.equal(axisLabel('year','2026-12-08'),'2026')
})
