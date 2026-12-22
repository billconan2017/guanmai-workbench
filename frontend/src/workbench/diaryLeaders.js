// Rank only the selected day's limit pool. An incomplete industry cannot have
// a verified maximum or a verified set of lower boards. Keep ties intact.
export function industryLadders(sectors) {
  const leaders=[], firsts=[]
  for(const g of sectors || []){
    if(!g.height || g.stocks.length!==g.count || g.stocks.some(x=>!x.industry || !x.height))continue
    for(const s of g.stocks){
      const item={...s,industryHeight:g.height,industryCount:g.count}
      if(s.height===g.height)leaders.push(item)
      else if(s.height===1)firsts.push(item)
    }
  }
  const compare=(a,b)=>b.industryHeight-a.industryHeight || b.industryCount-a.industryCount ||
      a.industry.localeCompare(b.industry,'zh-CN') || (a.first_at||'99').localeCompare(b.first_at||'99') ||
      a.code.localeCompare(b.code)
  return {leaders:leaders.sort(compare),firsts:firsts.sort(compare)}
}
