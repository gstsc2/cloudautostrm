import type { StrmPreviewAccountCacheItem } from '@/api/dl302'

export function isUnscannedStrmAccount(
  acc: Pick<StrmPreviewAccountCacheItem, 'status' | 'supports_302' | 'scan_base_paths'>,
): boolean {
  return (
    acc.status === 'empty_cache' &&
    acc.supports_302 !== false &&
    Array.isArray(acc.scan_base_paths) &&
    acc.scan_base_paths.length > 0
  )
}

export interface StrmPreSyncGuardInput {
  rootDir: string
  prefixUrl: string
  savedRootDir: string
  savedPrefixUrl: string
  windowHostname?: string
}

export type StrmPreSyncGuardResult =
  | {
      ok: false
      focusField: 'root' | 'prefix'
      errorMessage: string
    }
  | {
      ok: true
      localhostWarning?: string
    }

const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '::1', '[::1]'])

export function isLoopbackHost(hostname: string | undefined | null): boolean {
  const h = String(hostname || '').trim().toLowerCase()
  return LOOPBACK_HOSTS.has(h)
}

export function extractPrefixHostname(prefixUrl: string): string {
  const trimmed = String(prefixUrl || '').trim()
  if (!trimmed) return ''
  try {
    return new URL(trimmed).hostname.toLowerCase()
  } catch {
    const m = trimmed.match(/^https?:\/\/([^/:?#]+)/i)
    return m ? m[1].toLowerCase() : ''
  }
}

export function normalizeOriginUrl(origin: string): string {
  return String(origin || '').trim().replace(/\/+$/, '')
}

export function checkStrmPreSyncGuard(input: StrmPreSyncGuardInput): StrmPreSyncGuardResult {
  const root = String(input.rootDir || '').trim()
  const prefix = String(input.prefixUrl || '').trim()
  const savedRoot = String(input.savedRootDir || '').trim()
  const savedPrefix = String(input.savedPrefixUrl || '').trim()

  const rootMissing = !root
  const prefixMissing = !prefix
  const rootDirty = root !== savedRoot
  const prefixDirty = prefix !== savedPrefix

  if (rootMissing || prefixMissing || rootDirty || prefixDirty) {
    return {
      ok: false,
      focusField: rootMissing || rootDirty ? 'root' : 'prefix',
      errorMessage: '请先填写并保存「STRM 生成目录」与「前缀 URL」后再执行同步',
    }
  }

  const prefixHost = extractPrefixHostname(prefix)
  const currentHost = String(input.windowHostname || '').trim().toLowerCase()
  if (prefixHost && isLoopbackHost(prefixHost) && currentHost && !isLoopbackHost(currentHost)) {
    return {
      ok: true,
      localhostWarning: '当前前缀 URL 指向本机地址（localhost / 127.0.0.1），电视或手机等外部播放器无法播放该 .strm 链接，建议改填局域网 IP 或公网域名',
    }
  }

  return { ok: true }
}
