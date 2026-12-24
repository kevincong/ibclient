// An order book over time, made up: each row is a price, each column a moment, the shade how much rests there.
// Bids below the price, asks above it, and on the right edge the book as it stands now.
function dice(seed) {
  let a = seed
  return () => {
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}
const smooth = (x) => x * x * (3 - 2 * x)
/** Noise that changes slowly along x, its own for each row. */
function slow(seed, step) {
  const at = new Map()
  const value = (row, i) => {
    const key = row * 4099 + i
    if (!at.has(key)) at.set(key, dice(seed + key * 7919)())
    return at.get(key)
  }
  return (row, x) => {
    const i = Math.floor(x / step)
    const f = smooth(x / step - i)
    return value(row, i) * (1 - f) + value(row, i + 1) * f
  }
}

export function drawBook(canvas) {
  const [W, H] = [canvas.clientWidth, canvas.clientHeight]
  const scale = devicePixelRatio
  canvas.width = W * scale
  canvas.height = H * scale
  const g = canvas.getContext('2d')
  g.scale(scale, scale)
  const css = getComputedStyle(document.documentElement)
  const color = (name) => css.getPropertyValue(name).trim()
  const light = document.documentElement.dataset.theme === 'light'

  const ROW = 9
  const COL = 4
  const LADDER = 176 // the standing book on the right
  const right = W - LADDER
  const rows = Math.ceil(H / ROW)
  const columns = Math.ceil(right / COL)
  const roll = dice(3)

  // The price, in rows from the top: down, a base, then a run up in steps.
  const swing = [[0, 0.5], [0.42, 0.42], [0.55, 0.6], [0.66, 0.69], [0.74, 0.6], [0.8, 0.63], [0.9, 0.42], [0.95, 0.45], [1, 0.36]]
  const price = []
  let wander = 0
  for (let c = 0; c <= columns; c++) {
    wander = wander * 0.97 + (roll() - 0.5) * 1.1
    const x = c / columns
    const k = Math.max(1, swing.findIndex(([at]) => at >= x))
    const [[x0, y0], [x1, y1]] = [swing[k - 1], swing[k]]
    price.push((H / ROW) * (y0 + (y1 - y0) * smooth((x - x0) / (x1 - x0))) + wander)
  }
  const rest = slow(17, 30)
  const flicker = slow(91, 5)
  // Large orders: a row that lights up at once, stays for a while and is gone when the price takes it.
  const walls = []
  for (let n = 0; n < rows * 5; n++) {
    const start = Math.floor(roll() * columns)
    walls.push({ row: Math.floor(roll() * rows), start, end: start + 14 + Math.floor(roll() ** 2 * 130), size: 0.3 + 0.7 * roll() ** 2 })
  }
  const big = Array.from({ length: rows }, () => new Float32Array(columns + 1))
  for (const w of walls) for (let c = w.start; c < Math.min(w.end, columns + 1); c++) if (Math.abs(w.row + 0.5 - price[c]) > 1) big[w.row][c] = Math.max(big[w.row][c], w.size)
  const depth = (row, c) => {
    const away = Math.abs(row + 0.5 - price[c])
    if (away < 1) return 0
    const thin = 0.07 + 0.42 * rest(row, c) ** 3 + 0.07 * flicker(row, c)
    return Math.min(1, Math.max(thin, 0.9 * big[row][c]) * Math.min(1, 0.4 + away / 6) * Math.exp(-Math.max(0, away - 10) / 30))
  }
  for (let c = 0; c < columns; c++) {
    const fade = smooth(Math.min(1, Math.max(0, (c / columns - 0.3) / 0.42))) // room for the words
    if (!fade) continue
    for (let r = 0; r < rows; r++) {
      const d = depth(r, c)
      if (d < 0.05) continue
      g.globalAlpha = fade * d * (light ? 0.8 : 0.95)
      g.fillStyle = color(r + 0.5 < price[c] ? '--short' : '--long')
      g.fillRect(c * COL, r * ROW + 0.5, COL, ROW - 1)
    }
  }

  // The price itself.
  const y = (c) => price[c] * ROW
  const from = Math.floor(columns * 0.44)
  g.lineJoin = 'round'
  g.lineWidth = 2.5
  g.strokeStyle = color('--ink')
  const line = g.createLinearGradient(from * COL, 0, columns * 0.62 * COL, 0)
  line.addColorStop(0, `${color('--ink')}00`)
  line.addColorStop(1, color('--ink'))
  g.globalAlpha = 1
  g.strokeStyle = line
  g.beginPath()
  for (let c = from; c <= columns; c++) g[c === from ? 'moveTo' : 'lineTo'](c * COL, y(c))
  g.stroke()

  // The book as it stands: bars from the last column.
  g.fillStyle = color('--page')
  g.fillRect(right, 0, LADDER, H)
  const now = columns - 1
  for (let r = 0; r < rows; r++) {
    const d = depth(r, now)
    if (d < 0.03) continue
    g.globalAlpha = 0.95
    g.fillStyle = color(r + 0.5 < price[now] ? '--short' : '--long')
    g.fillRect(right + 3, r * ROW + 0.5, Math.max(4, (0.12 + 0.88 * d) * (LADDER - 34)), ROW - 1)
  }
  g.globalAlpha = 1
  g.fillStyle = color('--ink')
  g.beginPath()
  g.arc(right + 1, y(columns), 5.5, 0, 7)
  g.fill()
}
