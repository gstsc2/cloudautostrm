/**
 * 零依赖纯前端 ISO/IEC 18004 QR Code SVG Data URI 编码器（Byte 模式，ECC Level L，Version 1..15）。
 * 用于离线将后端返回的纯扫码登录 URL（如百度 wappass / 迅雷 OAuth 设备授权链接）直接渲染为 crisp SVG，
 * 若输入已是 data:image/ Data URI 则原样透传，绝不调用外部第三方二维码图片服务。
 */

const GF_EXP = new Uint8Array(512)
const GF_LOG = new Uint8Array(256)
{
  let x = 1
  for (let i = 0; i < 255; i++) {
    GF_EXP[i] = x
    GF_LOG[x] = i
    x <<= 1
    if (x & 0x100) x ^= 0x11d
  }
  for (let i = 255; i < 512; i++) {
    GF_EXP[i] = GF_EXP[i - 255]
  }
}

function gfMul(a: number, b: number): number {
  if (a === 0 || b === 0) return 0
  return GF_EXP[GF_LOG[a] + GF_LOG[b]]
}

function rsGeneratorPoly(degree: number): number[] {
  let poly = [1]
  for (let i = 0; i < degree; i++) {
    const root = GF_EXP[i]
    const next = new Array<number>(poly.length + 1).fill(0)
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j]
      next[j + 1] ^= gfMul(poly[j], root)
    }
    poly = next
  }
  return poly
}

function rsEncode(data: number[], ecCount: number): number[] {
  const gen = rsGeneratorPoly(ecCount)
  const rem = new Array<number>(ecCount).fill(0)
  for (const byte of data) {
    const factor = byte ^ rem[0]
    rem.shift()
    rem.push(0)
    if (factor !== 0) {
      for (let j = 0; j < ecCount; j++) {
        rem[j] ^= gfMul(gen[j + 1], factor)
      }
    }
  }
  return rem
}

// [total_data_cw, ec_per_block, g1_blocks, g1_len, g2_blocks, g2_len]
const ECC_L_TABLE: Record<number, [number, number, number, number, number, number]> = {
  1: [19, 7, 1, 19, 0, 0],
  2: [34, 10, 1, 34, 0, 0],
  3: [55, 15, 1, 55, 0, 0],
  4: [80, 20, 1, 80, 0, 0],
  5: [108, 26, 1, 108, 0, 0],
  6: [136, 18, 2, 68, 0, 0],
  7: [156, 20, 2, 78, 0, 0],
  8: [194, 24, 2, 97, 0, 0],
  9: [232, 30, 2, 116, 0, 0],
  10: [274, 18, 2, 68, 2, 69],
  11: [324, 20, 4, 81, 0, 0],
  12: [370, 24, 2, 92, 2, 93],
  13: [428, 26, 4, 107, 0, 0],
  14: [461, 30, 3, 115, 1, 116],
  15: [523, 22, 5, 87, 1, 88],
}

const ALIGNMENT_CENTERS: Record<number, number[]> = {
  1: [],
  2: [6, 18],
  3: [6, 22],
  4: [6, 26],
  5: [6, 30],
  6: [6, 34],
  7: [6, 22, 38],
  8: [6, 24, 42],
  9: [6, 26, 46],
  10: [6, 28, 50],
  11: [6, 30, 54],
  12: [6, 32, 58],
  13: [6, 34, 62],
  14: [6, 26, 46, 66],
  15: [6, 26, 48, 70],
}

function formatBitsL(mask: number): number {
  const data = (0b01 << 3) | (mask & 0b111)
  let rem = data << 10
  for (let i = 14; i >= 10; i--) {
    if ((rem >> i) & 1) rem ^= 0x537 << (i - 10)
  }
  return ((data << 10) | rem) ^ 0x5412
}

function versionBits(version: number): number {
  let rem = version << 12
  for (let i = 17; i >= 12; i--) {
    if ((rem >> i) & 1) rem ^= 0x1f25 << (i - 12)
  }
  return (version << 12) | rem
}

function chooseVersion(byteLen: number): number {
  for (let v = 1; v <= 15; v++) {
    const totalCw = ECC_L_TABLE[v][0]
    const countBits = v <= 9 ? 8 : 16
    const capacity = Math.floor((totalCw * 8 - 4 - countBits) / 8)
    if (byteLen <= capacity) return v
  }
  throw new Error(`QR payload too large (${byteLen} bytes)`)
}

function encodeDataCodewords(payload: Uint8Array, version: number): number[] {
  const totalCw = ECC_L_TABLE[version][0]
  const countBits = version <= 9 ? 8 : 16
  const bits: number[] = []
  const pushBits = (val: number, len: number) => {
    for (let shift = len - 1; shift >= 0; shift--) {
      bits.push((val >> shift) & 1)
    }
  }
  pushBits(0b0100, 4)
  pushBits(payload.length, countBits)
  for (const b of payload) pushBits(b, 8)
  const maxBits = totalCw * 8
  pushBits(0, Math.min(4, maxBits - bits.length))
  while (bits.length % 8 !== 0) bits.push(0)
  const codewords: number[] = []
  for (let i = 0; i < bits.length; i += 8) {
    let v = 0
    for (let j = 0; j < 8; j++) v = (v << 1) | bits[i + j]
    codewords.push(v)
  }
  const pads = [0xec, 0x11]
  let p = 0
  while (codewords.length < totalCw) {
    codewords.push(pads[p & 1])
    p++
  }
  return codewords
}

function interleaveBlocks(dataCw: number[], version: number): number[] {
  const [, ecPerBlock, g1Blocks, g1Len, g2Blocks, g2Len] = ECC_L_TABLE[version]
  const dataBlocks: number[][] = []
  const ecBlocks: number[][] = []
  let pos = 0
  for (let i = 0; i < g1Blocks; i++) {
    const blk = dataCw.slice(pos, pos + g1Len)
    pos += g1Len
    dataBlocks.push(blk)
    ecBlocks.push(rsEncode(blk, ecPerBlock))
  }
  for (let i = 0; i < g2Blocks; i++) {
    const blk = dataCw.slice(pos, pos + g2Len)
    pos += g2Len
    dataBlocks.push(blk)
    ecBlocks.push(rsEncode(blk, ecPerBlock))
  }
  const out: number[] = []
  const maxDataLen = Math.max(...dataBlocks.map((b) => b.length))
  for (let i = 0; i < maxDataLen; i++) {
    for (const blk of dataBlocks) {
      if (i < blk.length) out.push(blk[i])
    }
  }
  for (let i = 0; i < ecPerBlock; i++) {
    for (const blk of ecBlocks) out.push(blk[i])
  }
  return out
}

function placeFunctionPatterns(version: number): { modules: number[][]; isFunc: boolean[][] } {
  const size = version * 4 + 17
  const modules = Array.from({ length: size }, () => new Array<number>(size).fill(0))
  const isFunc = Array.from({ length: size }, () => new Array<boolean>(size).fill(false))

  const setFunc = (r: number, c: number, val: number) => {
    if (r >= 0 && r < size && c >= 0 && c < size) {
      modules[r][c] = val
      isFunc[r][c] = true
    }
  }

  for (const [fr, fc] of [[0, 0], [0, size - 7], [size - 7, 0]]) {
    for (let dr = -1; dr <= 7; dr++) {
      for (let dc = -1; dc <= 7; dc++) {
        const r = fr + dr
        const c = fc + dc
        if (r < 0 || r >= size || c < 0 || c >= size) continue
        let val = 0
        if (dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6) {
          const dist = Math.max(Math.abs(dr - 3), Math.abs(dc - 3))
          val = dist === 0 || dist === 1 || dist === 3 ? 1 : 0
        }
        setFunc(r, c, val)
      }
    }
  }

  for (let i = 8; i < size - 8; i++) {
    const val = i % 2 === 0 ? 1 : 0
    setFunc(6, i, val)
    setFunc(i, 6, val)
  }

  const centers = ALIGNMENT_CENTERS[version]
  for (const r of centers) {
    for (const c of centers) {
      if ((r === 6 && c === 6) || (r === 6 && c === size - 7) || (r === size - 7 && c === 6)) continue
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          const dist = Math.max(Math.abs(dr), Math.abs(dc))
          setFunc(r + dr, c + dc, dist === 0 || dist === 2 ? 1 : 0)
        }
      }
    }
  }

  for (let i = 0; i < 9; i++) {
    if (!isFunc[8][i]) setFunc(8, i, 0)
    if (!isFunc[i][8]) setFunc(i, 8, 0)
  }
  for (let i = 0; i < 8; i++) setFunc(8, size - 1 - i, 0)
  for (let i = 0; i < 7; i++) setFunc(size - 1 - i, 8, 0)
  setFunc(4 * version + 9, 8, 1)

  if (version >= 7) {
    const vbits = versionBits(version)
    for (let i = 0; i < 18; i++) {
      const bit = (vbits >> i) & 1
      const r = Math.floor(i / 3)
      const c = size - 11 + (i % 3)
      setFunc(r, c, bit)
      setFunc(c, r, bit)
    }
  }
  return { modules, isFunc }
}

function applyFormatBits(modules: number[][], mask: number): void {
  const size = modules.length
  const fbits = formatBitsL(mask)
  for (let i = 0; i < 6; i++) modules[8][i] = (fbits >> (14 - i)) & 1
  modules[8][7] = (fbits >> 8) & 1
  modules[8][8] = (fbits >> 7) & 1
  modules[7][8] = (fbits >> 6) & 1
  for (let i = 0; i < 6; i++) modules[5 - i][8] = (fbits >> (5 - i)) & 1
  for (let i = 0; i < 7; i++) modules[size - 1 - i][8] = (fbits >> (14 - i)) & 1
  for (let i = 0; i < 8; i++) modules[8][size - 8 + i] = (fbits >> (7 - i)) & 1
}

function maskBit(mask: number, r: number, c: number): boolean {
  switch (mask) {
    case 0: return (r + c) % 2 === 0
    case 1: return r % 2 === 0
    case 2: return c % 3 === 0
    case 3: return (r + c) % 3 === 0
    case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0
    case 5: return ((r * c) % 2) + ((r * c) % 3) === 0
    case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0
    default: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0
  }
}

function penaltyScore(modules: number[][]): number {
  const size = modules.length
  let score = 0
  const checkLine = (line: number[]) => {
    let runColor = line[0]
    let runLen = 1
    for (let i = 1; i < size; i++) {
      if (line[i] === runColor) {
        runLen++
      } else {
        if (runLen >= 5) score += 3 + (runLen - 5)
        runColor = line[i]
        runLen = 1
      }
    }
    if (runLen >= 5) score += 3 + (runLen - 5)
  }
  for (let r = 0; r < size; r++) checkLine(modules[r])
  for (let c = 0; c < size; c++) {
    const col: number[] = []
    for (let r = 0; r < size; r++) col.push(modules[r][c])
    checkLine(col)
  }
  for (let r = 0; r < size - 1; r++) {
    for (let c = 0; c < size - 1; c++) {
      const v = modules[r][c]
      if (v === modules[r][c + 1] && v === modules[r + 1][c] && v === modules[r + 1][c + 1]) score += 3
    }
  }
  let dark = 0
  for (let r = 0; r < size; r++) {
    for (let c = 0; c < size; c++) dark += modules[r][c]
  }
  const total = size * size
  score += Math.floor(Math.abs(dark * 20 - total * 10) / total) * 10
  return score
}

export function renderQrcodeSvgDataUri(text: string, border = 4): string {
  const payload = new TextEncoder().encode(text)
  if (payload.length === 0) return ''
  const version = chooseVersion(payload.length)
  const dataCw = encodeDataCodewords(payload, version)
  const stream = interleaveBlocks(dataCw, version)
  const bitStream: number[] = []
  for (const byte of stream) {
    for (let shift = 7; shift >= 0; shift--) bitStream.push((byte >> shift) & 1)
  }

  const { modules: base, isFunc } = placeFunctionPatterns(version)
  const size = base.length
  let bitIdx = 0
  let upward = true
  let col = size - 1
  while (col > 0) {
    if (col === 6) col--
    for (let step = 0; step < size; step++) {
      const row = upward ? size - 1 - step : step
      for (const dc of [0, -1]) {
        const c = col + dc
        if (!isFunc[row][c]) {
          base[row][c] = bitIdx < bitStream.length ? bitStream[bitIdx] : 0
          bitIdx++
        }
      }
    }
    upward = !upward
    col -= 2
  }

  let best = base
  let bestPenalty = Number.MAX_SAFE_INTEGER
  for (let mask = 0; mask < 8; mask++) {
    const cand = base.map((row) => row.slice())
    for (let r = 0; r < size; r++) {
      for (let c = 0; c < size; c++) {
        if (!isFunc[r][c] && maskBit(mask, r, c)) cand[r][c] ^= 1
      }
    }
    applyFormatBits(cand, mask)
    const pen = penaltyScore(cand)
    if (pen < bestPenalty) {
      bestPenalty = pen
      best = cand
    }
  }

  const dim = size + border * 2
  const paths: string[] = []
  for (let r = 0; r < size; r++) {
    let c = 0
    while (c < size) {
      if (best[r][c]) {
        const start = c
        while (c < size && best[r][c]) c++
        paths.push(`M${start + border},${r + border}h${c - start}v1h-${c - start}z`)
      } else {
        c++
      }
    }
  }
  const svg =
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${dim} ${dim}" width="240" height="240" shape-rendering="crispEdges">` +
    `<rect width="${dim}" height="${dim}" fill="#ffffff"/>` +
    `<path d="${paths.join('')}" fill="#000000"/>` +
    `</svg>`
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`
}

/**
 * 若服务端已提供 data:image/* Data URI（或明确图片后缀）则直接透传；
 * 若服务端返回的是扫码登录页面链接（如百度 wappass / 迅雷 OAuth 设备授权 URL），则在本地离线编码为 SVG 二维码。
 */
export function resolveQrcodeImageSrc(raw?: string | null): string {
  const text = String(raw || '').trim()
  if (!text) return ''
  if (/^data:image\//i.test(text)) return text
  if (/^https?:\/\/.+\.(?:png|svg|jpe?g|webp)(?:[?#].*)?$/i.test(text)) return text
  try {
    return renderQrcodeSvgDataUri(text)
  } catch {
    return ''
  }
}
