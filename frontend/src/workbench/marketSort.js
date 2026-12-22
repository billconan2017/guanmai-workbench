const collator = new Intl.Collator('zh-CN', {numeric:true})

function valueFor(row, column) {
  const value=column.key==='stock' ? row.name || row.code : row[column.key]
  if (value==null || value==='') return null
  if (column.format==='text') return String(value)
  const number=Number(value)
  return Number.isFinite(number) ? number : null
}

export function compareColumn(column, descending=false) {
  return (a,b)=>{
    const x=valueFor(a,column),y=valueFor(b,column)
    if (x===null || y===null) return Number(x===null)-Number(y===null)
    const difference=typeof x==='number' ? x-y : collator.compare(x,y)
    return descending ? -difference : difference
  }
}

export function sortable(column,rows){
  return column.key!=='seats' && rows.length>1 && rows.some(r=>valueFor(r,column)!==valueFor(rows[0],column))
}

export function initialDescending(column,rows) {
  const preferred=column.format!=='text'
  const compare=compareColumn(column,preferred)
  // A source can already be ranked in the user's first requested order.
  // Offer the other direction in that case, while keeping missing values last.
  const known=rows.filter(r=>valueFor(r,column)!==null)
  if (known.length<2) return preferred
  return known.every((row,i)=>i===0 || compare(known[i-1],row)<=0) ? !preferred : preferred
}
