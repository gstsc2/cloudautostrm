import { http } from '@/api/http'
import type { Cloud189FamilyItem, DriveAccountItem, DriveAccountLsdirCacheRefreshResult, DriveAccountLsdirCacheStatus, DriveTypeItem, PluginItem, PluginTriggerType } from '@/types/extensions'

export async function fetchDriveAccounts() {
  const { data } = await http.get<DriveAccountItem[]>('/drive-accounts')
  return data
}

export async function fetchCloud189Families(accountId: number) {
  const { data } = await http.get<{ items: Cloud189FamilyItem[] }>(`/drive-accounts/${accountId}/cloud189/families`, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data.items || []
}

export interface DriveAccountPreviewBrowseItem {
  fid: string
  name: string
  path: string
  is_dir: boolean
}

export interface DriveAccountPreviewBrowseResult {
  path: string
  breadcrumbs: Array<{ name: string; path: string }>
  items: DriveAccountPreviewBrowseItem[]
  truncated: boolean
}

export async function previewBrowseDriveAccountDirs(payload: {
  drive_type: string
  config?: Record<string, any>
  cookie?: string
  account_id?: number
  path?: string
}) {
  const { data } = await http.post<DriveAccountPreviewBrowseResult>('/drive-accounts/preview-browse', payload, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function fetchDriveTypes() {
  const { data } = await http.get<DriveTypeItem[]>('/drive-accounts/types')
  return data
}

export async function createDriveAccount(payload: {
  name: string
  drive_type: string
  cookie?: string
  config?: Record<string, any>
  enabled: boolean
  is_default: boolean
  priority?: number
  capacity_warning_threshold?: number
  promote_master_account_id?: number | null
}) {
  const { data } = await http.post<DriveAccountItem>('/drive-accounts', payload)
  return data
}

export async function updateDriveAccount(
  accountId: number,
  payload: Partial<{
    name: string
    cookie: string
    config: Record<string, any>
    enabled: boolean
    is_default: boolean
    priority: number
    capacity_warning_threshold: number
  }>,
) {
  const { data } = await http.patch<DriveAccountItem>(`/drive-accounts/${accountId}`, payload)
  return data
}

export async function fetchDriveAccountReferences(accountId: number) {
  const { data } = await http.get<{
    account_id: number
    account_name: string
    total: number
    references: Record<string, number>
  }>(`/drive-accounts/${accountId}/references`, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function setDriveAccountStatus(accountId: number, enabled: boolean, options?: { silentToast?: boolean }) {
  const headers: Record<string, string> = {}
  if (options?.silentToast) headers['X-Silent-Toast'] = '1'
  const { data } = await http.patch<DriveAccountItem>(`/drive-accounts/${accountId}/status`, { enabled }, { headers })
  return data
}

export async function setDriveAccountDefault(accountId: number) {
  const { data } = await http.post<DriveAccountItem>(`/drive-accounts/${accountId}/default`)
  return data
}

export async function deleteDriveAccount(accountId: number, force = false, demoteSubPlayers = false) {
  const params: Record<string, boolean> = {}
  if (force) params.force = true
  if (demoteSubPlayers) params.demote_sub_players = true
  const { data } = await http.delete<{
    ok: boolean
    disabled?: Record<string, number>
    demoted_sub_players?: Array<{ account_id: number; drive_type: string; account_name: string }>
  }>(
    `/drive-accounts/${accountId}`,
    { params: Object.keys(params).length ? params : undefined },
  )
  return data
}

export async function clearDriveAccountCooldown(accountId: number) {
  const { data } = await http.post<{ ok: boolean; account_id: number; cleared: boolean }>(
    `/drive-accounts/${accountId}/clear-cooldown`, null, { headers: { 'X-Silent-Toast': '1' } },
  )
  return data
}

export async function probeDriveAccount(accountId: number, options?: { silentToast?: boolean }) {
  const headers: Record<string, string> = {}
  if (options?.silentToast) headers['X-Silent-Toast'] = '1'
  const { data } = await http.post<DriveAccountItem>(`/drive-accounts/${accountId}/probe`, null, { headers })
  return data
}

export async function refreshDriveAccountLsdirCache(
  accountId: number,
  payload?: { rescan_static?: boolean; force_empty_overwrite?: boolean },
) {
  const { data } = await http.post<DriveAccountLsdirCacheRefreshResult>(`/drive-accounts/${accountId}/lsdir-cache/refresh`, payload || {})
  return data
}

export interface DriveProtocolDiagnosticResult {
  schema_version: string
  captured_at: string
  account_id: number
  drive_type: string
  channel: string
  profile: {
    page_size_hint: number
    default_rps: number
    max_concurrency: number
  }
  active_overrides: Record<string, any>
  privacy_guarantee: string
  diagnosis: {
    status: 'ok' | 'protocol_drift' | 'auth_expired' | 'rate_limit' | 'risk_control' | 'error' | string
    failed_stage: string | null
    error_kind: string | null
    summary: string
    recommendation: string
  }
  steps: Record<string, any>
  http_traces: Array<{
    request: {
      method: string
      host: string
      path: string
      query_keys: Record<string, string>
      channel: string
    }
    response: {
      http_status: number
      content_type: string
      elapsed_ms: number
      is_json: boolean
      schema_skeleton: any
      status_fields: Record<string, any>
      body_kind: string
    }
  }>
}

export async function runDriveProtocolDiagnostic(
  accountId: number,
  payload?: { sample_path?: string; include_download_probe?: boolean },
  signal?: AbortSignal,
) {
  const { data } = await http.post<DriveProtocolDiagnosticResult>(
    `/drive-accounts/${accountId}/protocol-diagnostic`,
    payload || {},
    { headers: { 'X-Silent-Toast': '1' }, signal },
  )
  return data
}

export async function refreshDriveAccountProfilesAsync(accountIds?: number[]) {
  const { data } = await http.post<import('@/types/extensions').BulkDriveProbeStatus>(
    '/drive-accounts/refresh-profiles/async',
    accountIds && accountIds.length ? { account_ids: accountIds } : {},
  )
  return data
}

export async function fetchBulkDriveProbeStatus(signal?: AbortSignal) {
  const { data } = await http.get<import('@/types/extensions').BulkDriveProbeStatus>(
    '/drive-accounts/refresh-profiles/status',
    { headers: { 'X-Silent-Toast': '1' }, signal },
  )
  return data
}

export async function batchDriveAccountAction(payload: import('@/types/extensions').DriveAccountBatchActionPayload) {
  const { data } = await http.post<{
    ok: boolean
    action: string
    updated_count?: number
    updated_ids?: number[]
    skipped?: Array<{ account_id?: number; name?: string; reason: string }>
    running?: boolean
    total?: number
    message?: string
  }>('/drive-accounts/batch-action', payload)
  return data
}

export async function batchImportDriveAccounts(payload: import('@/types/extensions').DriveAccountBatchImportPayload) {
  const { data } = await http.post<{
    ok: boolean
    created_count: number
    created_ids: number[]
    skipped: Array<{ index: number; name: string; reason: string }>
    errors: Array<{ index: number; name: string; reason: string }>
    probe_job?: import('@/types/extensions').BulkDriveProbeStatus
  }>('/drive-accounts/batch-import', payload)
  return data
}

export async function batchRefreshDriveLsdirCache(accountIds: number[], rescanStatic = false) {
  const { data } = await http.post<{ ok: boolean; job_id?: string; queued?: number; message?: string }>(
    '/drive-accounts/lsdir-cache/refresh',
    { account_ids: accountIds, rescan_static: rescanStatic },
  )
  return data
}

export async function fetchDriveAccountLsdirCacheStatuses() {
  const { data } = await http.get<{ items: DriveAccountLsdirCacheStatus[] }>('/drive-accounts/lsdir-cache/status', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data.items || []
}

export async function fetchDriveScanProfiles() {
  const { data } = await http.get<{ profiles: Record<string, import('@/types/extensions').DriveScanProfileItem> }>(
    '/drive-accounts/scan-profiles',
    { headers: { 'X-Silent-Toast': '1' } },
  )
  return data.profiles || {}
}

export async function signInDriveAccount(accountId: number, options?: { silentToast?: boolean }) {
  const headers: Record<string, string> = {}
  if (options?.silentToast) headers['X-Silent-Toast'] = '1'
  const { data } = await http.post(`/drive-accounts/${accountId}/sign-in`, null, {
    params: { async: 1 },
    headers,
  })
  return data as any
}

export async function getDriveAccountSignInJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.get(`/drive-accounts/sign-in-jobs/${jobId}`, { signal })
  return data as any
}

export async function startDriveAccountAuth(accountId: number) {
  const { data } = await http.post<DriveAccountItem>(`/drive-accounts/${accountId}/auth/start`, null, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function startDriveAccountOpenToken(accountId: number) {
  const { data } = await http.post<DriveAccountItem>(`/drive-accounts/${accountId}/auth/open-token/start`, null, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function startDriveAccountSmsAuth(accountId: number, payload?: { phone?: string }) {
  const { data } = await http.post(`/drive-accounts/${accountId}/auth/sms/start`, payload || {}, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as {
    account_id: number
    drive_type: string
    method: 'sms'
    session_id: string
    payload: Record<string, any>
  }
}

export async function startPreCreateSmsAuth(payload: {
  drive_type: string
  phone?: string
  config?: Record<string, any>
}) {
  const { data } = await http.post('/drive-accounts/auth/sms/start', payload, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as {
    account_id: number
    drive_type: string
    method: 'sms'
    session_id: string
    payload: Record<string, any>
  }
}

export async function submitPreCreateSmsAuth(sessionId: string, code: string) {
  const { data } = await http.post(
    `/drive-accounts/auth/sms/${sessionId}/submit`,
    { code },
    { headers: { 'X-Silent-Toast': '1' } },
  )
  return data as {
    confirmed: boolean
    drive_type: string
    session_id: string
    config_patch: Record<string, any>
    message: string
  }
}

export async function startDriveAccountQrcodeAuth(accountId: number, payload?: { client_type?: string }) {
  const { data } = await http.post(`/drive-accounts/${accountId}/auth/qrcode/start`, payload || {}, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as any
}

export async function startPreCreateQrcodeAuth(payload: {
  drive_type: string
  client_type?: string
  config?: Record<string, any>
}) {
  const { data } = await http.post('/drive-accounts/auth/qrcode/start', payload, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as {
    account_id: number
    drive_type: string
    method: 'qrcode'
    session_id: string
    payload: Record<string, any>
  }
}

export async function pollPreCreateQrcodeAuth(sessionId: string, options?: { wait?: number }) {
  const { data } = await http.post(`/drive-accounts/auth/qrcode/${sessionId}/poll`, null, {
    params: options?.wait !== undefined ? { wait: options.wait } : undefined,
    timeout: 15000,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as {
    confirmed: boolean
    status: string
    message: string
    drive_type: string
    session_id: string
    payload: Record<string, any>
    config_patch: Record<string, any>
  }
}

export async function pollDriveAccountQrcodeAuth(sessionId: string, options?: { wait?: number }) {
  const { data } = await http.post<
    {
      confirmed: boolean
      status: string
      message?: string
      account_id?: number
      drive_type?: string
      session_id?: string
      payload?: Record<string, any>
      account?: DriveAccountItem
    } & Partial<DriveAccountItem>
  >(`/drive-accounts/auth/${sessionId}/qrcode/poll`, null, {
    params: options?.wait !== undefined ? { wait: options.wait } : undefined,
    timeout: 15000,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function submitDriveAccountCaptcha(sessionId: string, code: string) {
  const { data } = await http.post<DriveAccountItem>(
    `/drive-accounts/auth/${sessionId}/captcha`,
    { code },
    { headers: { 'X-Silent-Toast': '1' } },
  )
  return data
}

export async function sendDriveAccountSms(sessionId: string, payload?: { phone?: string; captcha_code?: string }) {
  const { data } = await http.post(`/drive-accounts/auth/${sessionId}/sms/send`, payload || {}, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as any
}

export async function submitDriveAccountSms(sessionId: string, code: string) {
  const { data } = await http.post<DriveAccountItem>(
    `/drive-accounts/auth/${sessionId}/sms/submit`,
    { code },
    { headers: { 'X-Silent-Toast': '1' } },
  )
  return data
}

export async function fetchDriveAccountAuthSession(sessionId: string) {
  const { data } = await http.get(`/drive-accounts/auth/${sessionId}`, { headers: { 'X-Silent-Toast': '1' } })
  return data as any
}

export async function fetchDriveAccountProbeScheduler() {
  const { data } = await http.get('/drive-accounts/probe/scheduler')
  return data as any
}

export async function patchDriveAccountProbeScheduler(
  payload: Partial<{ enabled: boolean; crontab: string; timezone: string; enabled_only: boolean; sign_in_enabled: boolean }>,
) {
  const { data } = await http.patch('/drive-accounts/probe/scheduler', payload)
  return data as any
}

export async function refreshDriveAccountProfiles() {
  const { data } = await http.post<DriveAccountItem[]>('/drive-accounts/refresh-profiles')
  return data
}

export interface Drive115LifeDeltaResult {
  ok: boolean
  account_id: number
  begin_time: number
  end_time: number
  total_events: number
  mutation_events: number
  matched_dirs: string[]
  refreshed_paths?: string[]
  refreshed_dirs: number
  cached_items: number
  failed_dirs: number
  cursor_ts: number
  strm_triggered: boolean
  message: string
}

export type Drive115LifeEventItem = {
  id: string
  behavior_type: number
  label: string
  file_id?: string
  parent_id?: string
  file_name: string
  path?: string
  pick_code?: string
  is_dir?: boolean
  action?: string
  update_time: number
}

export type Drive115LifeStatus = {
  ok: boolean
  account_id: number
  account_name: string
  enabled?: boolean
  has_cookie: boolean
  life_delta_enabled: boolean
  life_delta_interval_minutes: number
  life_realtime_enabled?: boolean
  life_realtime_interval_seconds?: number
  life_delete_sync_strm?: boolean
  fast_flat_scan_enabled?: boolean
  realtime_daemon?: {
    running: boolean
    watched_count: number
    total_polls: number
    total_events_applied: number
  }
  life_option_enabled: boolean
  active_channel: string
  in_web_fallback: boolean
  web_fallback_until: number
  proapi_405_count: number
  last_event_ts: number
  last_event_id: number
  updated_at: number
  last_events: number
  last_mutation_events: number
  last_refreshed_dirs: number
  last_direct_ops: number
  last_strm_ops?: { added?: number; updated?: number; removed?: number }
  recent_events: Drive115LifeEventItem[]
}

export type Drive115LifeCheckStep = {
  step: string
  label: string
  ok: boolean
  detail: string
}

export type Drive115LifeCheckResult = {
  ok: boolean
  account_id: number
  account_name: string
  channel?: string
  lookback_hours?: number
  steps: Drive115LifeCheckStep[]
  sample_events: Drive115LifeEventItem[]
  message: string
}

export async function fetchDriveAccount115LifeStatus(accountId: number) {
  const { data } = await http.get<Drive115LifeStatus>(`/drive-accounts/${accountId}/115-life-status`)
  return data
}

export async function checkDriveAccount115LifeHealth(
  accountId: number,
  payload?: { lookback_hours?: number; ensure_enable?: boolean },
) {
  const { data } = await http.post<Drive115LifeCheckResult>(
    `/drive-accounts/${accountId}/115-life-check`,
    payload || { lookback_hours: 24, ensure_enable: true },
  )
  return data
}

export async function triggerDriveAccount115LifeDelta(
  accountId: number,
  payload?: { since_ts?: number; lookback_hours?: number; reset_cursor?: boolean; trigger_strm?: boolean },
) {
  const { data } = await http.post<Drive115LifeDeltaResult>(
    `/drive-accounts/${accountId}/115-life-delta`,
    payload || { trigger_strm: true },
  )
  return data
}

export async function fetchPlugins() {
  const { data } = await http.get<PluginItem[]>('/plugins')
  return data
}

export async function refreshPlugins() {
  const { data } = await http.post<PluginItem[]>('/plugins/refresh')
  return data
}

export async function updatePlugin(pluginKey: string, payload: Partial<{ enabled: boolean; priority: number; config: Record<string, any> }>) {
  const { data } = await http.patch<PluginItem>(`/plugins/${pluginKey}`, payload)
  return data
}

export async function fetchSyncPlugins() {
  const { data } = await http.get<PluginItem[]>('/sync-plugins')
  return data
}

export async function refreshSyncPlugins() {
  const { data } = await http.post<PluginItem[]>('/sync-plugins/refresh')
  return data
}

export async function updateSyncPlugin(pluginKey: string, payload: Partial<{ enabled: boolean; priority: number; config: Record<string, any> }>) {
  const { data } = await http.patch<PluginItem>(`/sync-plugins/${pluginKey}`, payload)
  return data
}

export interface PluginUploadPolicy {
  upload_enabled: boolean
  strict_ast: boolean
  max_bytes: number
  timeout_sec: number
  max_calls_per_min: number
  max_consecutive_errors: number
  default_disabled: boolean
  admin_only: boolean
}

export async function fetchPluginUploadPolicy() {
  const { data } = await http.get<PluginUploadPolicy>('/plugins/upload-policy', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function downloadPluginTemplate(kind: PluginTriggerType) {
  const endpoint = kind === 'sync' ? '/sync-plugins/template' : '/plugins/template'
  const res = await http.get<Blob>(endpoint, {
    params: kind === 'sync' ? undefined : { kind },
    responseType: 'blob',
  })
  const filenameMap: Record<PluginTriggerType, string> = {
    cas: 'my_custom_webhook.py',
    sync: 'my_sync_webhook.py',
    organize: 'my_organize_webhook.py',
    schedule: 'my_scheduled_checkin.py',
  }
  return { blob: res.data, filename: filenameMap[kind] || 'my_custom_plugin.py' }
}

export async function uploadCustomPlugin(kind: PluginTriggerType, file: File, overwrite = false) {
  const endpoint = kind === 'sync' ? '/sync-plugins/upload' : '/plugins/upload'
  const form = new FormData()
  form.append('file', file)
  const { data } = await http.post<PluginItem>(endpoint, form, {
    params: { overwrite },
    headers: { 'Content-Type': 'multipart/form-data' },
  })
  return data
}

export async function deleteCustomPlugin(kind: PluginTriggerType, pluginKey: string) {
  const endpoint = kind === 'sync' ? `/sync-plugins/${encodeURIComponent(pluginKey)}` : `/plugins/${encodeURIComponent(pluginKey)}`
  const { data } = await http.delete<{ ok: boolean; plugin_key: string }>(endpoint)
  return data
}

export interface PluginDryRunResult {
  ok: boolean
  plugin_key: string
  kind: PluginTriggerType
  class_name?: string
  is_active: boolean
  hooks: string[]
  task_before_tested?: boolean
  duration_ms: number
  message: string
  error: string | null
}

export interface PluginScheduleRunResult {
  ok: boolean
  plugin_key: string
  triggered_by?: string
  duration_ms: number
  message: string
  output?: any
}

export interface PluginRuntimeLogEntry {
  at: string
  hook: string
  ok: boolean
  duration_ms: number
  message: string
  circuit_tripped?: boolean
}

export interface PluginRuntimeLogsResult {
  plugin_key: string
  consecutive_errors: number
  max_consecutive_errors: number
  circuit_open: boolean
  circuit_reason: string | null
  logs: PluginRuntimeLogEntry[]
}

export async function testCustomPlugin(kind: PluginTriggerType, pluginKey: string) {
  const endpoint = kind === 'sync' ? `/sync-plugins/${encodeURIComponent(pluginKey)}/test` : `/plugins/${encodeURIComponent(pluginKey)}/test`
  const { data } = await http.post<PluginDryRunResult>(endpoint)
  return data
}

export async function runScheduledPlugin(pluginKey: string) {
  const { data } = await http.post<PluginScheduleRunResult>(`/plugins/${encodeURIComponent(pluginKey)}/run`)
  return data
}

export async function fetchCustomPluginLogs(kind: PluginTriggerType, pluginKey: string) {
  const endpoint = kind === 'sync' ? `/sync-plugins/${encodeURIComponent(pluginKey)}/logs` : `/plugins/${encodeURIComponent(pluginKey)}/logs`
  const { data } = await http.get<PluginRuntimeLogsResult>(endpoint)
  return data
}

// ===== v2.40.0 / v2.46.0 扩展中心（插件市场源 + 6 大分类 + 4 种触发器 + AI 一句话生成插件） =====

export interface PluginMarketSource {
  id?: string
  name: string
  repo_url: string
  manifest_url: string
  proxy_prefix: string
  enabled: boolean
}

export interface PluginMarketPermissions {
  network_access: boolean
  file_access: boolean
  hooks: string[]
  imports: string[]
}

export interface PluginMarketItem {
  id: string
  kind: PluginTriggerType
  plugin_key: string
  filename: string
  name: string
  version: string
  author: string
  category: string
  description: string
  tags: string[]
  source_name: string
  source_url: string
  has_inline_code: boolean
  installed: boolean
  installed_version: string | null
  has_update: boolean
  permissions: PluginMarketPermissions
}

export interface PluginMarketCatalogResult {
  kind: 'all' | PluginTriggerType
  items: PluginMarketItem[]
  sources_count: number
  source_errors: Array<{ source: string; error: string }>
  fetched_at: string
}

export interface PluginInspectReport {
  ok: boolean
  filename: string
  plugin_key: string
  class_name: string
  version: string | null
  hooks: string[]
  imports: string[]
  network_access: boolean
  file_access: boolean
  config_fields_count: number
  violations: string[]
  error: string | null
}

export interface PluginMarketPreviewResult {
  filename: string
  code: string
  inspect: PluginInspectReport
}

export interface PluginAIGenerateResult {
  ok: boolean
  kind: PluginTriggerType
  filename: string
  plugin_key: string
  class_name: string
  version: string
  code: string
  repaired: boolean
  inspect: PluginInspectReport
  dry_run_ok: boolean
  dry_run_message: string
}

export async function fetchPluginMarketSources() {
  const { data } = await http.get<{ sources: PluginMarketSource[] }>('/plugins/market/sources', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data.sources || []
}

export async function savePluginMarketSources(sources: PluginMarketSource[]) {
  const { data } = await http.put<{ sources: PluginMarketSource[] }>('/plugins/market/sources', { sources })
  return data.sources || []
}

export async function fetchPluginMarketCatalog(kind: 'all' | PluginTriggerType = 'all') {
  const { data } = await http.get<PluginMarketCatalogResult>('/plugins/market/catalog', {
    params: { kind },
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function previewPluginMarketItem(payload: {
  kind: PluginTriggerType
  recipe_id?: string
  source_url?: string
  filename?: string
}) {
  const { data } = await http.post<PluginMarketPreviewResult>('/plugins/market/preview', payload)
  return data
}

export async function installPluginFromHub(payload: {
  kind: PluginTriggerType
  recipe_id?: string
  source_url?: string
  filename?: string
  code?: string
  overwrite?: boolean
}) {
  const { data } = await http.post<{
    ok: boolean
    kind: PluginTriggerType
    plugin_key: string
    module_name: string
    version: string | null
    enabled: boolean
  }>('/plugins/market/install', payload)
  return data
}

export async function generatePluginWithAI(payload: {
  kind: 'auto' | PluginTriggerType
  prompt: string
  plugin_key?: string
}) {
  const { data } = await http.post<PluginAIGenerateResult>('/plugins/ai-generate', payload, {
    timeout: 120_000,
  })
  return data
}

export type BuiltinExtensionModuleKey =
  | 'pt_qb'
  | 'music_strm'
  | 'edge_gateway'
  | 'site_checkin'
  | 'library_health'
  | 'openlist_bridge'
  | 'openlist_drive'

export interface BuiltinExtensionModuleItem {
  module_key: BuiltinExtensionModuleKey
  badge_label?: string | null
  name: string
  description: string
  category: string
  enabled: boolean
  pro_required?: boolean
  licensed?: boolean
  explicit: boolean
  inferred_enabled: boolean
  can_write: boolean
  action_label: string
  modal_width: string
}

export async function fetchBuiltinExtensionModules(): Promise<BuiltinExtensionModuleItem[]> {
  const { data } = await http.get<{ items: BuiltinExtensionModuleItem[] }>('/extensions/builtin-modules', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data.items || []
}

export async function toggleBuiltinExtensionModule(
  moduleKey: BuiltinExtensionModuleKey,
  enabled: boolean,
): Promise<{ ok: boolean; module_key: BuiltinExtensionModuleKey; name: string; enabled: boolean }> {
  const { data } = await http.patch<{
    ok: boolean
    module_key: BuiltinExtensionModuleKey
    name: string
    enabled: boolean
  }>(`/extensions/builtin-modules/${encodeURIComponent(moduleKey)}`, { enabled })
  return data
}
