const thresholds = [-5, -2, 0, 2, 5]
const labels = ['≤-5%', '-5~-2', '-2~0', '平盘', '0~2', '2~5', '≥5%']

export function marketBins(rows, field = 'pct_chg') {
  const counts = Array(7).fill(0)
  let samples = 0
  for (const row of rows ?? []) {
    const value = row[field]
    if (!Number.isFinite(value)) continue
    const bin = value <= thresholds[0] ? 0 : value < thresholds[1] ? 1
      : value < 0 ? 2 : value === 0 ? 3 : value < thresholds[3] ? 4 : value < thresholds[4] ? 5 : 6
    counts[bin]++
    samples++
  }
  return samples ? counts.map((count, i) => ({
    label: labels[i], count, color: i < 3 ? 'var(--down)' : i === 3 ? 'var(--text-3)' : 'var(--up)',
  })) : []
}
