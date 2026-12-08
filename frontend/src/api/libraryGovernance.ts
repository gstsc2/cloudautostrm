import { http } from '@/api/http'

// ---------------- B-1: 网盘媒体库重复去重 ----------------

export type DedupMatchMode = 'exact_hash' | 'same_work_same_size' | 'both'
export type DedupKeepStrategy = 'canonical_path' | 'oldest' | 'newest'

export interface LibraryDedupItem {
  id: number
  fid: string
  full_path: string
  parent_dir: string
  name: string
  size: number
  content_hash: string
  has_local_nfo: boolean
  recommended_keep: boolean
}

export interface LibraryDedupGroup {
  group_id: string
  account_id: number
  account_name: string
  drive_type: string
  match_kind: 'exact_hash' | 'same_work_same_size' | string
  match_label: string
  title: string
  size_bytes: number
  content_hash: string
  copy_count: number
  redundant_count: number
  reclaimable_bytes: number
  recommended_keep_id: number
  items: LibraryDedupItem[]
}

export interface LibraryDedupAccountSummary {
  account_id: number
  account_name: string
  drive_type: string
  scanned_files: number
  hashed_files: number
  unhashed_files: number
}

export interface LibraryDedupScanResult {
  ok: boolean
  mode: DedupMatchMode
  keep_strategy: DedupKeepStrategy
  root_path: string
  min_size_mb: number
  scanned_files: number
  hashed_files: number
  unhashed_files: number
  total_groups: number
  returned_groups: number
  truncated: boolean
  total_redundant_files: number
  total_reclaimable_bytes: number
  account_summaries: LibraryDedupAccountSummary[]
  groups: LibraryDedupGroup[]
  hint: string
  message: string
}

export interface LibraryDedupJob {
  job_id: string
  status: 'queued' | 'running' | 'completed' | 'partial' | 'paused' | string
  stage: string
  finished: boolean
  paused: boolean
  pause_requested?: boolean
  done: number
  total: number
  percent: number
  planned_reclaim_bytes?: number
  deleted_cloud: number
  failed: number
  reclaimed_bytes: number
  removed_strm: number
  removed_sidecars: number
  removed_dirs: number
  media_refreshed: boolean
  errors: string[]
  message: string
  created_at?: string
  updated_at?: string
}

export async function scanLibraryDedup(payload: {
  account_id?: number | null
  root_path?: string | null
  mode?: DedupMatchMode
  min_size_mb?: number
  keep_strategy?: DedupKeepStrategy
  limit_groups?: number
}) {
  const { data } = await http.post<LibraryDedupScanResult>('/library-governance/dedup/scan', payload, {
    timeout: 120000,
  })
  return data
}

export async function executeLibraryDedup(payload: {
  groups: Array<{ account_id: number; keep_id: number; delete_ids: number[] }>
  sync_strm?: boolean
}) {
  const { data } = await http.post<{ ok: boolean; job_id: string; job: LibraryDedupJob; message: string }>(
    '/library-governance/dedup/execute',
    payload,
  )
  return data
}

export async function fetchLibraryDedupJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.get<{ ok: boolean; job: LibraryDedupJob | null }>(
    `/library-governance/dedup/jobs/${encodeURIComponent(jobId)}`,
    { headers: { 'X-Silent-Toast': '1' }, signal },
  )
  return data
}

export async function pauseLibraryDedupJob(jobId: string) {
  const { data } = await http.post<{ ok: boolean; job: LibraryDedupJob; message: string }>(
    `/library-governance/dedup/jobs/${encodeURIComponent(jobId)}/pause`,
  )
  return data
}

// ---------------- B-2: 蓝光原盘（BDMV / .iso / 4K 蓝光封装电影）识别与迁移 ----------------

export interface BlurayDiscItem {
  item_key: string
  account_id: number
  account_name: string
  drive_type: string
  supports_move: boolean
  kind: 'bdmv_dir' | 'iso_dir' | 'iso_file' | 'remux_dir' | 'remux_file' | string
  kind_label: string
  move_unit: 'dir' | 'file'
  move_unit_label: string
  row_id: number
  source_fid: string
  source_path: string
  dest_parent_dir: string
  dest_path: string
  title: string
  size_bytes: number
  file_count: number
  matching_sidecar_count?: number
  matched_keyword?: string
  has_certificate: boolean
  has_m2ts: boolean
  conflict: boolean
  conflict_note: string
}

export interface BlurayScanResult {
  ok: boolean
  source_root: string
  target_dir: string
  include_bdmv: boolean
  include_iso: boolean
  include_remux_video?: boolean
  min_iso_size_mb: number
  min_video_size_gb?: number
  video_keywords?: string
  move_matching_sidecars?: boolean
  total_found: number
  returned_count: number
  truncated: boolean
  bdmv_count: number
  iso_count: number
  remux_video_count?: number
  movable_count: number
  unsupported_count: number
  skipped_already_in_target: number
  skipped_unsafe_root: number
  total_bytes: number
  items: BlurayDiscItem[]
  message: string
}

export interface BlurayMigrateJob {
  job_id: string
  target_dir: string
  status: 'queued' | 'running' | 'completed' | 'partial' | 'paused' | string
  stage: string
  finished: boolean
  paused: boolean
  pause_requested?: boolean
  done: number
  total: number
  percent: number
  moved: number
  sidecars_moved?: number
  skipped: number
  failed: number
  moved_bytes: number
  strm_updated: number
  media_refreshed: boolean
  errors: string[]
  message: string
  created_at?: string
  updated_at?: string
}

export async function scanBlurayDiscs(payload: {
  account_id?: number | null
  source_root?: string | null
  target_dir: string
  include_bdmv?: boolean
  include_iso?: boolean
  include_remux_video?: boolean
  min_iso_size_mb?: number
  min_video_size_gb?: number
  video_keywords?: string
  move_matching_sidecars?: boolean
  limit?: number
}) {
  const { data } = await http.post<BlurayScanResult>('/library-governance/bluray/scan', payload, {
    timeout: 120000,
  })
  return data
}

export async function executeBlurayMigrate(payload: {
  target_dir: string
  items: Array<{
    account_id: number
    source_path: string
    source_fid: string
    move_unit: 'dir' | 'file'
    dest_parent_dir?: string | null
    size_bytes?: number
  }>
  conflict_policy?: 'skip'
  sync_strm?: boolean
  move_matching_sidecars?: boolean
}) {
  const { data } = await http.post<{ ok: boolean; job_id: string; job: BlurayMigrateJob; message: string }>(
    '/library-governance/bluray/execute',
    payload,
  )
  return data
}

export async function fetchBlurayMigrateJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.get<{ ok: boolean; job: BlurayMigrateJob | null }>(
    `/library-governance/bluray/jobs/${encodeURIComponent(jobId)}`,
    { headers: { 'X-Silent-Toast': '1' }, signal },
  )
  return data
}

export async function pauseBlurayMigrateJob(jobId: string) {
  const { data } = await http.post<{ ok: boolean; job: BlurayMigrateJob; message: string }>(
    `/library-governance/bluray/jobs/${encodeURIComponent(jobId)}/pause`,
  )
  return data
}
