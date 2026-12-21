import type { TaskItem } from '@/types/tasks'
import { http } from '@/api/http'
import type { OutboundProbesStats } from '@/api/diagnostics'

// ---------------- F-037 Operation Logs ----------------
export interface OperationLogItem {
  id: number
  module: string
  action: string
  status: string
  trigger: string | null
  target_type: string | null
  target_id: string | null
  target_name: string | null
  summary: string | null
  message?: string | null
  detail?: unknown
  error_message?: string | null
  duration_ms: number
  created_at: string
  finished_at: string | null
}

export interface OperationLogEntry {
  id: number
  seq: number
  level: string
  message: string
  created_at: string
}

export interface OperationLogDetail extends OperationLogItem {
  detail?: unknown
  entries: OperationLogEntry[]
}

export interface OperationLogModuleOption {
  code: string
  label: string
}

export interface OperationLogListResult {
  total: number
  page: number
  page_size: number
  modules: string[]
  module_options?: OperationLogModuleOption[]
  items: OperationLogItem[]
}

export interface OperationLogSummaryResult {
  hours: number
  total: number
  by_module: Record<string, number>
  by_status: Record<string, number>
  failed_new?: number
  acked_until_id?: number
  acked_at?: string | null
}

export interface OperationLogAckState {
  key: string
  until_id: number
  until_at: string | null
}

export interface OperationLogAckResult extends OperationLogAckState {
  ok: boolean
}

export interface RunningOperationProgress {
  stage?: string
  done?: number
  total?: number
  message?: string
}

export interface RunningOperationItem {
  id: string
  source: string
  module: string
  module_label: string
  action: string
  name: string
  started_at: string | null
  elapsed_ms: number
  stage: string
  progress: RunningOperationProgress | string | null
  progress_text?: string | null
  stale: boolean
  stoppable: boolean
  stop_target: string | null
}

export interface RunningOperationsResult {
  as_of: string
  running_count: number
  items: RunningOperationItem[]
}

export async function fetchRunningOperations(signal?: AbortSignal) {
  const { data } = await http.get<RunningOperationsResult>('/operation-logs/running', { signal })
  return data
}

export async function fetchOperationLogs(params?: {
  module?: string
  action?: string
  status?: string
  target_id?: string
  q?: string
  hours?: number
  page?: number
  page_size?: number
}) {
  const { data } = await http.get<OperationLogListResult>('/operation-logs', { params })
  return data
}

export async function fetchOperationLogsSummary(hours = 24) {
  const { data } = await http.get<OperationLogSummaryResult>('/operation-logs/summary', { params: { hours } })
  return data
}

export async function fetchOperationLogsAckState() {
  const { data } = await http.get<OperationLogAckState>('/operation-logs/ack-state')
  return data
}

export async function ackOperationLogs(untilId?: number, options?: { silentToast?: boolean }) {
  const headers: Record<string, string> = {}
  if (options?.silentToast) headers['X-Silent-Toast'] = '1'
  const body = untilId != null ? { until_id: untilId } : {}
  const { data } = await http.post<OperationLogAckResult>('/operation-logs/ack', body, { headers })
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent('cloudautostrm:oplogs-acked', { detail: data }))
  }
  return data
}

// ---------------- F-055 Outbound Proxy ----------------
export interface OutboundProxyConfig {
  enabled: boolean
  url: string
  username: string
  password: string
  has_password: boolean
  scope: string[]
  no_proxy: string[]
  timeout_s: number
  allowed_scopes: string[]
}

export interface OutboundProxyTestResult {
  ok: boolean
  mode: 'proxy' | 'direct'
  proxy_url_masked?: string
  egress_ip: string
  latency_ms: number
  error_code?: string
  error?: string
  message: string
}

export async function fetchOutboundProxy() {
  const { data } = await http.get<OutboundProxyConfig>('/outbound/proxy')
  return data
}

export async function saveOutboundProxy(payload: Partial<OutboundProxyConfig>) {
  const { data } = await http.put<OutboundProxyConfig>('/outbound/proxy', payload)
  return data
}

export async function testOutboundProxy(payload?: {
  enabled?: boolean
  url?: string
  username?: string
  password?: string
  timeout_s?: number
}) {
  const { data } = await http.post<OutboundProxyTestResult>('/outbound/proxy/test', payload || {})
  return data
}

// ---------------- F-057 STRM Prefix Audit & Rewrite ----------------
export interface StrmPrefixAuditEntry {
  base: string
  count: number
  sample_paths: string[]
}

export interface StrmPrefixAuditResult {
  root_dir: string
  total_files: number
  invalid_files: number
  entries: StrmPrefixAuditEntry[]
  configured_prefix: string
  mismatch: boolean
  truncated?: boolean
  full_scan?: boolean
  cancelled?: boolean
}

export interface StrmPrefixAuditJobSnap {
  ok?: boolean
  async?: boolean
  job_id: string
  status: string
  finished: boolean
  stage?: string
  done?: number
  total?: number
  message?: string
  error?: string | null
  cancel_requested?: boolean
  result?: StrmPrefixAuditResult | null
}

export interface StrmRewriteResult {
  ok: boolean
  dry_run: boolean
  root_dir: string
  new_prefix: string
  old_prefix?: string | null
  scanned: number
  changed: number
  unchanged: number
  skipped: Array<{ path: string; reason: string }>
  samples: Array<{ path: string; before: string; after: string }>
  backup_path?: string | null
  applied_to_config?: boolean
  message: string
}

export async function fetchStrmPrefixAudit(force = false) {
  const { data } = await http.get<StrmPrefixAuditResult>('/dl302/strm/prefix-audit', {
    params: force ? { refresh: 1 } : undefined,
  })
  return data
}

export async function startStrmPrefixAuditJob() {
  const { data } = await http.post<StrmPrefixAuditJobSnap>('/dl302/strm/prefix-audit/jobs')
  return data
}

export async function fetchStrmPrefixAuditJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.get<StrmPrefixAuditJobSnap>(`/dl302/strm/prefix-audit/jobs/${encodeURIComponent(jobId)}`, {
    signal,
  })
  return data
}

export async function cancelStrmPrefixAuditJob(jobId: string) {
  const { data } = await http.post<StrmPrefixAuditJobSnap>(`/dl302/strm/prefix-audit/jobs/${encodeURIComponent(jobId)}/cancel`)
  return data
}

export async function rewriteStrmPrefix(payload: {
  new_prefix: string
  old_prefix?: string | null
  dry_run: boolean
  backup: boolean
  apply_to_config: boolean
}) {
  const { data } = await http.post<StrmRewriteResult>('/dl302/strm/rewrite-prefix', payload)
  return data
}

// ---------------- F-060 STRM Full / Incremental Sync ----------------
export interface StrmSyncStateItem {
  account_id: number
  account_name: string
  root_dir: string
  last_full_at: string | null
  last_incremental_at: string | null
  last_mode: string | null
  last_result: Record<string, any>
  last_error: string | null
  updated_at: string | null
}

export interface StrmSyncStateResult {
  root_dir: string
  running: boolean
  states: StrmSyncStateItem[]
}

export interface StrmSyncIntegrityReport {
  complete: boolean
  expected_candidates: number
  generated_strm_files: number
  missing_count: number
  skipped_os_errors?: number
  failed_dirs: number
  failed_dir_paths: string[]
  recovered_failed_dirs: number
  cliff_frozen_dirs?: number
  cliff_frozen_paths?: string[]
  refresh_errors: string[]
}

export interface StrmSyncResult {
  ok: boolean
  paused?: boolean
  mode: 'full' | 'incremental' | 'rebuild' | string
  dry_run?: boolean
  prune_orphans?: boolean
  prune_downgraded_reason?: string | null
  reason?: string
  empty_cache_accounts?: Array<{
    account_id?: number
    name?: string
    drive_type?: string
    files?: number
  }>
  scanned_dirs?: number
  scanned_files?: number
  pending_dirs?: number
  candidates?: number
  added?: number
  updated?: number
  unchanged?: number
  pruned?: number
  skipped_orphans?: number
  skipped_static_accounts?: string[]
  total_files?: number
  generated_files?: number
  added_files?: number
  updated_files?: number
  removed_files?: number
  unchanged_files?: number
  failed_dirs?: number
  failed_dir_paths?: string[]
  recovered_failed_dirs?: number
  cliff_frozen_dirs?: number
  cliff_frozen_paths?: string[]
  integrity?: StrmSyncIntegrityReport
  sidecar_mirror_triggered?: boolean
  write_duration_ms?: number
  duration_ms?: number
  message: string
}

export interface StrmScanCheckpointItem {
  account_id: number
  account_name: string
  drive_type: string
  status: string
  base_path: string
  saved_at?: string | null
  scanned_dirs: number
  pending_dirs: number
  cached_items: number
  failed_dirs: number
  last_error?: string | null
}

export interface StrmRunningBackgroundScanItem {
  account_id: number
  account_name: string
  drive_type: string
  status: 'running' | string
  base_path: string
  current_path?: string
  source?: string
  scanned_dirs: number
  pending_dirs: number
  cached_items: number
  updated_at?: string | null
}

export interface StrmSyncJobState {
  ok?: boolean
  found?: boolean
  reused?: boolean
  job_id: string
  status: 'running' | 'paused' | 'success' | 'failed' | string
  finished: boolean
  paused: boolean
  pause_requested?: boolean
  mode: 'full' | 'incremental' | 'rebuild' | string
  account_ids?: number[]
  request_interval_sec?: number | null
  max_concurrency?: number
  skip_static_if_cached?: boolean
  stage: string
  percent: number
  accounts_total: number
  accounts_done: number
  current_account: string
  current_path: string
  scanned_dirs: number
  pending_dirs: number
  cached_items: number
  current_rps: number
  rate_limited_events: number
  resumed_from_checkpoint: boolean
  write_done: number
  write_total: number
  eta_seconds?: number | null
  eta_basis?: string
  elapsed_sec: number
  message: string
  error?: string | null
  result?: StrmSyncResult | null
  started_at?: string | null
  updated_at?: string | null
  finished_at?: string | null
}

export interface StrmFullSyncEstimate {
  is_first_full: boolean
  account_count: number
  cached_files: number
  cached_dirs: number
  pending_checkpoint_dirs: number
  fast_scan_accounts: number
  estimated_min_sec?: number | null
  estimated_max_sec?: number | null
  basis: 'checkpoint' | 'cached_history' | 'cold_no_cache' | 'no_accounts' | string
  summary_text: string
}

export interface StrmSyncActiveJobResponse {
  ok: boolean
  active_job: StrmSyncJobState | null
  latest_job: StrmSyncJobState | null
  checkpoints: StrmScanCheckpointItem[]
  running_scans?: StrmRunningBackgroundScanItem[]
  accounts: Array<{ id: number; name: string; drive_type: string }>
  full_sync_estimate?: StrmFullSyncEstimate | null
}

export async function fetchStrmSyncState() {
  const { data } = await http.get<StrmSyncStateResult>('/dl302/strm/sync/state')
  return data
}

export async function triggerStrmSync(payload: {
  mode: 'full' | 'incremental'
  account_ids?: number[]
  dry_run?: boolean
  prune_orphans?: boolean
  refresh_first?: boolean
  request_interval_sec?: number
  max_concurrency?: number
  skip_static_if_cached?: boolean
  force_empty_overwrite?: boolean
}) {
  const { data } = await http.post<StrmSyncResult>('/dl302/strm/sync', payload, { timeout: 180000 })
  return data
}

export async function submitStrmSyncJob(payload: {
  mode: 'full' | 'incremental'
  account_ids?: number[]
  dry_run?: boolean
  prune_orphans?: boolean
  refresh_first?: boolean
  request_interval_sec?: number
  max_concurrency?: number
  skip_static_if_cached?: boolean
  force_empty_overwrite?: boolean
}) {
  const { data } = await http.post<StrmSyncJobState>('/dl302/strm/sync/jobs', payload)
  return data
}

export async function fetchActiveStrmSyncJob(signal?: AbortSignal) {
  const { data } = await http.get<StrmSyncActiveJobResponse>('/dl302/strm/sync/jobs/active', {
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return data
}

export async function fetchStrmSyncJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.get<StrmSyncJobState>(`/dl302/strm/sync/jobs/${encodeURIComponent(jobId)}`, {
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return data
}

export async function pauseStrmSyncJob(jobId: string) {
  const { data } = await http.post<StrmSyncJobState>(`/dl302/strm/sync/jobs/${encodeURIComponent(jobId)}/pause`)
  return data
}

export async function pauseStrmAccountScan(accountId: number) {
  const { data } = await http.post<{ ok: boolean; account_id: number; running: boolean; message: string }>(
    `/dl302/strm/sync/accounts/${accountId}/pause`,
  )
  return data
}

// ---------------- R2-52 STRM Orphan Reconcile ----------------
export interface StrmReconcileResult {
  ok: boolean
  dry_run: boolean
  reason?: string
  expected_count: number
  disk_count: number
  orphan_count: number
  trashed_count: number
  orphans: string[]
  trash_dir?: string | null
  message: string
}

export async function reconcileStrmOrphans(dryRun = true) {
  const { data } = await http.post<StrmReconcileResult>('/dl302/strm/reconcile', null, {
    params: { dry_run: dryRun },
    timeout: 120000,
  })
  return data
}

// ---------------- R2-53 System DB Size & Retention Cleanup ----------------
export interface SystemDbSizeResult {
  tables: Record<string, number>
  total_rows: number
}

export interface SystemMaintenanceCleanupResult {
  ok: boolean
  dry_run: boolean
  operation_logs_retention_days: number
  monitor_file_records_retention_days: number
  would_delete_operation_logs: number
  would_delete_monitor_file_records: number
  deleted_operation_logs: number
  deleted_monitor_file_records: number
}

export async function fetchSystemDbSize() {
  const { data } = await http.get<SystemDbSizeResult>('/system/db-size')
  return data
}

export async function runSystemMaintenanceCleanup(params: {
  operation_logs_retention_days?: number
  monitor_file_records_retention_days?: number
  dry_run?: boolean
}) {
  const { data } = await http.post<SystemMaintenanceCleanupResult>('/system/maintenance/cleanup', params)
  return data
}

// ---------------- v2.9.0 Three-Way Reconcile (Drive Cache <-> STRM <-> Media Targets) ----------------
export interface ThreeWayTargetStatus {
  id: number
  name: string
  kind: string
  last_refreshed_at: string | null
  last_error: string | null
  pending_count: number
  pending_samples: string[]
}

export interface ThreeWayDriveDiffItem {
  account_name?: string
  path: string
  size?: number | null
}

export interface ThreeWaySizeMismatchItem {
  account_name?: string
  path: string
  db_size: number
  drive_size: number
  delta: number
}

export interface ThreeWayDriveScanMeta {
  enabled: boolean
  account_count: number
  scanned_dirs: number
  scanned_files: number
  duration_ms: number
  skipped_accounts: Array<{ account_name: string; reason: string }>
}

export interface ThreeWayReconcileResult {
  limit_exceeded?: false
  ok: boolean
  warnings?: string[]
  strm_enabled: boolean
  strm_root_dir: string
  scoped_account_id?: number | null
  scoped_account_name?: string | null
  scoped_orphan_checked?: boolean
  generated_at: string
  drive_scan?: ThreeWayDriveScanMeta
  drive_missing?: ThreeWayDriveDiffItem[]
  drive_extra?: ThreeWayDriveDiffItem[]
  size_mismatch?: ThreeWaySizeMismatchItem[]
  summary: {
    drive_cache_count: number
    strm_disk_count: number
    synced_count: number
    missing_strm_count: number
    orphan_strm_count: number
    skipped_unmanaged_external?: number
    enabled_targets_count: number
    pending_media_refresh_count: number
    source_accounts_count: number
    drive_missing_count?: number
    drive_extra_count?: number
    size_mismatch_count?: number
  }
  missing_strm: string[]
  orphan_strm: string[]
  pending_media_refresh: string[]
  targets: ThreeWayTargetStatus[]
}

export interface ThreeWayReconcileJobState {
  ok: boolean
  job_id: string
  status: 'queued' | 'running' | 'completed' | 'partial' | 'failed'
  created_at?: string | null
  started_at?: string | null
  finished_at?: string | null
  error?: string | null
  message?: string
  report?: ThreeWayReconcileResult | null
}

interface ThreeWayLimitExceeded {
  ok: false
  limit_exceeded: true
  code: 'LIBRARY_REPAIR_LIMIT_EXCEEDED'
  message: string
  strm_root_dir: string
  summary: Record<string, never>
}

export async function fetchThreeWayReconcile(
  sampleLimit = 80,
  signal?: AbortSignal,
  accountId?: number | null,
  gracefulLimit = true,
) {
  const params: Record<string, number | boolean> = { sample_limit: sampleLimit }
  if (gracefulLimit) params.graceful_limit = true
  if (accountId != null && accountId > 0) {
    params.account_id = accountId
  }
  const { data } = await http.get<ThreeWayReconcileResult | ThreeWayLimitExceeded>('/dl302/reconcile/three-way', {
    params,
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return data
}

export async function startThreeWayDriveScan(limit = 500, signal?: AbortSignal) {
  const { data } = await http.get<ThreeWayReconcileJobState>('/dl302/reconcile/three-way', {
    params: { include_drive_scan: true, limit },
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return data
}

export async function fetchThreeWayReconcileJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.get<ThreeWayReconcileJobState>(`/dl302/reconcile/jobs/${encodeURIComponent(jobId)}`, {
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return data
}

export async function downloadThreeWayReconcileExport(params: {
  format?: 'csv' | 'json'
  account_id?: number | null
  include_drive_scan?: boolean
  job_id?: string | null
}) {
  const { data } = await http.get<Blob>('/dl302/reconcile/export', {
    params: {
      format: params.format || 'csv',
      ...(params.account_id ? { account_id: params.account_id } : {}),
      include_drive_scan: Boolean(params.include_drive_scan),
      ...(params.job_id ? { job_id: params.job_id } : {}),
    },
    headers: { 'X-Silent-Toast': '1' },
    responseType: 'blob',
  })
  return data
}

export async function repairThreeWayReconcile(action: 'generate_missing_strm' | 'trash_orphans' | 'refresh_targets') {
  const { data } = await http.post<{ ok: boolean; action: string; message: string; detail?: any }>(
    '/dl302/reconcile/repair',
    { action },
    { headers: { 'X-Silent-Toast': '1' }, timeout: 180000 },
  )
  return data
}

// ---------------- v2.9.0 / F-067 Offline Magnet Downloads ----------------
export interface OfflineTaskState {
  status: string
  info_hash: string
  percent: number
  submitted_at: string | null
  completed_at: string | null
  last_polled_at: string | null
  error: string | null
  linked_organize_triggered: boolean
  linked_source_id: number | null
}

export interface OfflineTaskItem {
  id: number
  task_uid: string
  taskname: string
  shareurl: string
  savepath: string
  account_name: string | null
  enabled: boolean
  created_at: string | null
  offline_state: OfflineTaskState
}

export interface OfflineCapableAccount {
  id: number
  name: string
  drive_type: string
  priority: number
  runtime_status: string
  supported_schemes?: string[]
}

export async function fetchOfflineTasks(signal?: AbortSignal) {
  const { data } = await http.get<{ items: OfflineTaskItem[]; accounts: OfflineCapableAccount[] }>('/offline-tasks', { signal })
  return data
}

export async function createOfflineTask(payload: {
  taskname: string
  shareurl: string
  savepath?: string
  account_name?: string | null
  auto_submit?: boolean
  force?: boolean
}) {
  const { data } = await http.post<{ ok: boolean; task_id: number; submit_result?: any }>('/offline-tasks', payload)
  return data
}

export async function submitOfflineTaskNow(taskId: number) {
  const { data } = await http.post<{ ok: boolean; error?: string; offline_state?: OfflineTaskState }>(
    `/offline-tasks/${taskId}/submit`,
  )
  return data
}

export async function pollOfflineTasksNow() {
  const { data } = await http.post<{
    ok: boolean
    checked: number
    completed: number
    failed: number
    organize_woken: number
  }>('/offline-tasks/poll', null, { timeout: 120000 })
  return data
}

export async function deleteOfflineTask(taskId: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/offline-tasks/${taskId}`)
  return data
}

// ---------------- F-059 Redundant Area ----------------
export interface RedundantStatsResult {
  root: string
  roots: string[]
  custom_enabled?: boolean
  custom_roots?: string[]
  files: number
  size_bytes: number
  by_month: Array<{ month: string; files: number; size_bytes: number }>
}

export interface RedundantAccountItem {
  account_id: number
  account_name: string
  drive_type: string
  enabled: boolean
  custom_root: string
  effective_root: string
  overridden: boolean
}

export interface RedundantAccountSettingsResult {
  custom_enabled: boolean
  accounts: Record<string, string>
  account_items: RedundantAccountItem[]
}

export interface RedundantAccountSettingsUpdatePayload {
  custom_enabled: boolean
  accounts: Record<string, string>
}

export interface RedundantItem {
  id: number
  task_id: number | null
  source_id: number | null
  account_name: string
  origin_name: string
  src_path: string
  dst_path: string
  redundant_root: string
  size: number
  restored: boolean
  purged: boolean
  summary: string
  created_at: string | null
}

export async function fetchRedundantSettings() {
  const { data } = await http.get<RedundantAccountSettingsResult>('/monitor-organize/redundant/settings')
  return data
}

export async function updateRedundantSettings(payload: RedundantAccountSettingsUpdatePayload) {
  const { data } = await http.put<RedundantAccountSettingsResult>('/monitor-organize/redundant/settings', payload)
  return data
}

export async function fetchRedundantStats() {
  const { data } = await http.get<RedundantStatsResult>('/monitor-organize/redundant/stats')
  return data
}

export async function fetchRedundantItems(page = 1, pageSize = 20) {
  const { data } = await http.get<{ items: RedundantItem[]; total: number; page: number; page_size: number }>(
    '/monitor-organize/redundant/items',
    { params: { page, page_size: pageSize } },
  )
  return data
}

export async function restoreRedundantItem(logId: number) {
  const { data } = await http.post<{ ok: boolean; restored_to: string; message: string }>(
    `/monitor-organize/redundant/${logId}/restore`,
  )
  return data
}

export interface RedundantPurgeCandidate {
  id: number
  account_name?: string
  origin_name?: string
  dst_path: string
  size: number
  created_at: string | null
}

export interface RedundantPurgeResult {
  ok: boolean
  status?: 'success' | 'partial' | 'failed'
  dry_run: boolean
  keep_days?: number
  candidates_count: number
  total_bytes?: number
  purged: number
  requires_permanent_confirm?: boolean
  permanent_drive_accounts?: string[]
  candidates?: RedundantPurgeCandidate[]
  errors?: string[]
  message: string
}

export async function purgeRedundantItems(payload: {
  keep_days: number
  dry_run: boolean
  item_ids?: number[] | null
  allow_permanent_delete?: boolean
  cleanup_missing_ghosts?: boolean
}) {
  const { data } = await http.post<RedundantPurgeResult>('/monitor-organize/redundant/purge', payload)
  return data
}

// ---------------- F-042 Notification Templates & Channels ----------------
export interface NotifyChannelStatus {
  code: string
  label: string
  configured: boolean
  enabled: boolean
}

export interface NotifyTemplatesConfig {
  quiet_hours_enabled: boolean
  quiet_start: string
  quiet_end: string
  aggregate_window_s: number
  daily_digest_enabled?: boolean
  daily_digest_time?: string
  events: Record<string, { enabled: boolean; label: string; title: string; body: string }>
}

export async function fetchNotificationChannels() {
  const { data } = await http.get<{ channels: NotifyChannelStatus[]; enabled_count: number }>('/notifications/channels')
  return data
}

export async function fetchNotificationTemplates() {
  const { data } = await http.get<NotifyTemplatesConfig>('/notifications/templates')
  return data
}

export async function saveNotificationTemplates(payload: NotifyTemplatesConfig) {
  const { data } = await http.put<NotifyTemplatesConfig>('/notifications/templates', payload)
  return data
}

export async function resetNotificationTemplates() {
  const { data } = await http.post<NotifyTemplatesConfig>('/notifications/templates/reset')
  return data
}

export async function sendDailySubscriptionDigest(previewOnly = false) {
  const { data } = await http.post<{
    ok: boolean
    preview?: boolean
    sent?: number
    total_channels?: number
    title?: string
    body?: string
    stats?: Record<string, any>
  }>('/notifications/daily-digest/send', null, {
    params: previewOnly ? { preview_only: true } : undefined,
  })
  return data
}

// ---------------- F-045 Drama Progress Summary ----------------
export interface DramaProgressItem extends Partial<NonNullable<TaskItem['drama_update_progress']>> {
  needs_verify?: boolean
  progress_state?: string
  id: number
  task_uid: string
  name: string
  task_type: string
  account_name: string
  savepath: string
  enabled: boolean
  tmdb_id: number | null
  tmdb_status: string | null
  is_ended: boolean
  is_series?: boolean
  media_type?: 'tv' | 'movie' | string
  saved_episodes: number
  saved_files_count?: number
  saved_episode_numbers?: number[]
  variant_counts?: Record<string, number>
  total_episodes: number
  total_source?: 'tmdb' | 'extra' | 'unknown' | 'movie' | string
  progress_percent: number | null
  last_run_status: string | null
  last_run_at: string | null
  last_run_message: string
  quality_policy_enabled?: boolean
  quality_mode?: string
  pending_wait_count?: number
  upgraded_count?: number
  high_quality_unavailable_hint?: boolean
}

export interface DramaProgressSummaryResult {
  summary: {
    total: number
    active: number
    ended: number
    disabled: number
    total_saved_files: number
    quality_waiting_tasks?: number
    quality_waiting_episodes?: number
    quality_upgraded_episodes?: number
  }
  items: DramaProgressItem[]
}

export async function fetchDramaProgressSummary() {
  const { data } = await http.get<DramaProgressSummaryResult>('/tasks/progress-summary')
  return data
}

export async function fetchOperationLogDetail(logId: number) {
  const { data } = await http.get<OperationLogDetail>(`/operation-logs/${logId}`)
  return data
}

export async function purgeOperationLogs(retentionDays = 30) {
  const { data } = await http.delete<{ ok: boolean; deleted: number; retention_days: number }>('/operation-logs/purge', {
    params: { retention_days: retentionDays },
  })
  return data
}

// ---------------- F-038 Scheduler & Quota ----------------
export interface QuotaConfig {
  scheduler_paused: boolean
  global_max_concurrency: number
  per_account_max_concurrency: number
  per_account_qps: number
  pause_reason: string
}

export interface QuotaRuntimeStatus {
  config: QuotaConfig
  active_global: number
  active_by_account: Record<string, number>
  tracked_accounts: number
}

export async function fetchQuotaStatus() {
  const { data } = await http.get<QuotaRuntimeStatus>('/scheduler-quota/status')
  return data
}

export async function updateQuotaConfig(payload: Partial<QuotaConfig>) {
  const { data } = await http.put<{ ok: boolean; config: QuotaConfig }>('/scheduler-quota/config', payload)
  return data
}

export async function pauseSchedulerGlobal(reason = '管理员手动暂停') {
  const { data } = await http.post<{ ok: boolean; config: QuotaConfig }>('/scheduler-quota/pause', { reason })
  return data
}

export async function resumeSchedulerGlobal() {
  const { data } = await http.post<{ ok: boolean; config: QuotaConfig }>('/scheduler-quota/resume')
  return data
}

// ---------------- F-047 Health Probes & Prometheus ----------------
export interface HealthProbeItem {
  key: string
  label: string
  ok: boolean
  latency_ms: number
  message: string
  fix_route?: string | null
  fix_label?: string | null
}

export interface HealthProbesResult {
  status: string
  ok: boolean
  probes: HealthProbeItem[]
}

export async function fetchHealthProbes(refresh = false) {
  const { data } = await http.get<HealthProbesResult>('/health/probes', {
    params: refresh ? { refresh: true } : undefined,
  })
  return data
}

export async function fetchPrometheusMetricsText() {
  const { data } = await http.get<string>('/metrics/prometheus', { responseType: 'text' })
  return typeof data === 'string' ? data : String(data || '')
}

// ---------------- F-043 Backup / F-050 Config-as-Code / F-048 Security ----------------
export interface BackupSnapshotItem {
  filename: string
  size_bytes: number
  created_at: string
  version?: string | null
  files?: string[]
  sha256?: string | null
}

export interface SecurityStatusResult {
  fernet_enabled: boolean
  secrets_file_exists: boolean
  encrypted_credentials_count: number
  active_sessions_count: number
  expose_api_docs: boolean
  app_version: string
}

export interface AuthSessionItem {
  id: number
  ip: string | null
  user_agent: string | null
  created_at: string | null
  last_used_at: string | null
  expires_at: string | null
  is_current: boolean
}

export async function fetchBackupList() {
  const { data } = await http.get<{ items: BackupSnapshotItem[] }>('/backup/list')
  return data
}

export async function createBackupSnapshot(payload?: { tag?: string; include_secrets?: boolean; confirm?: boolean }) {
  const { data } = await http.post<BackupSnapshotItem & { ok: boolean; files: string[] }>('/backup/create', {
    confirm: true,
    ...(payload || {}),
  })
  return data
}

export type BackupRestoreMode = 'config_only' | 'full_database'

export interface BackupRestoreModeOption {
  mode: BackupRestoreMode
  label: string
  available: boolean
  scope: string
}

export interface BackupRestoreResult {
  ok: boolean
  dry_run: boolean
  filename: string
  mode?: BackupRestoreMode
  restore_mode?: BackupRestoreMode
  has_database_snapshot?: boolean
  has_secrets?: boolean
  can_full_database_restore?: boolean
  available_modes?: BackupRestoreModeOption[]
  database_summary?: {
    integrity_ok: boolean
    integrity_message?: string
    size_bytes?: number
    tables?: Record<string, number>
  } | null
  files?: string[]
  verified_files?: string[]
  safety_backup?: string
  restored?: string[]
  restart_recommended?: boolean
  warning?: string
  message?: string
}

export async function restoreBackupSnapshot(
  filename: string,
  dryRun = true,
  options?: { mode?: BackupRestoreMode; confirm?: boolean },
) {
  const { data } = await http.post<BackupRestoreResult>(`/backup/${encodeURIComponent(filename)}/restore`, {
    dry_run: dryRun,
    mode: options?.mode || 'config_only',
    confirm: Boolean(options?.confirm),
  })
  return data
}

export async function deleteBackupSnapshot(filename: string) {
  const { data } = await http.delete<{ ok: boolean; deleted: string }>(`/backup/${encodeURIComponent(filename)}`)
  return data
}

export async function downloadBackupSnapshotBlob(filename: string) {
  const { data } = await http.get<Blob>(`/backup/${encodeURIComponent(filename)}/download`, {
    responseType: 'blob',
  })
  return data
}

export async function uploadBackupSnapshotZip(file: File) {
  const formData = new FormData()
  formData.append('file', file)
  const { data } = await http.post<BackupSnapshotItem & { ok: boolean; files: string[] }>('/backup/upload', formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
  return data
}

export interface BackupScheduleStatus {
  enabled: boolean
  hour: number
  minute: number
  keep: number
  include_secrets: boolean
  timezone?: string
  next_run_at?: string | null
  last_run?: {
    at?: string | null
    status?: string
    message?: string
    filename?: string | null
  } | null
}

export async function fetchBackupSchedule() {
  const { data } = await http.get<BackupScheduleStatus>('/backup/schedule')
  return data
}

export async function updateBackupSchedule(payload: {
  enabled?: boolean
  hour?: number
  minute?: number
  keep?: number
  include_secrets?: boolean
}) {
  const { data } = await http.put<BackupScheduleStatus>('/backup/schedule', payload)
  return data
}

export async function exportDeclarativeConfig() {
  const { data } = await http.get<Record<string, unknown>>('/backup/config-export')
  return data
}

export async function importDeclarativeConfig(config: Record<string, unknown>, dryRun = true) {
  const { data } = await http.post<{
    ok: boolean
    dry_run: boolean
    diff: Record<string, unknown>
    applied: Record<string, unknown>
  }>('/backup/config-import', { config, dry_run: dryRun })
  return data
}

export async function fetchSecurityStatus() {
  const { data } = await http.get<SecurityStatusResult>('/backup/security-status')
  return data
}

export async function fetchAuthSessions() {
  const { data } = await http.get<{ total: number; items: AuthSessionItem[] }>('/auth/sessions')
  return data
}

export async function revokeAuthSession(tokenId: number) {
  const { data } = await http.delete<{ ok: boolean; revoked_id: number }>(`/auth/sessions/${tokenId}`)
  return data
}

export async function revokeOtherAuthSessions() {
  const { data } = await http.post<{ ok: boolean; revoked: number }>('/auth/sessions/revoke-others')
  return data
}

// ---------------- F-053 Playback Sessions / F-054 Accel / F-039 STRM Health ----------------
export interface PlaybackSessionItem {
  session_id: string
  media_title: string
  file_path: string | null
  client: string
  client_ip: string | null
  drive: string | null
  proxy_mode: string
  request_count: number
  bytes_sent: number
  avg_link_ms: number
  cache_hits: number
  errors: number
  resolve_ok: boolean
  resolve_reason: string | null
  started_at: string
  last_at: string
}

export interface PlaybackAccelConfig {
  multichunk_enabled?: boolean
  multichunk_lanes?: number
  multichunk_chunk_mb?: number
  shared_block_cache_enabled?: boolean
  shared_block_cache_dir?: string
  shared_block_cache_max_gb?: number
  head_cache_enabled: boolean
  head_cache_mb_per_file: number
  head_cache_max_total_mb: number
  prefetch_chunks: number
  nginx_zero_buffering: boolean
}

export interface PlaybackFirstPlayConfig {
  mediainfo_preprobe_enabled: boolean
  dl2_prewarm_enabled: boolean
  max_changed_strm_trigger: number
  max_batch_items: number
  delay_seconds: number
  interval_115_seconds: number
  interval_other_seconds: number
  write_sidecar_json: boolean
}

export interface StreamCacheReverseProxyMetrics {
  hijack_302_hits: number
  hijack_fallbacks: number
  playbackinfo_rewrites: number
  intranet_bypasses: number
  upstream_errors: number
}

export interface StreamCacheStatsResult {
  ok?: boolean
  config: PlaybackAccelConfig
  files: number | null
  total_bytes: number | null
  hits: number | null
  misses: number | null
  hit_rate: number | null
  multichunk_streams?: number | null
  multichunk_downgrades?: number | null
  multichunk_chunks_fetched?: number | null
  block_cache_coalesced?: number | null
  block_cache_mem_hits?: number | null
  block_cache_disk_hits?: number | null
  block_cache_misses?: number | null
  block_cache_disk_bytes?: number | null
  cache_dir?: string | null
  reverse_proxy_metrics?: StreamCacheReverseProxyMetrics | null
  stats_source?: string
  stats_error?: string | null
}

export interface StrmHealthCheckResult {
  account_id?: number | null
  ok: boolean
  strm_root: string
  checked: number
  healthy: number
  broken: number
  broken_items: Array<{ rel_path: string; reason: string; target?: string }>
  healed: boolean
  heal_result?: Record<string, unknown> | null
  message: string
}

export async function fetchPlaybackSessions(params?: {
  drive?: string
  only_errors?: boolean
  hours?: number
  page?: number
  page_size?: number
}) {
  const { data } = await http.get<{ total: number; page: number; page_size: number; items: PlaybackSessionItem[] }>(
    '/playback/sessions',
    { params },
  )
  return data
}

export async function fetchStreamCacheStats() {
  const { data } = await http.get<StreamCacheStatsResult>('/playback/stream-cache-stats')
  return data
}

export async function updatePlaybackAccelConfig(payload: Partial<PlaybackAccelConfig>) {
  const { data } = await http.put<PlaybackAccelConfig>('/playback/accel-config', payload)
  return data
}

export async function fetchPlaybackFirstPlayConfig() {
  const { data } = await http.get<PlaybackFirstPlayConfig>('/playback/first-play-config')
  return data
}

export async function updatePlaybackFirstPlayConfig(payload: Partial<PlaybackFirstPlayConfig>) {
  const { data } = await http.put<PlaybackFirstPlayConfig>('/playback/first-play-config', payload)
  return data
}

export async function clearStreamHeadCache() {
  const { data } = await http.post<{
    ok: boolean
    removed_files: number
    freed_bytes: number
    ram_cleared?: number
    scope?: string
    sync_warning?: string
  }>('/playback/stream-cache/clear')
  return data
}

export async function runStrmHealthCheck(payload?: { account_id?: number; probe_http?: boolean; auto_heal?: boolean; limit?: number }) {
  const { data } = await http.post<StrmHealthCheckResult>('/dl302/strm/health-check', payload || {})
  return data
}

// ---------------- R2-37 Resource Search Health ----------------
export interface ResourceSearchHealthItem {
  key: string
  display_name: string
  enabled: boolean
  configured: boolean
  ok: boolean
  latency_ms: number | null
  message: string
  error?: string | null
  error_class?: string | null
  mode?: string | null
  monitored_count?: number
  circuit_state?: 'closed' | 'open' | 'half_open'
  cooldown_remaining_s?: number
  consecutive_failures?: number
  cooldown_reason?: string | null
}

export interface ResourceSearchHealthResult {
  items: ResourceSearchHealthItem[]
  sources?: ResourceSearchHealthItem[]
  enabled_count: number
  healthy_count: number
  outbound_probes?: OutboundProbesStats
}

export async function fetchResourceSearchHealth(force = false, signal?: AbortSignal) {
  const { data } = await http.get<ResourceSearchHealthResult>('/resource-search/health', {
    signal,
    params: force ? { force: true } : undefined,
  })
  return data
}

// ---------------- F-062 Library Repair ----------------
export type LibraryRepairAction = 'same' | 'rename_only' | 'move' | 'merge' | 'scrape_only' | 'conflict' | 'needs_confirm'

export interface LibraryRepairPlanItem {
  src_fid: string
  src_path: string
  dst_path: string
  old_name: string
  new_name: string
  action: LibraryRepairAction
  media_type: string
  title: string
  year: number | null
  season?: number | null
  episode?: number | null
  tmdb_id: string | number | null
  stage: string
  confidence: number
  reason: string
  size: number
  selected: boolean
}

export interface LibraryRepairPreviewSummary {
  same: number
  move: number
  merge: number
  rename_only: number
  scrape_only?: number
  conflict: number
  needs_confirm: number
}

export interface LibraryRepairPreviewResult {
  ok: boolean
  plan_id: number
  root: string
  scope: string
  target_dir?: string | null
  do_rename?: boolean
  do_move?: boolean
  do_scrape?: boolean
  scrape_overwrite?: boolean
  account_id: number
  account_name: string
  include_variety: boolean
  skipped_variety: number
  total_scanned: number
  item_total?: number
  batches?: Array<Record<string, any>>
  items: LibraryRepairPlanItem[]
  summary: LibraryRepairPreviewSummary
}

export interface LibraryRepairApplyResult {
  ok: boolean
  dry_run: boolean
  batch_id: number
  planned: number
  unchanged: number
  moved: number
  renamed: number
  scraped?: number
  skipped: number
  failed: number
  conflicts: number
  cleaned_empty_dirs: string[]
  strm?: Record<string, any> | null
  scrape?: Record<string, any> | null
  emby_refresh?: Record<string, any> | null
  errors: string[]
  elapsed_ms: number
  cancelled?: boolean
  circuit_broken?: boolean
}

export interface LibraryRepairRunItem {
  batch_id: number
  action: string
  status: string
  root: string
  account_name: string
  moved: number
  renamed: number
  skipped: number
  failed: number
  summary: string
  rolled_back: boolean
  created_at: string | null
}

export interface LibraryRepairRunDetail extends LibraryRepairRunItem {
  plan_id?: number | null
  dry_run?: boolean
  planned?: number
  unchanged?: number
  conflicts?: number
  cleaned_empty_dirs?: string[]
  records?: Array<Record<string, any>>
  strm?: Record<string, any> | null
  errors?: string[]
}

export interface LibraryRepairJobStatus<TResult = any> {
  job_id: string
  action: 'preview' | 'apply' | string
  root: string
  status: string
  finished: boolean
  stage: string
  done: number
  total: number
  current_file: string
  message: string
  moved: number
  renamed: number
  failed: number
  cancelled: boolean
  cancel_requested: boolean
  circuit_broken: boolean
  error: string | null
  error_code?: string | null
  started_at?: string | null
  updated_at?: string | null
  finished_at?: string | null
  result?: TResult | null
}

export async function fetchLibraryRepairState(signal?: AbortSignal) {
  const { data } = await http.get<{
    running: boolean
    active_batches: Array<Record<string, any>>
    active_jobs?: LibraryRepairJobStatus[]
    recent_jobs?: LibraryRepairJobStatus[]
  }>('/library-repair/state', { signal })
  return data
}

export async function fetchLibraryRepairJob<TResult = any>(jobId: string) {
  const { data } = await http.get<LibraryRepairJobStatus<TResult>>(`/library-repair/jobs/${encodeURIComponent(jobId)}`, {
    timeout: 15000,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function cancelLibraryRepairJob(jobId: string) {
  const { data } = await http.post<LibraryRepairJobStatus>(`/library-repair/jobs/${encodeURIComponent(jobId)}/cancel`)
  return data
}

export async function previewLibraryRepair(payload: {
  root?: string
  scope?: string | null
  media_type?: string
  account_id?: number | null
  account_name?: string | null
  max_items?: number
  use_tmdb?: boolean
  ai_enabled?: boolean
  include_variety?: boolean
  variety_mode?: 'auto' | 'date_seq' | 'slot' | 'tmdb_season' | 'keep_name'
  variety_extra_policy?: 'same_season' | 'season00' | 'exclude'
  ignore_path_prior?: boolean
  do_rename?: boolean
  do_move?: boolean
  target_dir?: string | null
  do_scrape?: boolean
  scrape_overwrite?: boolean
  async_mode?: boolean
}) {
  const { data } = await http.post<LibraryRepairPreviewResult & { job_id?: string; accepted?: boolean }>(
    '/library-repair/preview',
    payload,
    { timeout: payload.async_mode ? 30000 : 300000 },
  )
  return data
}

export async function applyLibraryRepair(payload: {
  plan_id?: number | null
  items?: LibraryRepairPlanItem[]
  root?: string
  target_dir?: string | null
  account_id?: number | null
  account_name?: string | null
  dry_run?: boolean
  cleanup_empty_dirs?: boolean
  refresh_strm?: boolean
  refresh_emby?: boolean
  do_scrape?: boolean | null
  scrape_overwrite?: boolean | null
  download_images?: boolean
  force?: boolean
  async_mode?: boolean
}) {
  const { data } = await http.post<LibraryRepairApplyResult & { job_id?: string; accepted?: boolean }>(
    '/library-repair/apply',
    payload,
    { timeout: payload.async_mode ? 30000 : 300000 },
  )
  return data
}

export async function fetchLibraryRepairRuns(limit = 30) {
  const { data } = await http.get<{ items: LibraryRepairRunItem[] }>('/library-repair/runs', { params: { limit } })
  return data
}

export async function fetchLibraryRepairRunDetail(batchId: number) {
  const { data } = await http.get<LibraryRepairRunDetail>(`/library-repair/runs/${batchId}`)
  return data
}

export async function rollbackLibraryRepairRun(batchId: number, refreshStrm = true) {
  const { data } = await http.post<{
    ok: boolean
    batch_id: number
    restored: number
    failed: number
    errors?: string[]
    strm?: Record<string, any>
  }>(`/library-repair/rollback/${batchId}`, { refresh_strm: refreshStrm })
  return data
}

// ---------------- F-064a / F-064b / F-064c Extended Subscriptions ----------------
export interface KeywordSubscriptionItem {
  id: number
  name: string
  enabled: boolean
  keywords: string[]
  match_mode: string
  exclude: string[]
  drive_types: string[]
  min_size_gb: number
  max_size_gb: number
  quality: string[]
  interval_minutes: number
  top_n: number
  auto_create_task: boolean
  task_defaults: Record<string, any>
  last_run_at: string | null
  last_success_at: string | null
  last_error: string | null
  last_matches: Array<Record<string, any>>
  consecutive_failures: number
  created_at: string | null
}

export interface RssSubscriptionItem {
  id: number
  name: string
  enabled: boolean
  feed_url: string
  include_regex: string | null
  exclude_regex: string | null
  title_template: string | null
  interval_minutes: number
  auto_create_task: boolean
  task_defaults: Record<string, any>
  last_fetched_at: string | null
  last_error: string | null
  consecutive_failures: number
  created_at: string | null
}

export interface RssFeedEntryItem {
  id: number
  subscription_id: number
  guid: string
  title: string
  link: string | null
  published_at: string | null
  task_id: number | null
  status: string
  error_message: string | null
  created_at: string | null
}

export interface TmdbSubscriptionItem {
  id: number
  name: string
  enabled: boolean
  kind: 'discover' | 'list' | 'person'
  media_type: 'tv' | 'movie' | 'all'
  params: Record<string, any>
  sort_by: string
  min_vote: number
  min_vote_count: number
  year_from: number | null
  year_to: number | null
  top_n: number
  interval_minutes: number
  auto_create_task: boolean
  task_defaults: Record<string, any>
  last_synced_at: string | null
  last_error: string | null
  last_items: Array<Record<string, any>>
  consecutive_failures: number
  created_at: string | null
}

export async function fetchKeywordSubs() {
  const { data } = await http.get<{ items: KeywordSubscriptionItem[] }>('/subscriptions/keyword')
  return data.items
}
export async function createKeywordSub(payload: Record<string, any>) {
  const { data } = await http.post<KeywordSubscriptionItem>('/subscriptions/keyword', payload)
  return data
}
export async function updateKeywordSub(id: number, payload: Record<string, any>) {
  const { data } = await http.patch<KeywordSubscriptionItem>(`/subscriptions/keyword/${id}`, payload, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}
export async function deleteKeywordSub(id: number) {
  await http.delete(`/subscriptions/keyword/${id}`)
}
export async function syncKeywordSub(id: number) {
  const { data } = await http.post<{
    ok: boolean
    matched?: number
    created_tasks?: number
    error?: string | null
    partial?: boolean
    failed_sources?: number
    warning?: string | null
  }>(`/subscriptions/keyword/${id}/run`, undefined, { headers: { 'X-Silent-Toast': '1' } })
  return data
}

export async function fetchRssSubs() {
  const { data } = await http.get<{ items: RssSubscriptionItem[] }>('/subscriptions/rss')
  return data.items
}
export async function createRssSub(payload: Record<string, any>) {
  const { data } = await http.post<RssSubscriptionItem>('/subscriptions/rss', payload)
  return data
}
export async function updateRssSub(id: number, payload: Record<string, any>) {
  const { data } = await http.patch<RssSubscriptionItem>(`/subscriptions/rss/${id}`, payload, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}
export async function deleteRssSub(id: number) {
  await http.delete(`/subscriptions/rss/${id}`)
}
export async function syncRssSub(id: number) {
  const { data } = await http.post<Record<string, any>>(`/subscriptions/rss/${id}/sync`)
  return data
}
export async function fetchRssSubItems(id: number, limit = 50) {
  const { data } = await http.get<{ items: RssFeedEntryItem[] }>(`/subscriptions/rss/${id}/items`, { params: { limit } })
  return data.items
}

export async function fetchTmdbSubs() {
  const { data } = await http.get<{ items: TmdbSubscriptionItem[] }>('/subscriptions/tmdb')
  return data.items
}
export async function createTmdbSub(payload: Record<string, any>) {
  const { data } = await http.post<TmdbSubscriptionItem>('/subscriptions/tmdb', payload)
  return data
}
export async function updateTmdbSub(id: number, payload: Record<string, any>) {
  const { data } = await http.patch<TmdbSubscriptionItem>(`/subscriptions/tmdb/${id}`, payload, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}
export async function deleteTmdbSub(id: number) {
  await http.delete(`/subscriptions/tmdb/${id}`)
}
export async function syncTmdbSub(id: number) {
  const { data } = await http.post<Record<string, any>>(`/subscriptions/tmdb/${id}/sync`)
  return data
}
export async function createTaskFromExtendedSubItem(payload: {
  source: 'keyword' | 'rss' | 'tmdb'
  subscription_id: number
  title: string
  media_type?: string
  tmdb_id?: number | null
  shareurl?: string | null
  rss_item_id?: number | null
  match_index?: number | null
}) {
  const { data } = await http.post<{ ok: boolean; task_id: number | null; action?: string; message: string }>(
    '/subscriptions/extended/create-task',
    payload,
    { headers: { 'X-Silent-Toast': '1' } },
  )
  return data
}

// ---------------- F-078 Cloud Drive Files & Audited Trash ----------------
export interface DriveFileEntry {
  fid: string
  name: string
  path: string
  is_dir: boolean
  size: number
  updated_at?: string | number | null
}

export interface DriveFileListResult {
  ok: boolean
  account_id: number
  account_name: string
  drive_type: string
  delete_semantics?: 'recycle' | 'permanent' | 'unknown'
  supports_recycle?: boolean
  soft_delete_enabled?: boolean
  path: string
  dir_fid?: string
  source: 'live' | 'cache'
  items: DriveFileEntry[]
}

export interface DriveTrashTarget {
  fid: string
  path: string
  name: string
  is_dir: boolean
  size: number
}

export interface DriveTrashResult {
  ok: boolean
  dry_run: boolean
  account_id: number
  account_name: string
  drive_type: string
  delete_semantics?: 'recycle' | 'permanent' | 'unknown'
  soft_delete_available?: boolean
  will_soft_delete?: boolean
  soft_deleted?: boolean
  source?: 'native' | 'soft_delete' | 'permanent'
  dst_path?: string
  dst_paths?: string[]
  record_ids?: number[]
  keep_days?: number
  count: number
  trashed_count?: number
  max_batch?: number
  preview_token?: string
  targets: DriveTrashTarget[]
  unresolved_paths?: string[]
  message: string
}

export interface DriveTrashEntry {
  record_id: string
  id?: number
  fid: string
  name: string
  src_path?: string
  dst_path?: string
  is_dir: boolean
  size: number
  deleted_at?: string | number | null
  deleted_by?: string
  reason?: string | null
  purge_after?: string | null
  left_days?: number | null
}

export interface DriveTrashListResult {
  ok: boolean
  supported: boolean
  source?: 'native' | 'soft_delete' | 'unsupported'
  delete_semantics?: 'recycle' | 'permanent' | 'unknown'
  supports_recycle?: boolean
  restorable?: boolean
  cleanable?: boolean
  native_recycle_available?: boolean
  soft_delete_available?: boolean
  account_id: number
  account_name: string
  drive_type: string
  items: DriveTrashEntry[]
  message: string
}

export async function listDriveAccountFiles(
  accountId: number,
  params?: { path?: string; fid?: string | null; use_cache?: boolean },
) {
  const { data } = await http.get<DriveFileListResult>(`/drive-accounts/${accountId}/files`, {
    params: {
      path: params?.path || '/',
      ...(params?.fid ? { fid: params.fid } : {}),
      ...(params?.use_cache ? { use_cache: true } : {}),
    },
  })
  return data
}

export async function trashDriveAccountFiles(
  accountId: number,
  payload: { fids?: string[]; paths?: string[]; dry_run: boolean; confirm: boolean; permanent?: boolean; preview_token?: string; reason?: string },
) {
  const { data } = await http.post<DriveTrashResult>(`/drive-accounts/${accountId}/trash`, payload)
  return data
}

export async function listDriveAccountTrash(
  accountId: number,
  params?: { page?: number; size?: number; scope?: 'auto' | 'soft_delete' | 'native' },
) {
  const { data } = await http.get<DriveTrashListResult>(`/drive-accounts/${accountId}/trash`, { params })
  return data
}

export async function cleanDriveAccountNativeTrash(
  accountId: number,
  payload: { record_ids?: string[] | null; confirm: boolean },
) {
  const { data } = await http.post<{ ok: boolean; cleaned: number; message: string }>(
    `/drive-accounts/${accountId}/trash/native-clean`,
    payload,
  )
  return data
}

export async function restoreDriveAccountTrash(accountId: number, recordIds: string[]) {
  const { data } = await http.post<{ ok: boolean; restored_count: number; message: string }>(
    `/drive-accounts/${accountId}/trash/restore`,
    { record_ids: recordIds },
  )
  return data
}

// ---------------- F-064 / F-073 / R2-80 Task Auto-Search Trigger ----------------
export interface TaskAutoSearchResult {
  ok?: boolean
  queued?: boolean
  already_running?: boolean
  task_id?: number
  checked?: boolean
  updated?: boolean
  reason?: string
  message?: string
  old_shareurl?: string
  new_shareurl?: string
  season?: number | null
  episode?: number | null
  taskname?: string
}

export async function triggerTaskAutoSearch(taskId: number) {
  const { data } = await http.post<TaskAutoSearchResult>(`/tasks/${taskId}/auto-search`, { confirm: true })
  return data
}

// ---------------- F-087 Task Read-Only Transfer Plan Preview ----------------
export interface TaskTransferPlanItem {
  fid: string
  name: string
  target_name: string
  rel_path: string
  size: number
  is_video: boolean
  action?: 'save' | 'upgrade_replace' | string
  ep_key?: string | null
  quality?: string | null
  quality_label?: string | null
  hdr_tag?: string | null
  replace_old_name?: string | null
  replace_old_quality?: string | null
  same_stem_preserve_progress?: boolean
}

export interface TaskTransferPlanWaitingItem {
  fid?: string
  name: string
  rel_path?: string
  size: number
  action?: string
  reason?: string
  ep_key?: string | null
  quality?: string | null
  quality_label?: string | null
  hdr_tag?: string | null
  wait_deadline?: string | null
}

export interface TaskTransferPlanSkippedItem {
  name: string
  size: number
  reason: string
  category: string
  action?: string
  ep_key?: string | null
  quality?: string | null
  quality_label?: string | null
  wait_deadline?: string | null
}

export interface TaskTransferPlanResult {
  ok: boolean
  dry_run: boolean
  zero_link_preview?: boolean
  task_id: number
  taskname: string
  shareurl: string
  savepath: string
  account_name: string
  dedup_enabled: boolean
  only_after_episode?: number | null
  library_matched_files: number
  total_share_files: number
  total_share_bytes: number
  transfer_count: number
  transfer_bytes: number
  remaining_bytes?: number | null
  required_bytes?: number
  risk_file_count?: number
  skipped_count: number
  skipped_library_count: number
  skipped_dest_count: number
  skipped_filter_count: number
  skipped_junk_count?: number
  skipped_quality_count?: number
  waiting_count?: number
  upgrade_count?: number
  wait_deadline?: string | null
  quality_policy?: {
    enabled: boolean
    profile: string
    source: string
    mode: string
    target_quality: string
  }
  items_to_transfer: TaskTransferPlanItem[]
  waiting_items?: TaskTransferPlanWaitingItem[]
  skipped_items: TaskTransferPlanSkippedItem[]
  message: string
  reason?: string
}

export async function previewTaskTransferPlan(taskId: number) {
  const { data } = await http.post<TaskTransferPlanResult>(`/tasks/${taskId}/plan-transfer`)
  return data
}

// ---------------- F-072 Library Health Weekly Report ----------------
export interface LibraryHealthCounts {
  duplicate: number
  low_bitrate: number
  quality_unknown?: number
  no_subtitle: number
  unknown_subtitle?: number
  no_poster: number
  bad_naming: number
}

export interface LibraryHealthSampleItem {
  path: string
  account_id?: number | null
  account_name?: string
  size?: number | null
  detail?: string
  reason?: string
  estimated?: boolean
  severity?: 'severe' | 'info'
  resolution_tier?: string
  bitrate_mbps?: number | null
  media_kind?: string
  peers?: string[]
}

export interface LibraryHealthReport {
  log_id?: number
  action?: string
  scanned_at: string | null
  root: string
  total_videos: number
  total_works: number
  ignored_count?: number
  duration_ms: number
  summary?: string | null
  counts: LibraryHealthCounts
  severe_counts?: LibraryHealthCounts
  info_counts?: LibraryHealthCounts
  severe_total?: number
  info_total?: number
  samples: Record<keyof LibraryHealthCounts, LibraryHealthSampleItem[]>
}

export interface LibraryHealthTrendPoint {
  log_id: number
  action: string
  scanned_at: string | null
  total_videos: number
  total_works: number
  counts: LibraryHealthCounts
}

export interface LibraryRootOption {
  path: string
  label: string
  badge: string
  kind: 'all' | 'drive' | 'media_dir'
}

export interface LibraryHealthLatestResult {
  active_mediainfo_job_id?: string | null
  ok: boolean
  has_report: boolean
  running: boolean
  job_id?: string | null
  available_roots?: string[]
  root_groups?: Record<'all' | 'drives' | 'media_dirs', LibraryRootOption[]>
  latest: LibraryHealthReport | null
  trend: LibraryHealthTrendPoint[]
}

export interface LibraryHealthJobState {
  ok: boolean
  job_id: string
  status: 'queued' | 'running' | 'completed' | 'failed'
  root?: string
  error?: string | null
  message?: string
  report?: LibraryHealthReport | null
}

export async function fetchLibraryHealthLatest(trendLimit = 8, signal?: AbortSignal) {
  const { data } = await http.get<LibraryHealthLatestResult>('/library-health/latest', {
    signal,
    params: { trend_limit: trendLimit },
  })
  return data
}

export async function startLibraryHealthScan(payload?: { root?: string; send_notify?: boolean }) {
  const { data } = await http.post<LibraryHealthJobState>('/library-health/scan', payload || {})
  return data
}

export async function fetchLibraryHealthJob(jobId: string) {
  const { data } = await http.get<LibraryHealthJobState>(`/library-health/jobs/${encodeURIComponent(jobId)}`)
  return data
}

export interface LibraryMediainfoSyncResult {
  ok: boolean
  root: string
  partial: boolean
  truncated: boolean
  remaining: number | null
  failed_libraries: number
  ambiguous_skipped: number
  write_failed: number
  write_failed_samples: Array<{ file_id: string, error: string, errno: number | null }>
  dry_run?: boolean
  strm_root: string
  total_strm: number
  matched_emby: number
  written: number
  created?: number
  merged?: number
  skipped_existing: number
  incomplete_existing?: number
  would_create?: number
  would_merge?: number
  would_overwrite?: number
  unprobed_in_emby: number
  probed_count: number
  probed_success: number
  unmatched_strm: number | null
  rescanned: boolean
  targets: Array<{
    target_id: number
    name: string
    ok: boolean
    matched: number
    written: number
    unprobed: number
    message: string
  }>
  unprobed_samples: string[]
  planned_samples?: Array<{
    path: string
    action: string
    filled_fields: string[]
    has_emby_bitrate: boolean
  }>
  message: string
}

export interface MediainfoJob {
  ok?: boolean
  job_id: string
  accepted?: boolean
  status: 'queued' | 'running' | 'completed' | 'partial' | 'failed' | 'cancelled'
  root?: string
  progress_pct?: number
  total_strm?: number
  skipped_no_sha1?: number
  cache_errors?: number
  sha1_matched?: number
  ff_cache_hits?: number
  rejected_poisoned?: number
  emby_matched?: number
  written?: number
  skipped_existing?: number
  result?: LibraryMediainfoSyncResult | null
  message?: string
  error?: string | null
}

export interface MediainfoCacheConfig {
  local_head_probe_enabled: boolean
  local_head_probe_max_files: number
  local_head_probe_skip_high_risk: boolean
  enabled: boolean
  provider_mode: 'off' | 'custom_only' | 'official_pro' | 'auto'
  custom_ff_base_url: string
  custom_ff_api_token?: string
  official_pro_enabled: boolean
  batch_size: number
  timeout_sec: number
}

const mediainfoHeaders = { 'X-Silent-Toast': '1' }
const cacheConfigPath = '/library-health/mediainfo-cache-config'

export async function fetchMediainfoCacheConfig(signal?: AbortSignal) {
  const { data } = await http.get<MediainfoCacheConfig>(
    cacheConfigPath, { signal, headers: mediainfoHeaders },
  )
  return data
}

export async function updateMediainfoCacheConfig(payload: MediainfoCacheConfig, signal?: AbortSignal) {
  const { data } = await http.put<MediainfoCacheConfig>(cacheConfigPath, payload, { signal, headers: mediainfoHeaders })
  return data
}

export async function fetchMediainfoJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.get<MediainfoJob>(
    `/library-health/mediainfo-jobs/${encodeURIComponent(jobId)}`, { signal, headers: mediainfoHeaders },
  )
  return data
}

export async function cancelMediainfoJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.post<MediainfoJob>(
    `/library-health/mediainfo-jobs/${encodeURIComponent(jobId)}/cancel`, null, { signal, headers: mediainfoHeaders },
  )
  return data
}

export async function syncLibraryMediainfo(payload?: {
  use_sha1_cache?: boolean
  use_emby_sync?: boolean
  async_job?: boolean
  signal?: AbortSignal
  root?: string
  overwrite?: boolean
  probe_missing?: boolean
  max_probe?: number
  rescan_health?: boolean
  dry_run?: boolean
}) {
  const { signal, ...body } = payload || {}
  const { data } = await http.post<LibraryMediainfoSyncResult | MediainfoJob>(
    '/library-health/sync-mediainfo',
    body,
    { signal, headers: mediainfoHeaders, timeout: body.async_job ? 50000 : 120000 },
  )
  return data
}

export async function downloadLibraryHealthExport(format: 'csv' | 'json' = 'csv', root = '/') {
  const { data } = await http.get<Blob>('/library-health/export', {
    params: { format, root },
    responseType: 'blob',
  })
  return data
}
