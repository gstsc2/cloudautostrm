import { http } from '@/api/http'
import type {
  DriveBrowseResponse,
  FlushPendingQualityWaitResponse,
  MagicRegexResponse,
  RepairBannedTasksResponse,
  SharePreviewBatchPayload,
  SharePreviewBatchResponse,
  SharePreviewResponse,
  SlotCutoverConfirmIn,
  SlotCutoverConfirmOut,
  SlotCutoverPreviewOut,
  SlotCutoverRollbackIn,
  SlotCutoverRollbackOut,
  SlotCutoverStatusOut,
  StopCompletedDramaTasksResponse,
  TaskExecutionItem,
  TaskItem,
  TaskSchedulerSetting,
  TaskShareUrlsCheckResponse,
} from '@/types/tasks'
import { detectDriveTypeByUrl } from '@/utils/driveType'

export async function fetchTasks() {
  const { data } = await http.get<TaskItem[]>('/tasks')
  return data
}

// The dialog translates failures locally. Never show raw verification codes in a global toast.
const cutoverHeaders = { 'X-Silent-Toast': '1' }

function cutoverKey() {
  // Local HTTP installations may have getRandomValues but no randomUUID.
  return crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)),
    byte => byte.toString(16).padStart(2, '0')).join('')
}

export async function fetchSlotCutoverPreview(taskId: number, signal?: AbortSignal) {
  const { data } = await http.get<SlotCutoverPreviewOut>(`/tasks/${taskId}/slot-cutover/preview`, {
    signal, headers: cutoverHeaders,
  })
  return data
}

export async function fetchSlotCutoverStatus(taskId: number, signal?: AbortSignal) {
  const { data } = await http.get<SlotCutoverStatusOut>(`/tasks/${taskId}/slot-cutover/status`, {
    signal, headers: cutoverHeaders,
  })
  return data
}

export async function confirmSlotCutover(taskId: number, input: Omit<SlotCutoverConfirmIn, 'idempotency_key'>) {
  const { data } = await http.post<SlotCutoverConfirmOut>(`/tasks/${taskId}/slot-cutover/confirm`, {
    task_uid: input.task_uid,
    preview_token: input.preview_token,
    expected_binding_version: input.expected_binding_version,
    expected_route_epoch: input.expected_route_epoch,
    idempotency_key: cutoverKey(),
  }, { headers: cutoverHeaders })
  return data
}

export async function rollbackSlotCutover(taskId: number, input: Omit<SlotCutoverRollbackIn, 'idempotency_key'>) {
  const { data } = await http.post<SlotCutoverRollbackOut>(`/tasks/${taskId}/slot-cutover/rollback`, {
    task_uid: input.task_uid,
    expected_route_epoch: input.expected_route_epoch,
    idempotency_key: cutoverKey(),
  }, { headers: cutoverHeaders })
  return data
}

export async function syncDramaSavepathSnapshots() {
  const { data } = await http.post('/tasks/drama/savepath-snapshots/sync')
  return data
}

export async function createTask(payload: {
  task_uid?: string | null
  task_type: string
  taskname: string
  shareurl: string
  shareurls?: string[]
  savepath: string
  sync_task_uids?: string[]
  pattern?: string | null
  replace?: string | null
  enddate?: string | null
  ignore_extension?: boolean
  sort_index?: number | null
  startfid?: string | null
  account_name?: string | null
  update_subdir?: string | null
  tmdb_id?: number | null
  tmdb_media_type?: string | null
  enabled?: boolean
  addition?: Record<string, any>
  extra?: Record<string, any>
}) {
  const { data } = await http.post<TaskItem>('/tasks', payload, { headers: { 'X-Silent-Toast': '1' } })
  return data
}

export async function updateTask(
  taskId: number,
  payload: Partial<{
    task_type: string
    taskname: string
    shareurl: string
    shareurls: string[]
    savepath: string
    sync_task_uids: string[]
    pattern: string | null
    replace: string | null
    enddate: string | null
    ignore_extension: boolean
    sort_index: number | null
    startfid: string | null
    account_name: string | null
    update_subdir: string | null
    tmdb_id: number | null
    tmdb_media_type: string | null
    enabled: boolean
    addition: Record<string, any>
    extra: Record<string, any>
  }>,
) {
  const { data } = await http.patch<TaskItem>(`/tasks/${taskId}`, payload, { headers: { 'X-Silent-Toast': '1' } })
  return data
}

export async function setTaskStatus(taskId: number, enabled: boolean) {
  const { data } = await http.patch<TaskItem>(`/tasks/${taskId}/status`, { enabled })
  return data
}

export async function runTask(taskId: number) {
  const { data } = await http.post<TaskExecutionItem>(`/tasks/${taskId}/run`)
  return data
}

export async function flushTaskPendingQualityWait(taskId: number) {
  const { data } = await http.post<FlushPendingQualityWaitResponse>(
    `/tasks/${taskId}/quality/flush-pending`,
    null,
    { timeout: 120000, headers: { 'X-Silent-Toast': '1' } },
  )
  return data
}

export async function deleteTask(taskId: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/tasks/${taskId}`)
  return data
}

export async function cloneTask(taskId: number) {
  const { data } = await http.post<TaskItem>(`/tasks/${taskId}/clone`)
  return data
}

export async function fetchTaskSchedulerSetting() {
  const { data } = await http.get<TaskSchedulerSetting>('/tasks/scheduler')
  return data
}

export async function fetchMagicRegex() {
  const { data } = await http.get<MagicRegexResponse>('/tasks/magic-regex')
  return data
}

export async function updateTaskSchedulerSetting(payload: Partial<TaskSchedulerSetting>) {
  const { data } = await http.patch<TaskSchedulerSetting>('/tasks/scheduler', payload)
  return data
}

export async function previewShare(payload: {
  shareurl: string
  passcode?: string | null
  pwd?: string | null
  account_name?: string | null
  pdir_fid?: string | null
  dir_path?: string | null
  max_items?: number
  taskname?: string
  pattern?: string | null
  replace?: string | null
  sort_index?: number | null
  savepath?: string | null
  ignore_extension?: boolean | null
  update_subdir?: string | null
  startfid?: string | null
  tmdb_id?: number | null
  tmdb_media_type?: string | null
  variety_episode_mode?: string | null
  variety_extra_policy?: string | null
  custom_naming_template_id?: string | null
  exclude_keywords?: string[] | string | null
  tmdb_season_skip_unmatched?: boolean
  allow_archives?: boolean
}, signal?: AbortSignal) {
  const { data } = await http.post<SharePreviewResponse>('/tasks/share/preview', payload, { signal })
  return data
}

export async function previewShareBatch(payload: SharePreviewBatchPayload) {
  const accountName = payload.account_name ?? null
  const shareurls = (payload.shareurls || []).map((x) => String(x || '').trim()).filter(Boolean)
  if (!shareurls.length) return { items: [] }
  const limit = 50

  const postOnce = async (batch: string[]) => {
    const { data } = await http.post<SharePreviewBatchResponse>(
      '/tasks/share/preview-batch',
      {
        shareurls: batch,
        account_name: accountName,
        ...(payload.identify !== undefined ? { identify: payload.identify } : {}),
        ...(payload.allow_ai ? { allow_ai: true } : {}),
      },
      { headers: { 'X-Retryable': '1' } },
    )
    return data
  }

  const chunk = <T,>(items: T[], size: number) => {
    const out: T[][] = []
    for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size))
    return out
  }

  const mergeByInputOrder = (items: SharePreviewBatchResponse['items']) => {
    const mapping = new Map<string, (typeof items)[number]>()
    for (const it of items || []) {
      const url = String((it as any)?.shareurl || '').trim()
      if (!url || mapping.has(url)) continue
      mapping.set(url, it)
    }
    const ordered: (typeof items)[number][] = []
    for (const url of shareurls) {
      const it = mapping.get(url)
      if (it) ordered.push(it)
    }
    return ordered
  }

  if (shareurls.length <= limit) {
    const out = await postOnce(shareurls)
    return { items: mergeByInputOrder(out.items || []) }
  }

  if (accountName) {
    const merged: SharePreviewBatchResponse['items'] = []
    for (const part of chunk(shareurls, limit)) {
      const out = await postOnce(part)
      merged.push(...(out.items || []))
    }
    return { items: mergeByInputOrder(merged) }
  }

  const groups = new Map<string, string[]>()
  for (const url of shareurls) {
    const dt = detectDriveTypeByUrl(url) || 'unknown'
    const list = groups.get(dt) || []
    list.push(url)
    groups.set(dt, list)
  }

  const all = await Promise.all(
    [...groups.values()].map(async (urls) => {
      const merged: SharePreviewBatchResponse['items'] = []
      for (const part of chunk(urls, limit)) {
        const out = await postOnce(part)
        merged.push(...(out.items || []))
      }
      return merged
    }),
  )

  return { items: mergeByInputOrder(all.flat()) }
}

export async function browseDrive(payload: { dir_path: string; account_name?: string | null; shareurl?: string | null; max_items?: number }) {
  const { data } = await http.post<DriveBrowseResponse>('/tasks/drive/browse', payload)
  return data
}

export async function mkdirDrive(payload: { dir_path: string; account_name?: string | null; shareurl?: string | null }) {
  const { data } = await http.post<{ account_name: string; dir_path: string; response: Record<string, any> }>('/tasks/drive/mkdir', payload)
  return data
}

export async function repairBannedDramaTasks() {
  const { data } = await http.post<RepairBannedTasksResponse>('/tasks/repair-banned', null, { headers: { 'X-Silent-Toast': '1' } })
  return data
}

export async function checkTaskShareUrls(taskId: number, shareurls?: string[]) {
  const urls = (shareurls || []).map((x) => String(x || '').trim()).filter(Boolean)
  const { data } = await http.post<TaskShareUrlsCheckResponse>(
    `/tasks/${taskId}/shareurls/check`,
    { shareurls: urls.length ? urls : null },
    { timeout: 120000, headers: { 'X-Silent-Toast': '1' } },
  )
  return data
}

export async function activateTaskShareUrl(taskId: number, shareurl: string) {
  const { data } = await http.post<TaskItem>(`/tasks/${taskId}/shareurls/activate`, { shareurl }, { headers: { 'X-Silent-Toast': '1' } })
  return data
}

export async function stopCompletedDramaTasks() {
  const { data } = await http.post<StopCompletedDramaTasksResponse>('/tasks/drama/stop-completed', null, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function runAllDramaTasks() {
  const { data } = await http.post('/tasks/run-all')
  return data
}

export async function batchDramaTasksAction(action: 'enable' | 'pause' | 'delete', taskIds: number[]) {
  const { data } = await http.post<{
    ok: boolean
    action: string
    ok_ids: number[]
    failed: Array<{ id: number; error: string }>
    total: number
  }>('/tasks/batch', { action, task_ids: taskIds }, { headers: { 'X-Silent-Toast': '1' } })
  return data
}

export type TaskExecutionLogEntry = {
  id: number
  seq: number
  ts: string
  kind: string
  level: string
  stage?: string | null
  message: string
  data_json?: string | null
}

export type TaskExecutionFileItem = {
  id: number
  execution_id: number
  task_id: number
  origin_name: string
  target_name?: string | null
  saved_fid?: string | null
  relative_dir?: string | null
  file_size: number
  status: string
  reason?: string | null
  created_at: string
}

export async function fetchTaskExecutions(taskId: number, limit = 20) {
  const { data } = await http.get<TaskExecutionItem[]>(`/tasks/${taskId}/executions`, {
    params: { limit },
  })
  return data
}

export async function fetchTaskExecutionLogs(executionId: number, params?: { level?: string; limit?: number }) {
  const { data } = await http.get<TaskExecutionLogEntry[]>(`/infra/task-executions/${executionId}/logs`, {
    params: { limit: params?.limit ?? 300, level: params?.level || undefined, auto_backfill: true },
  })
  return data
}

export async function fetchTaskExecutionFiles(executionId: number, params?: { status?: string; limit?: number }) {
  const { data } = await http.get<TaskExecutionFileItem[]>(`/infra/task-executions/${executionId}/files`, {
    params: { limit: params?.limit ?? 200, status: params?.status || undefined },
  })
  return data
}

export { fetchTaskSuggestions } from '@/api/resourceSearch'
