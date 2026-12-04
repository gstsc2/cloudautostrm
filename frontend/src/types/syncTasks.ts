export type SyncEndpointType = 'local' | 'openlist' | 'netdisk'

export type SyncMode = 'one_way' | 'two_way'

export type SyncEndpoint = {
  type: SyncEndpointType
  path: string
  account_id?: number | null
  account_name?: string | null
  drive_type?: string | null
}

export type SyncStrategy = {
  overwrite: boolean
  one_way_delete_extras: boolean
  force_refresh: boolean
  concurrency: number
  request_interval_seconds: number
  openlist_copy_batch_size: number
  auto_wash?: boolean
  delete_source_after_sync?: boolean
  fake_ext?: string
  force_wash_md5?: boolean
  only_paths?: string[] | null
}

export type SyncLatestExecutionSummary = {
  id: number
  status: string
  stage?: string | null
  started_at?: string | null
  finished_at?: string | null
  total_files: number
  done_files: number
  copied_files: number
  deleted_files: number
  skipped_files: number
  failed_files: number
  total_bytes: number
  done_bytes: number
  source_deleted_files?: number
  message?: string | null
}

export type SyncExecutionItem = {
  id: number
  sync_task_id: number
  status: string
  started_at: string
  finished_at?: string | null
  stage?: string | null
  run_log?: string | null
  stats: Record<string, any>
  message?: string | null
  cancel_requested_at?: string | null
  cancel_requested_by?: number | null
  cancel_message?: string | null
}

export type SyncExecutionFileItem = {
  id: number
  sync_execution_id: number
  path: string
  action: string
  status: string
  size?: number | null
  message?: string | null
  updated_at: string
  created_at: string
}

export type SyncExecutionFilePage = {
  items: SyncExecutionFileItem[]
  total: number
  offset: number
  limit: number
}

export type SyncTaskItem = {
  id: number
  uid: string
  name: string
  enabled: boolean
  source: SyncEndpoint
  target: SyncEndpoint
  mode: SyncMode
  strategy: SyncStrategy
  drama_task_uids?: string[]
  addition?: Record<string, any>
  is_running?: boolean
  running_execution_id?: number | null
  latest_execution?: SyncLatestExecutionSummary | null
  created_at: string
  updated_at: string
}
