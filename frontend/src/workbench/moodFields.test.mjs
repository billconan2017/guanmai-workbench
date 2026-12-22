import test from 'node:test'
import assert from 'node:assert/strict'
import {effectScope, nextTick, ref} from 'vue'
import {metrics} from './marketPanelModel.js'
import {moodMetricRows, resolveMoodFields} from './moodFields.js'
import {useMoodFields} from './useMoodFields.js'

const day = '2026-12-10', at = day+'T09:30:35+08:00'
const codes = (...codes)=>codes.map(code=>({code,limit_height:1}))
test('live local catch-up requests only missing panels, shares reads and stops once ready',async()=>{
  const selected=ref(day),mode=ref('live'),page=ref('overview'),scope=effectScope(),log=[]
  const fake=async path=>{log.push(path.split('/').pop());return {data:report}}
  const feed=scope.run(()=>useMoodFields(selected,mode,page,fake,ref(true)))
  feed.snapshot.value={...partial,source_availability:{stockpool_limit_up:{present:true},stockpool_broken_board:{present:true}}}
  feed.refreshMissing();feed.refreshMissing()
  await new Promise(resolve=>setImmediate(resolve))
  assert.equal(feed.fields.value.sample.value,5000)
  feed.refreshMissing()
  mode.value='review';feed.mood.value=null;feed.refreshMissing()
  await new Promise(resolve=>setImmediate(resolve))
  assert.deepEqual(log,['market-mood'])
  scope.stop()
})
const report = {day,up:3928,down:792,sample:5000,seal_rate:100,limit_up:8,broken:null,sources:[
  {api:'market_snapshot_all',status:'ready',fetched_at:day+'T09:32:31+08:00'},
  {api:'stockpool_limit_up',status:'ready',fetched_at:at}
]}
const partial = {day,status:'partial',updated_at:at,
  limit_up:codes('000001','000002','000003','000004','000005','000006','000007','000008'),
  broken:[],strong:[],gaps:['stockpool_broken_board：无当日核验','stockpool_strong：无当日核验','anomaly_emotion_cycle：无当日核验'],
  source_availability:{stockpool_limit_up:{present:true},stockpool_broken_board:{present:false}}
}

test('09:30 partial preserves verified breadth and limit count without manufacturing a seal rate',()=>{
  const fields = resolveMoodFields(day,report,partial)
  assert.deepEqual([fields.up.value,fields.down.value,fields.limit.value,fields.broken.value,fields.seal],[3928,792,8,null,null])
  assert.equal(fields.stamp,at)
  assert.equal(fields.gaps.length,3)
})

test('single overlapping broken stock is counted in denominator; pool duplicates are removed',()=>{
  const fields=resolveMoodFields(day,report,{...partial,broken:codes('000001','000001'),source_availability:{
    stockpool_limit_up:{present:true},stockpool_broken_board:{present:true}
  }})
  assert.equal(fields.seal,88.9)
})

test('explicitly verified zero is different from absent or malformed rows',()=>{
  const present={stockpool_limit_up:{present:true},stockpool_broken_board:{present:true}}
  const fields=resolveMoodFields(day,report,{...partial,source_availability:present})
  assert.equal(fields.broken.value,0)
  assert.equal(fields.seal,100)
  assert.equal(moodMetricRows(fields).find(r=>r.key==='broken').note,'尚无炸板')
  const empty=resolveMoodFields(day,null,{...partial,limit_up:[],source_availability:present})
  assert.equal(empty.seal,null)
  assert.equal(moodMetricRows(empty).find(r=>r.key==='seal_rate').note,'尚无炸板')
  assert.equal(resolveMoodFields(day,report,{...partial,broken:[{}],source_availability:present}).broken.value,null)
  assert.equal(resolveMoodFields(day,report,{...partial,source_availability:{}}).broken.value,null)
})

test('date mismatch, errored source and zero breadth sample suppress only the affected fields',()=>{
  const wrong='2026-12-09'
  assert.equal(resolveMoodFields(wrong,report,partial).limit.value,null)
  const f=resolveMoodFields(day,{...report,sample:0,sources:[]},partial)
  assert.equal(f.up.value,null)
  assert.equal(f.limit.value,8)
  assert.match(f.gaps.at(-1),/market_snapshot_all/)
})

test('use one shared read on simultaneous refresh, keep successful fields on failure, ignore a late former day',async()=>{
  const selected=ref(day), page=ref('overview'), mode=ref('live'), calls=[]
  const scope=effectScope()
  const fake=(path,options)=>new Promise((resolve,reject)=>calls.push({path,options,resolve,reject}))
  const feed=scope.run(()=>useMoodFields(selected,mode,page,fake))
  const a=feed.refresh(), b=feed.refresh()
  await Promise.resolve()
  assert.equal(calls.length,2)
  calls[0].resolve({data:report});calls[1].resolve({data:partial})
  await Promise.all([a,b])
  assert.equal(feed.fields.value.limit.value,8)
  const c=feed.refresh()
  await Promise.resolve();calls[2].reject(Error('offline'));calls[3].reject(Error('offline'))
  await c
  assert.equal(feed.fields.value.limit.value,8)
  assert.equal(feed.fields.value.gaps.length,5)
  const stale=feed.refresh();await Promise.resolve()
  selected.value='2026-12-09';feed.clear()
  calls[4].resolve({data:report});calls[5].resolve({data:partial});await stale
  assert.equal(feed.fields.value.limit.value,null)
  page.value='screen';await nextTick()
  const one=feed.refresh();await Promise.resolve()
  assert.equal(calls.length,7)
  assert.match(calls[6].path,/market-mood$/)
  calls[6].resolve({data:{day:selected.value}});await one
  scope.stop()
})

test('ladder metrics use verified pool heights without repeating breadth or imputing supplier success rate',()=>{
  const rows = [{code:'000001',limit_height:4},{code:'000002',limit_height:1},{code:'000001',limit_height:4}]
  const panel={...partial,limit_up:rows}
  const f=resolveMoodFields(day,report,panel)
  assert.deepEqual(f.ladder,{height:4,consecutive:1,missing:0})
  const result=metrics('mood',{'mood-snapshot':panel},f.ladder)
  assert.deepEqual(result.map(r=>[r.label,r.value]),[['涨停池最高连板',4],['涨停池连板家数',1],['量脉情绪周期 · 打板成功率',null]])
  const incomplete=resolveMoodFields(day,report,{...panel,limit_up:rows.concat({code:'000002',limit_height:3})})
  assert.deepEqual(incomplete.ladder,{height:4,consecutive:1,missing:1})
  assert.match(metrics('mood',{'mood-snapshot':panel},incomplete.ladder)[0].label,/^已核验样本/)
  assert.match(incomplete.gaps.at(-1),/1 条记录缺/)
})

test('future pool receipts cannot contribute levels, counts or a fresh badge',()=>{
  const result=resolveMoodFields(day,report,partial,[],Date.parse(day+'T09:29:00+08:00'))
  assert.equal(result.limit.value,null)
  assert.equal(result.up.value,null)
  assert.equal(result.ladder.height,null)
  assert.ok(result.gaps.some(s=>s.includes('时间超前')))
})

test('latest verified pool receipt is independent from stale breadth and from the individual broken stock receipt',()=>{
  const latest=day+'T10:10:05+08:00', brokenAt=day+'T10:05:59+08:00'
  const future=day+'T10:20:00+08:00'
  const panel={...partial,updated_at:latest,broken:codes('000009'),source_times:{
    stockpool_limit_up:{at:latest},stockpool_broken_board:{at:brokenAt},stockpool_strong:{at:future}},
    source_availability:{stockpool_limit_up:{present:true},stockpool_broken_board:{present:true},stockpool_strong:{present:true}}}
  const a=resolveMoodFields(day,report,panel,[],Date.parse(latest)+2000)
  assert.equal(a.poolAt,latest)
  assert.equal(a.broken.at,brokenAt)
  assert.equal(a.stamp,report.sources[0].fetched_at)
  assert.ok(a.gaps.some(g=>g.includes('stockpool_strong') && g.includes('超前')))
})
