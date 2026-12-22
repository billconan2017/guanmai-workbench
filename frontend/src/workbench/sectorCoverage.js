// Daily coverage is for the union of the three stock pools. It is independent
// of the selected board and of the number of rows in the ranking.
function ratio(n, total) {
  if (!Number.isInteger(total) || total <= 0 || !Number.isInteger(n) || n < 0 || n > total) return null
  return {text: n+' / '+total, percent: Number((n * 100 / total).toFixed(1))+'%', partial: n < total}
}

export function dailyCoverage(report, day) {
  const record=report.coverage?.find(item=>item.day===day)
  const sample=ratio(record?.sample_size, record?.pool_size)
  const auction=report.kind==='auction'
  // A low intersection is normal for the auction shortlist. Only the number
  // of boards with verified membership measures auction mapping completeness.
  const fraction=auction ? ratio(record?.mapped_boards, record?.board_count) : sample
  const labels={auction:'成分已核验的竞价板块',concept:'量脉当日成分',concept_ths:'同花顺当日成分',concept_prior:'旧版覆盖'}
  const label=labels[report.kind] || '股池行业归类'
  const text=fraction ? fraction.text+(auction?' 个':' 只 · '+fraction.percent) : '待核验'
  const note=auction
    ? (sample ? '榜内成分与三池交集 '+sample.text+' 只' : '三池交集待核验')
    : report.kind==='concept_prior'?'仅作对照，不计入当日核验':sample?.partial ? '仅按已匹配样本排名' : ''
  return {day,label,text,note,partial:!fraction || fraction.partial,
    compact:fraction?.percent || '待核'}
}

// Only the displayed window through the highlighted date counts. Missing
// sessions break the streak and do not count as observed ranking days.
export function rankRun(report, row, day) {
  let observed=0, appearances=0, streak=0
  const end=report.days.indexOf(day)
  for(let i=0;i<=end;i++){
    const ranked=!report.missing_days.includes(report.days[i])
    const rank=row?.history[i]
    if(ranked)observed++
    if(ranked && Number.isInteger(rank) && rank>=1 && rank<=10){
      appearances++
      streak++
    }else streak=0
  }
  return {observed,appearances,streak}
}
