import assert from 'node:assert/strict'
import test from 'node:test'
import {navGroups,historyPages,navigation,routeContext,tradingDay} from './contextMode.js'

const today='2026-12-09'
test('navigation keeps the remaining live and review workspaces',()=>{
 const keys=navigation.map(i=>i.key)
 assert.equal(new Set(keys).size,22)
 for(const key of ['diary','overview','screen','strategy','replay','execution','research','plans','review','data','system','auction','mood','capital','dragon','sector','monitor','industry','pool','fundflow','news','wire'])assert.ok(keys.includes(key))
})
test('live news opens today and review keeps the archive date',()=>{
 assert.deepEqual(routeContext('?page=wire&day=2026-12-07',today),{page:'wire',mode:'live',day:today})
 assert.deepEqual(routeContext('?page=wire&mode=review&day=2026-12-07',today),{page:'news',mode:'review',day:'2026-12-07'})
 assert.equal(navGroups.find(group=>group.items.some(item=>item.key==='wire')).mode,'live')
})
test('retired risk bookmarks open the report on the original review date',()=>{
 assert.ok(!navigation.some(n=>n.key==='risk'))
 for(const prefix of ['','mode=review&','mode=live&']){
  assert.deepEqual(routeContext('?'+prefix+'page=risk&day=2026-12-07',today),
   {page:'review',mode:'review',day:'2026-12-07'})
 }
})
test('diary opens first in post-market and preserves old mood links with their dates',()=>{
 assert.equal(navGroups.find(g=>g.name==='盘后').items[0].key,'diary')
 assert.deepEqual(routeContext('?page=mood&panel=diary&mode=review&day=2026-12-07',today),
  {page:'diary',mode:'review',day:'2026-12-07'})
 assert.equal(routeContext('?page=mood&panel=broken',today).page,'mood')
})
test('live routes lock the date and a historical page enters review',()=>{
 assert.deepEqual(routeContext('?mode=live&page=screen&day=2026-12-07',today),{mode:'live',page:'screen',day:today})
 for(const key of historyPages)assert.equal(routeContext('?mode=live&page='+key,today).mode,'review')
})
test('review date survives a reload and dates are checked in Shanghai',()=>{
 assert.equal(routeContext('?mode=review&day=2026-12-07',today).day,'2026-12-07')
 for(const d of ['2026-11-31','2026-12-10','x'])assert.equal(routeContext('?mode=review&day='+d,today).day,today)
 assert.equal(tradingDay(new Date('2026-12-08T16:00:00Z')),today)
})

test('intraday panels preserve the selected context; only historical replay forces review',()=>{
 assert.deepEqual([...historyPages],['replay'])
 for(const page of ['dragon','capital','sector','auction','mood','monitor','industry','pool','fundflow']){
  assert.deepEqual(routeContext('?page='+page,today),{mode:'live',page,day:today})
  assert.deepEqual(routeContext('?page='+page+'&mode=review&day=2026-12-07',today),{mode:'review',page,day:'2026-12-07'})
 }
 // 盘后/资料里非盘中共用的页面属于复盘面，直接进复盘。
 for(const page of ['review','diary','news']){
  assert.deepEqual(routeContext('?page='+page,today),{mode:'review',page,day:today})
  assert.deepEqual(routeContext('?page='+page+'&mode=review&day=2026-12-07',today),{mode:'review',page,day:'2026-12-07'})
 }
})
