/**
 * T14: 前端错误目录缓存与诊断文本构造器。
 * - 自动合并后端响应的 `code / message / hint / rid` 与 `/api/errors/catalog`；
 * - 提供一键「复制诊断」内容（含 rid / code / user / agent / url / time）。
 */

export interface ErrorCatalogEntry {
  message: string
  hint: string
  retryable: boolean
  doc?: string | null
}

const LOCAL_FALLBACK_CATALOG: Record<string, ErrorCatalogEntry> = {
  DB_BUSY: {
    message: '系统正在整理或刷新数据库，请稍后重试',
    hint: '后台长任务正在写库，通常数秒后恢复。',
    retryable: true,
    doc: 'ops/db-busy',
  },
  DRIVE_ACCOUNT_INACTIVE: {
    message: '网盘账号不可用或登录态已失效',
    hint: '请前往「设置 → 网盘账号」重新探测或更新 Cookie。',
    retryable: false,
    doc: 'drives/account-inactive',
  },
  TASK_DUPLICATE_SHAREURL: {
    message: '已存在相同分享链接的转存任务',
    hint: '请编辑现有任务，或使用「克隆任务」创建独立副本。',
    retryable: false,
    doc: 'tasks/duplicate-shareurl',
  },
  REGEX_UNSAFE: {
    message: '正则表达式存在高危回溯风险（ReDoS）',
    hint: '请精简嵌套量词并保持正则长度在允许范围内。',
    retryable: false,
    doc: 'security/regex-guard',
  },
  SYNC_NETDISK_OUTSIDE_BASE: {
    message: '目录路径超出了账号同步根目录边界',
    hint: '请仅在账号配置的同步根目录内浏览或调整根目录设置。',
    retryable: false,
  },
  MONITOR_TASK_ALREADY_RUNNING: {
    message: '该监控整理任务正在运行中',
    hint: '请等待当前批次完成后再试。',
    retryable: true,
  },
}

let remoteCatalog: Record<string, ErrorCatalogEntry> = {}
let loadPromise: Promise<void> | null = null

export function ensureErrorCatalogLoaded(): void {
  if (loadPromise || typeof fetch === 'undefined') return
  loadPromise = fetch('/api/errors/catalog', { credentials: 'same-origin' })
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (data && typeof data === 'object' && data.items && typeof data.items === 'object') {
        remoteCatalog = data.items as Record<string, ErrorCatalogEntry>
      }
    })
    .catch(() => {
      // 网络异常时静默保留本地兜底目录
    })
}

export function resolveCatalogEntry(code?: string | null): ErrorCatalogEntry | null {
  const key = String(code || '').trim().toUpperCase()
  if (!key) return null
  return remoteCatalog[key] || LOCAL_FALLBACK_CATALOG[key] || null
}

export function buildDiagnosticText(params: {
  code?: string | null
  message?: string | null
  hint?: string | null
  rid?: string | null
  status?: number | null
  url?: string | null
  user?: string | null
}): string {
  const lines = [
    `[cloudautostrm 诊断信息]`,
    `时间: ${new Date().toISOString()}`,
    `错误码: ${params.code || 'UNKNOWN'}`,
    `HTTP 状态: ${params.status ?? '-'}`,
    `请求 ID (rid): ${params.rid || '-'}`,
    `接口: ${params.url || (typeof window !== 'undefined' ? window.location.pathname : '-')}`,
    `用户: ${params.user || '-'}`,
    `浏览器: ${typeof navigator !== 'undefined' ? navigator.userAgent : '-'}`,
    `说明: ${params.message || '-'}`,
  ]
  if (params.hint) lines.push(`建议: ${params.hint}`)
  return lines.join('\n')
}

export async function copyDiagnosticText(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 回退到 textarea 复制
  }
  try {
    if (typeof document === 'undefined') return false
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    const ok = document.execCommand('copy')
    ta.remove()
    return ok
  } catch {
    return false
  }
}
