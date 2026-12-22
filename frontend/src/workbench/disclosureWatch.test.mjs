import test from 'node:test'
import assert from 'node:assert/strict'
import {readDisclosure,disclosureReader,visibleGroups,visibleRows} from './disclosureWatch.js'
import {tradingDay} from './contextMode.js'
const day='2026-12-22', asof=day+'T10:00:00+08:00', now=Date.parse(asof)
const risk={code:'603360',name:'百傲化学',reason:'其他风险警示',received_at:asof,
  first_available_at:'2026-12-21T22:00:34+08:00',available_at:asof}
const sample={day,asof,status:'ready',items:[risk]}
const parse=overrides=>readDisclosure({...sample,...overrides},day,now)

test('only current Shanghai day, published receipts and available evidence can trigger a warning',()=>{
  assert.equal(parse({day:'2026-12-21'}).status,'missing')
  assert.equal(readDisclosure(sample,day,Date.parse('2026-12-22T16:00:00Z')).status,'off')
  assert.equal(readDisclosure(sample,day,now-1).status,'missing')
  for(const field of ['received_at','available_at','first_available_at','published_at']){
    const row={...risk,[field]:day+'T10:01:00+08:00'}
    assert.equal(parse({items:[row]}).byCode.size,0)
  }
  assert.equal(parse({items:[{...risk,received_at:null}]}).byCode.size,0)
  assert.equal(parse({status:'missing'}).byCode.size,0)
  assert.equal(parse({status:'partial'}).byCode.get(risk.code).received,'10:00:00')
  assert.equal(parse({}).byCode.get(risk.code).first,'12-21 22:00:34')
  assert.equal(parse({items:[]}).byCode.size,0)
})

test('a stale warning list is partial and retains known warnings',()=>{
  assert.equal(readDisclosure(sample,day,now+300000).status,'ready')
  const old=readDisclosure(sample,day,now+300001)
  assert.equal(old.status,'partial')
  assert.ok(old.stale && old.byCode.has(risk.code))
})

test('isolate in presentation only, including incomplete data, without changing original rows',()=>{
  const rows=Object.freeze([Object.freeze({code:'603360'}), Object.freeze({code:'000001'})])
  const groups=Object.freeze({all:rows,focus:rows,pending:rows,incomplete:rows,qualified:rows,excluded:rows})
  for(const status of ['ready','partial']){
    const warnings=parse({status})
    const filtered=visibleGroups(groups,warnings)
    assert.equal(filtered.all,rows)
    for(const key of ['focus','pending','qualified','incomplete','excluded'])
      assert.deepEqual(filtered[key],[rows[1]])
    assert.deepEqual(visibleRows(rows,warnings),[rows[1]])
    assert.equal(groups.incomplete.length,2)
  }
  assert.equal(visibleGroups(groups,parse({status:'missing'})),groups)
})

test('one no-store static fetch for concurrent consumers and a cache hit',async()=>{
  let calls=0
  const today=tradingDay()
  const read=disclosureReader(async(url,options)=>{
    calls++
    assert.equal(url,'/assets/disclosure-watch.json')
    assert.equal(options.cache,'no-store')
    return {ok:true,json:async()=>({...sample,day:today,asof:new Date().toISOString(),items:[]})}
  })
  const [a,b]=await Promise.all([read(today),read(today)])
  assert.equal(a.status,'ready')
  assert.equal(a,b)
  assert.equal(a,await read(today))
  assert.equal(calls,1)
})

test('timeout degrades to unverified status without blocking the workbench',async()=>{
  const read=disclosureReader((url,{signal})=>new Promise((resolve,reject)=>{
    signal.addEventListener('abort',()=>reject(new Error('timeout')))
  }),5)
  assert.equal((await read(tradingDay())).status,'missing')
})
