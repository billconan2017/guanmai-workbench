import test from 'node:test'
import assert from 'node:assert/strict'
import {barEnd,chartFills} from './tradeMarkers.js'
test('execution maps to its completed interval, with no lunch or next-session rounding',()=>{
 for(const [t,end] of [['10:11:45','10:15'],['09:30:00','09:35'],['09:45:00','09:45'],['11:30:00','11:30'],['11:30:01',null],['13:00:01','13:05'],['15:00:00','15:00']])assert.equal(barEnd(t),end)
})
test('historical chart respects cutoff and never mixes stocks, sessions or research signals',()=>{
 const b={code:'000530',at:'2026-11-27T10:11:45+08:00',price:16.27,shares:1200,side:'buy'}
 const orders=[b,{...b,at:'2026-12-01T09:37:16+08:00',side:'sell'},{...b,code:'600814'},{...b,side:'signal'}]
 assert.deepEqual(chartFills(orders,b.code,'2026-11-27',true).map(o=>o.axis),['10:15'])
 assert.deepEqual(chartFills(orders,b.code,'',false,'2026-12-01').map(o=>o.axis),['2026-11-27'])
 assert.equal(chartFills(orders,b.code,'',false).length,2)
})

test('adds and reductions retain their action and fill price in the chart label',()=>{
 const order={code:'600000',at:'2026-12-04T10:03:00+08:00',price:12.3,shares:100}
 for(const [side,action,label] of [['buy','add','补仓'],['sell','reduce','减仓'],['sell',undefined,'卖出']]){
   const [marker]=chartFills([{...order,side,action}],order.code,'2026-12-04',true)
   assert.equal(marker.text,label+' 2026-12-04 10:03:00 · 12.30元 × 100股')
 }
})
