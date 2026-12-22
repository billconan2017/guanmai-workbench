import test from 'node:test'
import assert from 'node:assert/strict'
import {sourceStamp,freshness,gapDetails} from './marketFreshness.js'
import {display} from './marketPanelModel.js'

const day='2026-12-10'
const stamp=time=>Date.parse(day+'T'+time+'+08:00')
const status=(at,now,extra={})=>freshness({at,day,now:stamp(now),interval:180,...extra})

test('timezone-less and zoned source stamps agree, a date alone has no market time',()=>{
  const want=sourceStamp(day+'T01:30:35Z')
  assert.equal(want.clock,'09:30:35')
  assert.deepEqual(sourceStamp(day+' 09:30:35'),want)
  assert.deepEqual(sourceStamp('09:30:35',day),want)
  assert.equal(sourceStamp(day),null)
  assert.equal(sourceStamp('invalid'),null)
})

test('the first second after two intervals turns an unchanged local snapshot stale',()=>{
  assert.equal(status('09:30:35','09:36:35').state,'live')
  assert.equal(status('09:30:35','09:36:36').state,'stale')
  assert.equal(status('09:30:35','09:42:35').label,'stale 12 分钟（数据时间 09:30:35）')
  assert.equal(status('09:30:35','09:40:35',{interval:300}).state,'live')
  assert.equal(status('09:30:35','09:40:36',{interval:300}).state,'stale')
  assert.equal(status('09:30:35','09:40:36',{loading:true}).state,'loading')
  assert.equal(status('09:31:00','09:30:59').state,'missing')
  assert.equal(status(null,'09:40:36').state,'missing')
})

test('Shanghai lunch, after hours, calendar holidays and weekends are closed; past-day reads are archives',()=>{
  for(const hm of ['07:20:00','11:30:00','12:59:59','15:00:00']) {
    assert.equal(status('07:00:00',hm).state,'closed')
  }
  assert.equal(status('09:32:00','09:33:00',{openDay:false}).state,'closed')
  assert.equal(freshness({at:'2026-12-12T09:32:00+08:00',day:'2026-12-12',now:Date.parse('2026-12-12T09:33:00+08:00')}).state,'closed')
  assert.equal(status(null,'12:00:00').label,'休市 · 暂无快照')
  assert.equal(status('2026-12-09T15:35:00+08:00','09:46:00',{day:'2026-12-09'}).label,'收盘归档')
  assert.equal(status('09:32:00','09:46:00',{archive:true,archiveLabel:'竞价快照'}).label,'竞价快照')
  assert.equal(status('2026-12-09T15:35:00+08:00','09:46:00').state,'stale')
})

test('sector quotes use 90s and 300s boundaries; the archived auction is timestamped separately',()=>{
  const opts={sectorClock:true}
  assert.equal(status('10:00:00','10:01:30',opts).state,'live')
  assert.equal(status('10:00:00','10:01:31',opts).label,'滞后 91 秒')
  assert.equal(status('10:00:00','10:05:00',opts).state,'lagging')
  assert.equal(status('10:00:00','10:05:01',opts).state,'stale')
  assert.equal(status('09:25:00','10:05:01',{...opts,archive:true}).state,'archive')
})

test('gaps retain source identifiers and reason, deduplicate and carry a concrete next action',()=>{
  const gap='auction_morning_sector_pro：源表未提供成分总数'
  assert.deepEqual(gapDetails([gap,gap]),[{
    key:'auction_morning_sector_pro 源表未提供成分总数',source:'auction_morning_sector_pro',
    reason:'源表未提供成分总数',action:'可在「数据与证据」核对来源提供的字段',
  }])
  assert.equal(gapDetails({a:{reason:'缺数据',action:'查看股票明细'}})[0].action,'查看股票明细')
  assert.equal(gapDetails([{api:'a',reason:'缺数据'}],true)[0].action,'核对该交易日归档和来源时间')
  assert.deepEqual(gapDetails(),[])
})

test('missing table fields are labeled by source context and confirmed zero still renders',()=>{
  assert.equal(display(null,'num'),'—（盘中未采）')
  assert.equal(display(NaN,'num','—（归档缺项）'),'—（归档缺项）')
  assert.equal(display(0,'num'),'0')
})
