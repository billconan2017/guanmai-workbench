// Older servers and missing-data responses have no column descriptor.
export function decodeBars(packet, field='items'){
  if(!packet?.columns || !Array.isArray(packet[field]))return packet
  const rows=packet[field].map((values,i)=>{
    const row={}
    packet.columns.forEach((k,j)=>{row[k]=values[j]})
    packet.extra_columns?.forEach((k,j)=>{row[k]=packet.extras?.[i]?.[j]})
    return row
  })
  return {...packet,[field]:rows}
}

export const archivePeriod = p => ({'1h':'60m',day:'1d','5m':'5m','15m':'15m','30m':'30m'})[p]
