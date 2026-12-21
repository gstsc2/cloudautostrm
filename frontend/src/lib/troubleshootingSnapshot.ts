/**
 * v3.1.0 (UX31-INV-3): 白名单骨架脱敏排障快照与纯内存环形缓冲。
 *
 * 安全红线：
 * - 仅驻留内存（不写 localStorage），容量上限 MAX_RECENT_FAILURES = 20；
 * - 路径采用白名单骨架：/inbound/* /、/dl2/、/dav/ 之后一律折叠 <REDACTED>；
 *   其余段仅完全匹配 ^[a-z][a-z0-9_-]{0,31}$ 且不含连续 >=3 位数字与 '.' 时保留，其余替换 :id；
 * - Query 仅保留合并排序去重后的合法键名（^[a-zA-Z0-9_.-]{1,32}$），100% 丢弃全部参数值；
 * - 严禁输出 username、完整 navigator.userAgent、未脱敏 URL 或后端动态 message/detail。
 */
import { readonly, ref } from 'vue'
import { copyToClipboard } from '@/lib/clipboard'
import { resolveCatalogEntry } from '@/lib/errorCatalog'

export const TROUBLESHOOTING_APP_VERSION = 'v3.5.1'
export const MAX_RECENT_FAILURES = 20

const VALID_PATH_SEGMENT_RE = /^[a-z][a-z0-9_-]{0,31}$/
const THREE_CONSECUTIVE_DIGITS_RE = /\d{3,}/
const VALID_QUERY_KEY_RE = /^[a-zA-Z0-9_.-]{1,32}$/
const VALID_RID_RE = /^[A-Za-z0-9_-]{1,64}$/
const VALID_CODE_RE = /^[A-Z0-9_]{1,64}$/
const VALID_METHOD_RE = /^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)$/

export type FailureStatus = number | 'TIMEOUT' | 'NETWORK_ERR'

export interface TroubleshootingFailureEntry {
  ts: string
  method: string
  route: string
  status: FailureStatus
  code: string
  rid: string
}

export interface RecordFailureInput {
  method?: string | null
  url?: string | null
  baseURL?: string | null
  params?: unknown
  status?: FailureStatus | null
  code?: string | null
  rid?: string | null
  ts?: string | null
}

export interface TroubleshootingSummaryOptions {
  code?: string | null
  status?: FailureStatus | null
  rid?: string | null
  method?: string | null
  route?: string | null
  url?: string | null
  baseURL?: string | null
  params?: unknown
  currentPagePath?: string | null
  maxRecent?: number
  unhandled5xx24h?: number | null
}

const recentFailures: TroubleshootingFailureEntry[] = []
const _recentFailureCount = ref(0)
export const recentFailureCount = readonly(_recentFailureCount)

function formatUtcSeconds(date: Date = new Date()): string {
  return date.toISOString().replace(/\.\d{3}Z$/, 'Z')
}

export function sanitizeRequestId(raw: unknown): string {
  const text = String(raw ?? '').trim()
  return VALID_RID_RE.test(text) ? text : ''
}

export function sanitizeErrorCode(raw: unknown): string {
  const text = String(raw ?? '').trim().toUpperCase()
  return VALID_CODE_RE.test(text) ? text : ''
}

export function sanitizeMethod(raw: unknown): string {
  const text = String(raw ?? 'GET').trim().toUpperCase()
  return VALID_METHOD_RE.test(text) ? text : 'GET'
}

function safeDecodeSegment(seg: string): string | null {
  try {
    return decodeURIComponent(seg)
  } catch {
    return null
  }
}

function isAllowedPathSegment(seg: string): boolean {
  const decoded = safeDecodeSegment(seg)
  if (decoded === null) return false
  if (!VALID_PATH_SEGMENT_RE.test(decoded)) return false
  if (THREE_CONSECUTIVE_DIGITS_RE.test(decoded)) return false
  return true
}

function collectQueryKeys(searchParams: URLSearchParams, extraParams?: unknown): string[] {
  const keys = new Set<string>()
  searchParams.forEach((_val, key) => {
    if (VALID_QUERY_KEY_RE.test(key)) keys.add(key)
  })
  if (extraParams instanceof URLSearchParams) {
    extraParams.forEach((_val, key) => {
      if (VALID_QUERY_KEY_RE.test(key)) keys.add(key)
    })
  } else if (extraParams && typeof extraParams === 'object' && !Array.isArray(extraParams)) {
    for (const key of Object.keys(extraParams as Record<string, unknown>)) {
      if (VALID_QUERY_KEY_RE.test(key)) keys.add(key)
    }
  }
  return Array.from(keys).sort()
}

function combineBaseAndUrl(rawUrl: string, baseURL?: string | null): string {
  const trimmed = rawUrl.trim()
  if (!trimmed) {
    const base = String(baseURL || '').trim()
    return base || '/'
  }
  if (/^https?:\/\//i.test(trimmed) || trimmed.startsWith('//')) {
    return trimmed
  }
  const base = String(baseURL || '').trim().replace(/\/+$/, '')
  if (!base) return trimmed.startsWith('/') ? trimmed : `/${trimmed}`
  if (/^https?:\/\//i.test(base) || base.startsWith('//')) {
    const rel = trimmed.startsWith('/') ? trimmed : `/${trimmed}`
    return `${base}${rel}`
  }
  const normBase = base.startsWith('/') ? base : `/${base}`
  if (trimmed === normBase || trimmed.startsWith(`${normBase}/`) || trimmed.startsWith(`${normBase}?`)) {
    return trimmed
  }
  const rel = trimmed.startsWith('/') ? trimmed : `/${trimmed}`
  return `${normBase}${rel}`
}

export function sanitizeRoutePath(
  rawUrl?: string | null,
  options?: { baseURL?: string | null; params?: unknown },
): string {
  const combined = combineBaseAndUrl(String(rawUrl ?? ''), options?.baseURL)
  let pathname = '/'
  let searchParams = new URLSearchParams()
  try {
    const parsed = new URL(combined, 'http://local.invalid')
    pathname = parsed.pathname || '/'
    searchParams = parsed.searchParams
  } catch {
    const noHash = combined.split('#', 1)[0]
    const [p, q] = noHash.split('?', 2)
    pathname = p || '/'
    if (q) searchParams = new URLSearchParams(q)
  }

  const rawSegments = pathname.split('/').filter((s) => s.length > 0)
  const cleanSegments: string[] = []

  for (let i = 0; i < rawSegments.length; i += 1) {
    const rawSeg = rawSegments[i]
    const decoded = safeDecodeSegment(rawSeg)
    const lower = decoded ? decoded.toLowerCase() : ''

    if (lower === 'dl2' || lower === 'dav') {
      cleanSegments.push(lower)
      if (i + 1 < rawSegments.length) {
        cleanSegments.push('<REDACTED>')
      }
      break
    }

    if (lower === 'inbound') {
      cleanSegments.push('inbound')
      if (i + 1 < rawSegments.length) {
        const nextSeg = rawSegments[i + 1]
        if (isAllowedPathSegment(nextSeg)) {
          cleanSegments.push(safeDecodeSegment(nextSeg)!)
          if (i + 2 < rawSegments.length) {
            cleanSegments.push('<REDACTED>')
          }
        } else {
          cleanSegments.push('<REDACTED>')
        }
      }
      break
    }

    if (isAllowedPathSegment(rawSeg)) {
      cleanSegments.push(decoded!)
    } else {
      cleanSegments.push(':id')
    }
  }

  const skeletonPath = cleanSegments.length > 0 ? `/${cleanSegments.join('/')}` : '/'
  const queryKeys = collectQueryKeys(searchParams, options?.params)
  return queryKeys.length > 0 ? `${skeletonPath}?${queryKeys.join(',')}` : skeletonPath
}

export function detectPlatformSummary(): string {
  const ua = typeof navigator !== 'undefined' ? String(navigator.userAgent || '') : ''
  const isMobile = /Mobile|Android|iPhone|iPad|iPod/i.test(ua)
  const device = isMobile ? 'Mobile' : 'Desktop'
  let family = 'Browser'
  if (/Edg\//i.test(ua)) family = 'Edge'
  else if (/Firefox\//i.test(ua)) family = 'Firefox'
  else if (/Chrome\/|CriOS\/|Chromium\//i.test(ua)) family = 'Chromium'
  else if (/Safari\//i.test(ua)) family = 'Safari'

  const viewport =
    typeof window !== 'undefined' && Number.isFinite(window.innerWidth) && Number.isFinite(window.innerHeight)
      ? `${window.innerWidth}x${window.innerHeight}`
      : 'unknown'
  return `${device}-${family} / ${viewport}`
}

export function recordFailure(input: RecordFailureInput): TroubleshootingFailureEntry {
  const status: FailureStatus =
    typeof input.status === 'number' && Number.isFinite(input.status)
      ? Math.trunc(input.status)
      : input.status === 'TIMEOUT'
        ? 'TIMEOUT'
        : 'NETWORK_ERR'

  const entry: TroubleshootingFailureEntry = {
    ts: input.ts && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(input.ts) ? input.ts : formatUtcSeconds(),
    method: sanitizeMethod(input.method),
    route: sanitizeRoutePath(input.url, { baseURL: input.baseURL, params: input.params }),
    status,
    code: sanitizeErrorCode(input.code),
    rid: sanitizeRequestId(input.rid),
  }

  recentFailures.push(entry)
  if (recentFailures.length > MAX_RECENT_FAILURES) {
    recentFailures.splice(0, recentFailures.length - MAX_RECENT_FAILURES)
  }
  _recentFailureCount.value = recentFailures.length
  return entry
}

export function getRecentFailures(limit: number = MAX_RECENT_FAILURES): TroubleshootingFailureEntry[] {
  const n = Math.max(0, Math.min(MAX_RECENT_FAILURES, Math.trunc(limit)))
  if (n === 0) return []
  return recentFailures.slice(-n).reverse()
}

export function clearRecentFailures(): void {
  recentFailures.length = 0
  _recentFailureCount.value = 0
}

export function buildTroubleshootingSummary(options: TroubleshootingSummaryOptions = {}): string {
  const pageRaw =
    options.currentPagePath !== undefined
      ? options.currentPagePath
      : typeof window !== 'undefined'
        ? `${window.location.pathname}${window.location.search}`
        : '/'
  const safePage = sanitizeRoutePath(pageRaw)

  const lines: string[] = [
    `[cloudautostrm 排障摘要 ${TROUBLESHOOTING_APP_VERSION}]`,
    `时间: ${formatUtcSeconds()}`,
    `环境: ${detectPlatformSummary()}`,
    `页面骨架: ${safePage}`,
  ]

  if (typeof options.unhandled5xx24h === 'number' && Number.isFinite(options.unhandled5xx24h)) {
    lines.push(`近24h未捕获5xx: ${Math.max(0, Math.trunc(options.unhandled5xx24h))}`)
  }

  const safeCode = sanitizeErrorCode(options.code)
  const safeRid = sanitizeRequestId(options.rid)
  const hasCurrent =
    Boolean(safeCode) ||
    Boolean(safeRid) ||
    options.status != null ||
    Boolean(options.route) ||
    Boolean(options.url)

  if (hasCurrent) {
    const safeStatus =
      typeof options.status === 'number' && Number.isFinite(options.status)
        ? String(Math.trunc(options.status))
        : options.status === 'TIMEOUT' || options.status === 'NETWORK_ERR'
          ? options.status
          : '-'
    const routeText = options.route
      ? sanitizeRoutePath(options.route)
      : options.url
        ? sanitizeRoutePath(options.url, { baseURL: options.baseURL, params: options.params })
        : ''
    const methodText = options.method ? sanitizeMethod(options.method) : ''
    const catalog = resolveCatalogEntry(safeCode)

    lines.push(`错误码: ${safeCode || 'UNKNOWN'}`)
    lines.push(`HTTP 状态: ${safeStatus}`)
    lines.push(`请求 ID (rid): ${safeRid || '-'}`)
    if (routeText) {
      lines.push(`接口骨架: ${methodText ? `${methodText} ` : ''}${routeText}`)
    }
    if (catalog?.message) {
      lines.push(`目录说明: ${catalog.message}`)
    }
    if (catalog?.hint) {
      lines.push(`建议操作: ${catalog.hint}`)
    }
  }

  const maxRecent = options.maxRecent ?? 5
  const recent = getRecentFailures(maxRecent)
  if (recent.length > 0) {
    lines.push(`近期失败接口 (${recent.length}/${recentFailures.length}):`)
    for (const item of recent) {
      lines.push(
        `- ${item.ts} ${item.method} ${item.route} -> ${item.status} code=${item.code || '-'} rid=${item.rid || '-'}`,
      )
    }
  } else {
    lines.push('近期失败接口: 0 条')
  }

  return lines.join('\n')
}

export async function copyTroubleshootingSummary(
  options: TroubleshootingSummaryOptions = {},
): Promise<boolean> {
  return copyToClipboard(buildTroubleshootingSummary(options))
}
