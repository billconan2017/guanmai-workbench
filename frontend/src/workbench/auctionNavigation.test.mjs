import assert from 'node:assert/strict'
import test from 'node:test'
import {auctionSections,auctionTime} from './auctionNavigation.js'
import {tables} from './marketPanelModel.js'

test('six opening and four closing lists keep separate upstream ranks and primary metrics',()=>{
  const data={grabs:[{code:'1',rank_amount:2,rank_change:1},{code:'2',rank_amount:1,rank_change:2}],
    tail_grabs:[{code:'3',tail_amount:2,tail_change:1},{code:'4',tail_amount:1,tail_change:2}],
    tail_close:[{code:'5'},{code:'4'}],one_word_counts:{zt1Count:0,zt2Count:0}}
  const raw=tables('auction',{'auction-review':data})
  const sections=auctionSections(raw)
  assert.deepEqual(sections.map(s=>s.id),['amount','turnover','open','change','one','auctions','tailAmount','tailTurnover','tailClose','tailChange'])
  assert.equal(sections.filter(s=>s.group==='早盘竞价').length,6)
  assert.equal(sections.filter(s=>s.group==='尾盘').length,4)
  assert.deepEqual(sections.map(s=>s.rows[0]?.code ?? null),['2',null,null,'1',null,null,'4',null,'5','3'])
  assert.deepEqual(sections.filter(s=>s.primary).map(s=>s.columns[1].key),
    ['order_amount','turnover','open_amount','auction_change','auction_change','order_amount','turnover','auction_change'])
  assert.equal(sections.find(s=>s.id==='one').count,0)
  assert.equal(sections.find(s=>s.id==='open').count,null)
  assert.equal(raw[0].columns[1].key,'auction_change')
})

test('supplemental boards and closing results do not inherit the opening timestamp',()=>{
  const day='2026-12-10',morning=day+'T09:26:00+08:00',late=day+'T09:30:26+08:00',close=day+'T15:35:01+08:00'
  const data={day,auction_captured_at:morning,updated_at:close,late_sectors:[
    {late:true,day,received_at:'2026-12-09T09:30:20+08:00'},{late:true,day,received_at:late}]}
  assert.equal(auctionTime(data,'change').at,morning)
  assert.equal(auctionTime(data,'tailClose').at,close)
  assert.equal(auctionTime(data,'lateBoards').at,late)
  assert.equal(auctionSections(tables('auction',{'auction-review':data})).find(s=>s.id==='lateBoards').count,1)
})
