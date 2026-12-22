import test from 'node:test'
import assert from 'node:assert/strict'
import {intervalMetrics} from './derived.js'
const rows=[{t:'2026-09-18 09:35:00',o:10,h:12,l:9,c:11},{t:'2026-09-18 09:40:00',o:11,h:13,l:10,c:12}]
test('uses sorted same-session bars and gives checkable formulas',()=>{
 const r=intervalMetrics([...rows].reverse(),10)
 const v=r.values.map(x=>x.value)
 assert.ok(Math.abs(v[0]-20)<1e-9);assert.ok(Math.abs(v[1]-20)<1e-9)
 assert.equal(v[2],40);assert.equal(v[3],75);assert.equal(r.start,rows[0].t)
})
test('missing prior and flat ranges remain unknown instead of zero',()=>{
 const r=intervalMetrics([{t:rows[0].t,o:10,h:10,l:10,c:10}],null)
 assert.equal(r.values[0].value,null);assert.equal(r.values[2].value,null);assert.equal(r.values[3].value,null)
 assert.equal(r.values[1].value,0)
})
test('does not mix dates or accept corrupt OHLC',()=>{
 assert.equal(intervalMetrics([...rows,{...rows[0],t:'2026-09-17 09:35:00'}],10),null)
 assert.equal(intervalMetrics([{...rows[0],h:8}],10),null)
 assert.equal(intervalMetrics([],10),null)
})
