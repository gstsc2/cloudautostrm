import { http } from '@/api/http'
import type {
  MediaRefreshLogItem,
  MediaTargetActionResult,
  MediaTargetCreatePayload,
  MediaTargetItem,
  MediaTargetRefreshPayload,
  MediaTargetUpdatePayload,
  RemoteLibrariesResult,
} from '@/types/mediaTargets'

/** 写操作交给页面自己提示，避免 http 拦截器重复弹错 */
const SILENT = { headers: { 'X-Silent-Toast': '1' } }

/** 测试连接 / 刷新媒体库都要外部请求，给足超时 */
const ACTION_TIMEOUT_MS = 120000

/** 后端目前直接回数组；兼容 {items: []} 形态，契约微调时不用改调用方 */
function toItems<T>(data: T[] | { items?: T[] } | null | undefined): T[] {
  if (Array.isArray(data)) return data
  return data?.items || []
}

export async function fetchMediaTargets() {
  const { data } = await http.get<MediaTargetItem[] | { items: MediaTargetItem[] }>('/media-targets')
  return toItems<MediaTargetItem>(data)
}

export async function createMediaTarget(payload: MediaTargetCreatePayload) {
  const { data } = await http.post<MediaTargetItem>('/media-targets', payload, SILENT)
  return data
}

export async function updateMediaTarget(targetId: number, payload: MediaTargetUpdatePayload) {
  const { data } = await http.patch<MediaTargetItem>(`/media-targets/${targetId}`, payload, SILENT)
  return data
}

export async function deleteMediaTarget(targetId: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/media-targets/${targetId}`, SILENT)
  return data
}

export async function testMediaTarget(targetId: number) {
  const { data } = await http.post<MediaTargetActionResult>(
    `/media-targets/${targetId}/test`,
    {},
    { ...SILENT, timeout: ACTION_TIMEOUT_MS },
  )
  return data
}

export async function refreshMediaTarget(targetId: number, payload: MediaTargetRefreshPayload = {}) {
  const { data } = await http.post<MediaTargetActionResult>(
    `/media-targets/${targetId}/refresh`,
    payload,
    { ...SILENT, timeout: ACTION_TIMEOUT_MS },
  )
  return data
}

export async function fetchMediaRefreshLogs(targetId: number, limit = 50) {
  const { data } = await http.get<MediaRefreshLogItem[] | { items: MediaRefreshLogItem[] }>(
    `/media-targets/${targetId}/logs`,
    { params: { limit } },
  )
  return toItems<MediaRefreshLogItem>(data)
}

export async function fetchRemoteLibraries(targetId: number) {
  const { data } = await http.get<RemoteLibrariesResult>(`/media-targets/${targetId}/remote-libraries`, {
    ...SILENT,
    timeout: ACTION_TIMEOUT_MS,
  })
  return data
}

export interface EmbyWebhookConfig {
  enabled: boolean
  token: string
  token_configured?: boolean
  mode: 'clean_cache_only' | 'trash_drive' | string
  library_ids: string[]
  debounce_seconds: number
  dry_run: boolean
  last_event?: {
    at: string
    event: string
    action: string
    detail: string
    work_path?: string
  } | null
}

export interface EmbyDriftReport {
  ok: boolean
  strm_root: string
  local_strm_count: number
  targets: Array<{
    target_id?: number | null
    name: string
    ok: boolean
    message?: string
    emby_strm_count?: number
    strm_only?: number
    emby_only?: number
  }>
  strm_only_total: number
  emby_only_total: number
  strm_only_samples: string[]
  emby_only_samples: string[]
  message: string
}

export async function fetchEmbyWebhookConfig() {
  const { data } = await http.get<EmbyWebhookConfig>('/library-admin/emby-webhook', SILENT)
  return data
}

export async function updateEmbyWebhookConfig(payload: Partial<{
  enabled: boolean
  token: string
  mode: string
  library_ids: string[]
  debounce_seconds: number
  dry_run: boolean
}>) {
  const { data } = await http.put<{ ok: boolean; config: EmbyWebhookConfig; enabled: boolean }>(
    '/library-admin/emby-webhook',
    payload,
    SILENT,
  )
  return data
}

export async function fetchEmbyDriftReport(sampleLimit = 20) {
  const { data } = await http.get<EmbyDriftReport>('/library-admin/emby-drift', {
    ...SILENT,
    params: { sample_limit: sampleLimit },
    timeout: ACTION_TIMEOUT_MS,
  })
  return data
}

export async function reconcileEmbyDrift(action: 'refresh_emby' | 'prune_stale_cache') {
  const { data } = await http.post<{
    ok: boolean
    action: string
    message: string
    refreshed_targets?: number
    failed_targets?: number
    pruned_scrape_items?: number
    pruned_monitor_records?: number
  }>('/library-admin/emby-drift/reconcile', { action }, { ...SILENT, timeout: ACTION_TIMEOUT_MS })
  return data
}
