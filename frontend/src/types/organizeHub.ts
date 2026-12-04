export type OrganizeStorageKind = 'cloud' | 'local'
export type OrganizeSourceKind = 'drama' | 'monitor'
export type OrganizeRecordStatus = 'success' | 'needs_confirm' | 'failed' | 'skipped'
export type ThoroughDeleteMode = 'record_only' | 'record_and_media' | 'thorough'

export interface OrganizeRecordItem {
  record_id: string
  raw_id: number
  source_kind: OrganizeSourceKind
  source_label: string
  task_id: number | null
  task_name: string
  run_id: number
  storage_kind: OrganizeStorageKind
  storage_label: string
  account_id: number | null
  account_name: string
  drive_type: string
  fid: string
  origin_name: string
  origin_path: string
  target_dir: string
  target_name: string
  target_path: string
  action: string
  status: OrganizeRecordStatus
  raw_status: string
  media_type: string
  title: string
  year: number | null
  season: number | null
  episode: number | null
  tmdb_id: number | null
  category: string
  file_size: number
  reason: string
  created_at: string | null
}

export interface OrganizeWorkGroup {
  work_key: string
  title: string
  year: number | null
  tmdb_id: number | null
  media_type: string
  category: string
  storage_kind: OrganizeStorageKind
  storage_label: string
  account_name: string
  drive_type: string
  item_count: number
  total_size: number
  needs_confirm_count: number
  failed_count: number
  latest_at: string | null
  source_labels: string[]
  record_ids: string[]
  target_dir: string
  sample_items: OrganizeRecordItem[]
}

export interface OrganizeRecordsCounts {
  all: number
  cloud: number
  local: number
  needs_confirm: number
  failed: number
  today: number
}

export interface OrganizeRecordsResponse {
  group_by: 'item' | 'work'
  total: number
  page: number
  page_size: number
  counts: OrganizeRecordsCounts
  accounts: string[]
  items: OrganizeRecordItem[]
  works: OrganizeWorkGroup[]
}

export interface ThoroughDeletePreviewResult {
  mode: ThoroughDeleteMode
  record_count: number
  cloud_files: Array<{ account_name: string; path: string; fid: string }>
  cloud_file_count: number
  local_files: string[]
  local_file_count: number
  strm_files: string[]
  strm_file_count: number
  related_tasks: Array<{ id: number; taskname: string; enabled: boolean; savepath: string }>
  warnings: string[]
}

export interface ThoroughDeleteExecuteResult {
  ok: boolean
  mode: ThoroughDeleteMode
  deleted_records: number
  deleted_cloud: number
  deleted_local: number
  deleted_strm: number
  cache_evicted: number
  paused_tasks: string[]
  errors: string[]
}

export interface ManualOrganizeItemInput {
  path?: string
  origin_path?: string
  name?: string
  origin_name?: string
  fid?: string
  record_id?: string
}

export interface ManualOrganizePayload {
  storage_kind: OrganizeStorageKind
  account_id?: number | null
  account_name?: string
  action: 'auto' | 'move' | 'rename' | 'hardlink' | 'symlink' | 'copy'
  target_root?: string
  media_type?: string
  title?: string
  year?: number | null
  season?: number | null
  episode?: number | null
  episode_offset?: string
  part?: string
  version_tag?: string
  tmdb_id?: number | null
  category?: string
  sync_strm?: boolean
  scrape_nfo?: boolean
  save_as_identify_word?: boolean
  identify_word_pattern?: string
  items: ManualOrganizeItemInput[]
}

export interface ManualOrganizePlanRow {
  fid: string
  record_id: string
  origin_name: string
  origin_path: string
  target_dir: string
  target_name: string
  target_path: string
  media_type: string
  title: string
  year: number | null
  season: number | null
  orig_episode: number | null
  episode: number | null
  conflict: boolean
  conflict_reason: string
  status?: 'success' | 'skipped' | 'failed'
  message?: string
}

export interface ManualOrganizePreviewResult {
  storage_kind: OrganizeStorageKind
  action: string
  total: number
  conflict_count: number
  items: ManualOrganizePlanRow[]
}

export interface ManualOrganizeApplyResult {
  ok: boolean
  storage_kind: OrganizeStorageKind
  action: string
  succeeded: number
  skipped: number
  failed: number
  results: ManualOrganizePlanRow[]
}

export interface StorageSourceItem {
  source_key: string
  storage_kind: OrganizeStorageKind
  account_id: number | null
  account_name: string
  drive_type: string
  label: string
  root_path: string
  runtime_status: string
  cached_entries: number
  cached_at: string | null
}

export interface StorageEntryItem {
  fid: string
  name: string
  path: string
  is_dir: boolean
  size: number
  updated_at: string | null
  children_count?: number | null
  from_cache: boolean
}

export interface StorageBrowseResponse {
  storage_kind: OrganizeStorageKind
  account_id?: number
  account_name?: string
  drive_type?: string
  path: string
  breadcrumbs: Array<{ name: string; path: string }>
  from_cache: boolean
  cached_at: string | null
  items: StorageEntryItem[]
}

export interface StorageSearchResponse {
  items: StorageEntryItem[]
  mode: string
  cloud_search_supported: boolean
  message: string
}
