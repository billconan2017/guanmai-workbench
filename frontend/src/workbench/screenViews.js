// Only the short-term filter table needs the whole ranked universe.
export function screenView(page, style, section) {
  if (page === 'review' || page === 'data') return 'summary'
  if (page === 'screen' && style === 'short' && section === 'filters') return 'table'
  return null
}

export function unpackScreen(packet, previous) {
  if (!packet.columns) return packet
  if (!packet.rows) {
    if (!previous || packet.rows_version !== previous.rows_version) throw new Error('缺少对应的行情快照')
    return {...packet, rows: previous.rows}
  }
  const rows = packet.rows.map(values => {
    const row = {}
    packet.columns.forEach((key, i) => { row[key] = values[i] })
    return row.board ? {...row,industry:row.board,industry_code:row.board_code} : row
  })
  return {...packet, rows}
}
