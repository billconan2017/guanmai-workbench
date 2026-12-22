import test from 'node:test'
import assert from 'node:assert/strict'
import {holdingRhythm} from './holdingRhythm.js'

const fri='2026-12-04',mon='2026-12-07',tue='2026-12-08',wed='2026-12-09'
function fill(day,time,delta,before=0) {
  return {at:day+'T'+time+'+08:00',order_id:day+'-'+time,ledger_matched:true,
    side:delta>0?'buy':'sell',shares:Math.abs(delta),shares_before:before,shares_after:before+delta}
}
function pos(code,id,...fills){return {position_id:id,code,name:'样本'+id,shares:fills.at(-1).shares_after,fills}}
function report(positions,...samples) {
  const series=samples.map(([day,net,fills])=>({day,net,fills,as_of:day+'T15:00:00+08:00',difference:0}))
  const fills=series.reduce((n,r)=>n+r.fills,0)
  return {day:series.at(-1).day,series,positions,total:{fills},ledger:{consistent:true,matched:fills}}
}

test('carry, partial sale, unchanged day and exit come from the historical fills',()=>{
  const p=pos('000001',1,fill(fri,'10:12:40',400),fill(mon,'13:06:00',-200,400),fill(wed,'09:30:00',-200,200))
  const r=report([p],[fri,100,1],[mon,10,1],[tue,20,0],[wed,-20,1])
  const before=JSON.stringify(r)
  const book=holdingRhythm(r,'day')
  assert.deepEqual(book.rows.map(d=>[d.held,d.ending,d.peak,d.net]),[[1,0,1,-20],[1,1,1,20],[1,1,1,10],[1,1,1,100]])
  assert.equal(book.rows[1].stocks[0].opening,200)
  const [thisWeek,lastWeek]=holdingRhythm(r).rows
  assert.deepEqual(thisWeek.days,[mon,tue,wed])
  assert.deepEqual(thisWeek.stocks[0],{code:'000001',name:'样本1',day:wed,opening:400,buys:0,sells:400,days:3,shares:0})
  assert.equal(thisWeek.net,10)
  assert.equal(lastWeek.stocks[0].shares,400)
  assert.equal(JSON.stringify(r),before)
})

test('add, exit, rebuy and other positions under one code count as one stock',()=>{
  const a=pos('000001',1,fill(fri,'09:32:10',100),fill(mon,'10:00:00',100,100),fill(tue,'11:00:00',-200,200))
  const b=pos('000001',2,fill(tue,'14:00:00',300))
  const r=report([b,a],[fri,4,1],[mon,-1,1],[tue,0,2])
  const [week]=holdingRhythm(r).rows
  assert.deepEqual([week.held,week.ending,week.peak],[1,1,1])
  assert.equal(week.stocks[0].buys,400)
  assert.equal(week.stocks[0].shares,300)
})

test('same-millisecond close and reopen follow real microsecond order, not array order',()=>{
  const a=pos('000002',1,fill(fri,'11:00:00',200),fill(mon,'11:00:00.000010',-200,200))
  const b=pos('000003',2,fill(mon,'11:00:00.000020',500))
  const r=report([b,a],[fri,0,1],[mon,1,2])
  const [week]=holdingRhythm(r).rows
  assert.deepEqual([week.held,week.ending,week.peak],[2,1,1])
  b.fills[0].at=a.fills[1].at
  const [tied]=holdingRhythm(r).rows
  assert.equal(tied.peak,null)
  assert.equal(tied.ending,1)
  assert.match(tied.issues[0],/顺序/)
})

test('same-symbol parallel sleeves do not inflate peak or ending counts',()=>{
  const a=pos('000001',1,fill(mon,'09:31:00',100))
  const b=pos('000001',2,fill(mon,'10:00:00',200))
  const [row]=holdingRhythm(report([b,a],[mon,0,2])).rows
  assert.deepEqual([row.held,row.peak,row.ending,row.stocks[0].shares],[1,1,1,300])
})

test('no invented trade days, holiday gaps and calendar-year boundary use the same Monday',()=>{
  const data=report([],['2025-12-29',.1,0],['2025-12-31',.2,0],['2026-01-02',-.01,0])
  const {days,rows}=holdingRhythm(data)
  assert.equal(days,3)
  assert.equal(rows.length,1)
  assert.equal(rows[0].net,.29)
  assert.equal(rows[0].key,'2025-12-29')
  assert.equal(rows[0].peak,0)
})

test('unknown net, missing fills and inconsistent position never silently become cash-only',()=>{
  const a=pos('000001',1,fill(mon,'10:00:00',-100,100))
  const b=holdingRhythm(report([a],[mon,null,1],[tue,10,0]),'day')
  assert.equal(b.rows[1].net,null)
  assert.equal(b.rows[1].ending,null)
  assert.equal(b.rows[0].held,null)
  assert.ok(b.rows[1].issues.length)
  const c=holdingRhythm(report([],[mon,0,1])).rows[0]
  assert.equal(c.held,null)
  assert.ok(c.issues.length)
})

test('ledger mismatch, nonzero settlement difference and market-value mismatch stay visible',()=>{
  const a=pos('000001',1,fill(mon,'10:00:00',200))
  const r=report([a],[mon,1,1])
  r.ledger.consistent=false
  r.series[0].difference=-10
  r.series[0].market_value=0
  const b=holdingRhythm(r)
  assert.ok(b.notices.length)
  assert.equal(b.rows[0].net,null)
  assert.equal(b.rows[0].held,null)
  assert.equal(b.rows[0].ending,null)
})

test('fills past daily cutoff and duplicate order IDs are excluded and flagged',()=>{
  const first=fill(mon,'10:00:00',100)
  const a=pos('000001',1,first,first,fill(mon,'15:01:00',100,100))
  const b=holdingRhythm(report([a],[mon,0,3]))
  assert.equal(b.fills,1)
  assert.ok(b.notices.length)
  assert.equal(b.rows[0].held,null)
  assert.equal(b.rows[0].stocks[0].buys,100)
})
