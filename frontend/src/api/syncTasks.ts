import { http } from '@/api/http'
import type { PathBrowseResponse } from '@/types/pathBrowse'
import type { DriveBrowseResponse } from '@/types/tasks'
import type { SyncExecutionFilePage, SyncExecutionItem, SyncTaskItem } from '@/types/syncTasks'

export async function fetchSyncTasks() {
  const { data } = await http.get<SyncTaskItem[]>('/sync-tasks')
  return data
}

export async function createSyncTask(payload: {
  name: string
  enabled: boolean
  source: { type: string; path: string; account_id?: number | null }
  target: { type: string; path: string; account_id?: number | null }
  mode: string
  strategy: Record<string, any>
  drama_task_uids?: string[]
  addition?: Record<string, any>
}) {
  const { data } = await http.post<SyncTaskItem>('/sync-tasks', payload, { headers: { 'X-Silent-Toast': '1' } })
  return data
}

export async function updateSyncTask(
  syncTaskId: number,
  payload: Partial<{
    name: string
    enabled: boolean
    source: { type: string; path: string; account_id?: number | null }
    target: { type: string; path: string; account_id?: number | null }
    mode: string
    strategy: Record<string, any>
    drama_task_uids: string[]
    addition: Record<string, any>
  }>,
) {
  const { data } = await http.patch<SyncTaskItem>(`/sync-tasks/${syncTaskId}`, payload, { headers: { 'X-Silent-Toast': '1' } })
  return data
}

export async function deleteSyncTask(syncTaskId: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/sync-tasks/${syncTaskId}`)
  return data
}

export async function fetchSyncExecutions(syncTaskId: number) {
  const { data } = await http.get<SyncExecutionItem[]>(`/sync-tasks/${syncTaskId}/executions`)
  return data
}

export async function fetchSyncExecutionLatest(syncTaskId: number, payload?: { max_log_chars?: number; min_started_at?: string }) {
  const max_log_chars = payload?.max_log_chars != null ? Number(payload.max_log_chars) : 0
  const params: Record<string, any> = {}
  if (max_log_chars > 0) params.max_log_chars = max_log_chars
  if (payload?.min_started_at) params.min_started_at = String(payload.min_started_at)
  const { data } = await http.get<SyncExecutionItem | null>(`/sync-tasks/${syncTaskId}/executions/latest`, { params })
  return data
}

export async function fetchSyncExecutionFiles(syncTaskId: number, executionId: number, payload?: { offset?: number; limit?: number }) {
  const offset = Number(payload?.offset || 0) || 0
  const limit = Number(payload?.limit || 500) || 500
  const { data } = await http.get<SyncExecutionFilePage>(`/sync-tasks/${syncTaskId}/executions/${executionId}/files`, { params: { offset, limit } })
  return data
}

export async function runSyncTask(syncTaskId: number, payload?: { strategy?: Record<string, any> } | null) {
  const { data } = await http.post<SyncExecutionItem>(`/sync-tasks/${syncTaskId}/run`, payload || {})
  return data
}

export async function cancelSyncExecution(syncTaskId: number, executionId: number, payload?: { message?: string | null } | null) {
  const { data } = await http.post<SyncExecutionItem>(`/sync-tasks/${syncTaskId}/executions/${executionId}/cancel`, payload || {})
  return data
}

export async function browseLocalSync(payload: { path: string; max_items?: number }) {
  const { data } = await http.post<PathBrowseResponse>('/sync-tasks/local/browse', payload)
  return data
}

export async function browseNetdiskSync(payload: {
  dir_path: string
  account_name?: string | null
  shareurl?: string | null
  max_items?: number
}) {
  const { data } = await http.post<DriveBrowseResponse>('/sync-tasks/netdisk/browse', payload)
  return data
}

export async function browseDriveAccountFiles(accountId: number, path: string, useCache = false) {
  const { data } = await http.get<{
    ok: boolean
    account_id: number
    account_name: string
    drive_type: string
    path: string
    items: Array<{ fid: string; name: string; path: string; is_dir: boolean; size?: number | null; updated_at?: any }>
  }>(`/drive-accounts/${accountId}/files`, {
    params: { path: path || '/', use_cache: useCache },
  })
  return data
}
