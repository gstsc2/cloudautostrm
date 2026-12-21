import { http } from '@/api/http'
import type {
  ManualOrganizeApplyResult,
  ManualOrganizeJobSnapshot,
  ManualOrganizeOptionsResponse,
  ManualOrganizePayload,
  ManualOrganizePreviewResult,
  ManualOrganizeStateResponse,
  ManualScrapePayload,
  ManualScrapeResult,
  OrganizeBatchItem,
  OrganizeBatchRollbackResult,
  OrganizeRecordsResponse,
  OrganizeWorkItemsResponse,
  StorageBrowseResponse,
  StorageSearchResponse,
  StorageSourceItem,
  ThoroughDeleteExecuteResult,
  ThoroughDeleteMode,
  ThoroughDeletePreviewResult,
} from '@/types/organizeHub'

const SILENT = { headers: { 'X-Silent-Toast': '1' } }

export async function fetchOrganizeRecords(
  params: {
    q?: string
    storage?: 'all' | 'cloud' | 'local'
    account_name?: string
    source?: 'all' | 'drama' | 'monitor'
    status?: 'all' | 'success' | 'needs_confirm' | 'failed' | 'skipped' | 'today'
    identify_source?: 'all' | 'ai' | 'ai_hit' | 'ai_miss' | 'tmdb' | 'rule' | 'manual'
    group_by?: 'item' | 'work'
    page?: number
    page_size?: number
  },
  signal?: AbortSignal,
) {
  const { data } = await http.get<OrganizeRecordsResponse>('/organize-hub/records', { ...SILENT, params, signal })
  return data
}

export async function fetchOrganizeWorkItems(workKey: string, limit = 500, signal?: AbortSignal) {
  const { data } = await http.get<OrganizeWorkItemsResponse>('/organize-hub/records/work-items', {
    ...SILENT,
    params: { work_key: workKey, limit },
    signal,
  })
  return data
}

export async function previewRecordDelete(
  payload: { record_ids: string[]; mode: ThoroughDeleteMode },
  signal?: AbortSignal,
) {
  const { data } = await http.post<ThoroughDeletePreviewResult>('/organize-hub/records/delete-preview', payload, {
    ...SILENT,
    signal,
  })
  return data
}

export async function executeRecordDelete(payload: {
  record_ids: string[]
  mode: ThoroughDeleteMode
  pause_related_tasks: boolean
  allow_permanent_delete?: boolean
}) {
  const { data } = await http.post<ThoroughDeleteExecuteResult>('/organize-hub/records/delete', payload, SILENT)
  return data
}

export async function ignoreOrganizeRecords(recordIds: string[]) {
  const { data } = await http.post<{ ok: boolean; ignored: number; skipped: number }>(
    '/organize-hub/records/ignore',
    { record_ids: recordIds },
    SILENT,
  )
  return data
}

export async function fetchManualOrganizeOptions() {
  const { data } = await http.get<ManualOrganizeOptionsResponse>('/organize-hub/manual-organize/options', SILENT)
  return data
}

export async function previewManualOrganize(payload: ManualOrganizePayload) {
  const { data } = await http.post<ManualOrganizePreviewResult>('/organize-hub/manual-organize/preview', payload, {
    ...SILENT,
    timeout: 60000,
  })
  return data
}

export async function applyManualOrganize(payload: ManualOrganizePayload) {
  const { data } = await http.post<ManualOrganizeApplyResult>('/organize-hub/manual-organize/apply', payload, {
    ...SILENT,
    timeout: 180000,
  })
  return data
}

export async function fetchManualOrganizeState() {
  const { data } = await http.get<ManualOrganizeStateResponse>('/organize-hub/manual-organize/state', SILENT)
  return data
}

export async function fetchManualOrganizeJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.get<ManualOrganizeJobSnapshot>(
    `/organize-hub/manual-organize/jobs/${encodeURIComponent(jobId)}`,
    { ...SILENT, signal },
  )
  return data
}

export async function cancelManualOrganizeJob(jobId: string) {
  const { data } = await http.post<ManualOrganizeJobSnapshot>(
    `/organize-hub/manual-organize/jobs/${encodeURIComponent(jobId)}/cancel`,
    {},
    SILENT,
  )
  return data
}

export async function fetchOrganizeBatches(limit = 30) {
  const { data } = await http.get<{ items: OrganizeBatchItem[]; total: number }>('/organize-hub/manual-organize/batches', {
    params: { limit },
    ...SILENT,
  })
  return data
}

export async function rollbackOrganizeBatch(batchId: number) {
  const { data } = await http.post<OrganizeBatchRollbackResult>(
    `/organize-hub/manual-organize/batches/${batchId}/rollback`,
    {},
    { ...SILENT, timeout: 120000 },
  )
  return data
}

export async function runManualScrape(payload: ManualScrapePayload) {
  const { data } = await http.post<ManualScrapeResult>('/organize-hub/manual-scrape', payload, {
    ...SILENT,
    timeout: 180000,
  })
  return data
}

export async function fetchStorageSources() {
  const { data } = await http.get<{ sources: StorageSourceItem[] }>('/organize-hub/files/sources')
  return data.sources
}

export async function browseStorageDir(
  params: {
    source_key: string
    path?: string
    refresh?: boolean
    intent?: 'browse' | 'dir_picker' | 'pre_write'
  },
  signal?: AbortSignal,
) {
  const { data } = await http.get<StorageBrowseResponse>('/organize-hub/files/browse', {
    params,
    ...SILENT,
    timeout: params.refresh ? 60000 : 25000,
    signal,
  })
  return data
}

export async function searchStorageFiles(
  params: {
    source_key: string
    path?: string
    q: string
    case_sensitive?: boolean
    cloud_live?: boolean
  },
  signal?: AbortSignal,
) {
  const { data } = await http.get<StorageSearchResponse>('/organize-hub/files/search', {
    params,
    ...SILENT,
    timeout: params.cloud_live ? 45000 : 20000,
    signal,
  })
  return data
}

export async function mkdirInStorage(payload: { source_key: string; parent_path: string; name: string }) {
  const { data } = await http.post<{ ok: boolean; path: string }>('/organize-hub/files/mkdir', payload, SILENT)
  return data
}

export async function renameInStorage(payload: { source_key: string; path: string; fid?: string; new_name: string }) {
  const { data } = await http.post<{ ok: boolean; path: string }>('/organize-hub/files/rename', payload, SILENT)
  return data
}

export async function evictGhostCache(payload: { source_key: string; path: string }) {
  const { data } = await http.post<{ ok: boolean; evicted: number }>('/organize-hub/files/evict-ghost', payload, SILENT)
  return data
}

export async function previewStorageDelete(
  payload: {
    source_key: string
    items: Array<{ path: string; name?: string; fid?: string; is_dir?: boolean }>
    mode: ThoroughDeleteMode
  },
  signal?: AbortSignal,
) {
  const { data } = await http.post<ThoroughDeletePreviewResult>('/organize-hub/files/delete-preview', payload, {
    ...SILENT,
    signal,
  })
  return data
}

export async function executeStorageDelete(payload: {
  source_key: string
  items: Array<{ path: string; name?: string; fid?: string; is_dir?: boolean }>
  mode: ThoroughDeleteMode
  pause_related_tasks: boolean
  allow_permanent_delete?: boolean
}) {
  const { data } = await http.post<ThoroughDeleteExecuteResult>('/organize-hub/files/delete', payload, SILENT)
  return data
}

export interface LibraryStatusEntry {
  tmdb_id: number
  media_type: 'movie' | 'tv'
  title: string
  storage_label: string
  target_dir: string
  category: string
  item_count: number
}

export interface TrackingStatusEntry {
  task_id: number
  taskname: string
  enabled: boolean
  savepath: string
  account_name: string
}

export interface LibraryStatusIndexResponse {
  in_library: Record<string, LibraryStatusEntry>
  tracking: Record<string, TrackingStatusEntry>
  in_library_count: number
  tracking_count: number
}

export async function fetchLibraryStatusIndex() {
  const { data } = await http.get<LibraryStatusIndexResponse>('/organize-hub/library-index', SILENT)
  return data
}
