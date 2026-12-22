import test from 'node:test'
import assert from 'node:assert/strict'
import {compareColumn, initialDescending, sortable} from './marketSort.js'

test('sector names use Chinese collation; an already ordered source changes on first click',()=>{
  const column={key:'name',format:'text'}
  const source=[{name:'酒店餐饮'},{name:'石油'},{name:'餐饮'}]
  const ordered=source.slice().sort(compareColumn(column))
  assert.notDeepEqual(ordered,source)
  assert.equal(initialDescending(column,ordered),true)
  assert.deepEqual(ordered.slice().sort(compareColumn(column,true)),ordered.slice().reverse())
})

test('numeric text is sorted numerically, gaps stay last, constant columns are not actions',()=>{
  const column={key:'amount',format:'money'}
  const rows=[{amount:'10'},{amount:2},{amount:null}]
  assert.equal(sortable(column,rows),true)
  assert.equal(initialDescending(column,rows),false)
  assert.deepEqual([...rows].sort(compareColumn(column)),[rows[1],rows[0],rows[2]])
  assert.deepEqual([...rows].sort(compareColumn(column,true)),rows)
  assert.equal(sortable(column,[{amount:0},{amount:'0'}]),false)
  assert.equal(sortable({key:'seats',format:'text'},rows),false)
})
