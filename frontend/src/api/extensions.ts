import { http } from '@/api/http'
import type { Cloud189FamilyItem, DriveAccountItem, DriveAccountLsdirCacheRefreshResult, DriveAccountLsdirCacheStatus, DriveTypeItem, PluginItem } from '@/types/extensions'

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

export async function deleteDriveAccount(accountId: number, force = false) {
  const { data } = await http.delete<{ ok: boolean; disabled?: Record<string, number> }>(
    `/drive-accounts/${accountId}`,
    { params: force ? { force: true } : undefined },
  )
  return data
}

export async function probeDriveAccount(accountId: number, options?: { silentToast?: boolean }) {
  const headers: Record<string, string> = {}
  if (options?.silentToast) headers['X-Silent-Toast'] = '1'
  const { data } = await http.post<DriveAccountItem>(`/drive-accounts/${accountId}/probe`, null, { headers })
  return data
}

export async function refreshDriveAccountLsdirCache(accountId: number, payload?: { rescan_static?: boolean }) {
  const { data } = await http.post<DriveAccountLsdirCacheRefreshResult>(`/drive-accounts/${accountId}/lsdir-cache/refresh`, payload || {})
  return data
}

export async function fetchDriveAccountLsdirCacheStatuses() {
  const { data } = await http.get<{ items: DriveAccountLsdirCacheStatus[] }>('/drive-accounts/lsdir-cache/status', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data.items || []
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

export async function getDriveAccountSignInJob(jobId: string) {
  const { data } = await http.get(`/drive-accounts/sign-in-jobs/${jobId}`)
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

export async function patchDriveAccountProbeScheduler(payload: Partial<{ enabled: boolean; crontab: string; timezone: string; enabled_only: boolean }>) {
  const { data } = await http.patch('/drive-accounts/probe/scheduler', payload)
  return data as any
}

export async function refreshDriveAccountProfiles() {
  const { data } = await http.post<DriveAccountItem[]>('/drive-accounts/refresh-profiles')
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

export async function downloadPluginTemplate(kind: 'cas' | 'sync') {
  const endpoint = kind === 'cas' ? '/plugins/template' : '/sync-plugins/template'
  const res = await http.get<Blob>(endpoint, { responseType: 'blob' })
  const filename = kind === 'cas' ? 'my_custom_webhook.py' : 'my_sync_webhook.py'
  return { blob: res.data, filename }
}

export async function uploadCustomPlugin(kind: 'cas' | 'sync', file: File, overwrite = false) {
  const endpoint = kind === 'cas' ? '/plugins/upload' : '/sync-plugins/upload'
  const form = new FormData()
  form.append('file', file)
  const { data } = await http.post<PluginItem>(endpoint, form, {
    params: { overwrite },
    headers: { 'Content-Type': 'multipart/form-data' },
  })
  return data
}

export async function deleteCustomPlugin(kind: 'cas' | 'sync', pluginKey: string) {
  const endpoint = kind === 'cas' ? `/plugins/${encodeURIComponent(pluginKey)}` : `/sync-plugins/${encodeURIComponent(pluginKey)}`
  const { data } = await http.delete<{ ok: boolean; plugin_key: string }>(endpoint)
  return data
}

export interface PluginDryRunResult {
  ok: boolean
  plugin_key: string
  kind: 'cas' | 'sync'
  class_name?: string
  is_active: boolean
  hooks: string[]
  task_before_tested?: boolean
  duration_ms: number
  message: string
  error: string | null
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

export async function testCustomPlugin(kind: 'cas' | 'sync', pluginKey: string) {
  const endpoint = kind === 'cas' ? `/plugins/${encodeURIComponent(pluginKey)}/test` : `/sync-plugins/${encodeURIComponent(pluginKey)}/test`
  const { data } = await http.post<PluginDryRunResult>(endpoint)
  return data
}

export async function fetchCustomPluginLogs(kind: 'cas' | 'sync', pluginKey: string) {
  const endpoint = kind === 'cas' ? `/plugins/${encodeURIComponent(pluginKey)}/logs` : `/sync-plugins/${encodeURIComponent(pluginKey)}/logs`
  const { data } = await http.get<PluginRuntimeLogsResult>(endpoint)
  return data
}

// ===== v2.40.0 扩展中心（插件市场源 + AST 权限审计 + AI 一句话生成插件） =====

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
  kind: 'cas' | 'sync'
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
  kind: 'cas' | 'sync'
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
  kind: 'cas' | 'sync'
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

export async function fetchPluginMarketCatalog(kind: 'cas' | 'sync') {
  const { data } = await http.get<PluginMarketCatalogResult>('/plugins/market/catalog', {
    params: { kind },
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function previewPluginMarketItem(payload: {
  kind: 'cas' | 'sync'
  recipe_id?: string
  source_url?: string
  filename?: string
}) {
  const { data } = await http.post<PluginMarketPreviewResult>('/plugins/market/preview', payload)
  return data
}

export async function installPluginFromHub(payload: {
  kind: 'cas' | 'sync'
  recipe_id?: string
  source_url?: string
  filename?: string
  code?: string
  overwrite?: boolean
}) {
  const { data } = await http.post<{
    ok: boolean
    kind: 'cas' | 'sync'
    plugin_key: string
    module_name: string
    version: string | null
    enabled: boolean
  }>('/plugins/market/install', payload)
  return data
}

export async function generatePluginWithAI(payload: {
  kind: 'cas' | 'sync'
  prompt: string
  plugin_key?: string
}) {
  const { data } = await http.post<PluginAIGenerateResult>('/plugins/ai-generate', payload, {
    timeout: 120_000,
  })
  return data
}
