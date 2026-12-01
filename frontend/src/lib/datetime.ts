/**
 * R2-91: 统一解析后端返回的 ISO 时间字符串。
 * 后端历史/SQLite 字段可能输出无时区后缀的 naive UTC（如 `2026-11-28T05:59:08` 或 `2026-11-28 05:59:08`）；
 * 浏览器 `new Date()` 会按本地时区解析导致早 8 小时。此处自动将无时区 ISO 串按 UTC 补 `Z` 解析。
 */
const NAIVE_ISO_RE = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/

export function parseServerDate(value?: string | number | Date | null): Date | null {
  if (value === null || value === undefined || value === '') return null
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value
  if (typeof value === 'number') {
    const ms = value < 1e12 ? value * 1000 : value
    const d = new Date(ms)
    return Number.isNaN(d.getTime()) ? null : d
  }
  const raw = String(value).trim()
  if (!raw) return null
  let normalized = raw
  if (NAIVE_ISO_RE.test(raw)) {
    normalized = `${raw.replace(' ', 'T')}Z`
  }
  const d = new Date(normalized)
  return Number.isNaN(d.getTime()) ? null : d
}
