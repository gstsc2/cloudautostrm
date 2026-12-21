import { http } from '@/api/http'

// ---------------- 115 磁力订阅源 & 广告文件过滤 ----------------
export interface MagnetPreset {
  id: string
  name: string
  url: string
  kind: 'torznab' | 'magnet_rss'
  note: string
}

export interface OfflineAdFilterConfig {
  enabled: boolean
  blocked_extensions: string[]
  blocked_keywords: string[]
  custom_regexes: string[]
  min_video_size_mb: number
  delete_small_txt: boolean
  small_txt_max_kb: number
  remove_empty_dirs: boolean
}

export interface OfflineAdFilterRunResult {
  ok: boolean
  dry_run: boolean
  account_name?: string
  save_dir: string
  scanned_files: number
  matched_count: number
  deleted_count: number
  deleted_dirs: number
  items: Array<{ fid: string; path: string; name: string; size: number; is_dir: boolean; reason: string }>
  message: string
}

export interface MagnetSubscriptionItem {
  id: string
  name: string
  keyword: string
  enabled: boolean
  source_keys: string[]
  include_regex: string
  exclude_regex: string
  min_size_mb: number
  max_size_mb: number
  account_name: string
  savepath: string
  ad_filter_enabled: boolean
  max_per_run: number
  submitted_count: number
  last_run_at: string | null
  last_matched: number
  last_submitted: number
  last_error: string | null
}

export async function fetchMagnetPresets() {
  const { data } = await http.get<{ presets: MagnetPreset[] }>('/offline-tasks/magnet-presets')
  return data.presets || []
}

export async function fetchOfflineAdFilterConfig() {
  const { data } = await http.get<OfflineAdFilterConfig>('/offline-tasks/ad-filter/config')
  return data
}

export async function saveOfflineAdFilterConfig(payload: Partial<OfflineAdFilterConfig>) {
  const { data } = await http.put<OfflineAdFilterConfig>('/offline-tasks/ad-filter/config', payload)
  return data
}

export async function runOfflineAdFilter(payload: { account_name?: string; save_dir: string; dry_run: boolean }) {
  const { data } = await http.post<OfflineAdFilterRunResult>('/offline-tasks/ad-filter/run', payload)
  return data
}

export async function fetchMagnetSubscriptions() {
  const { data } = await http.get<{ items: MagnetSubscriptionItem[] }>('/offline-tasks/subscriptions')
  return data.items || []
}

export async function createMagnetSubscription(payload: Partial<MagnetSubscriptionItem> & { keyword: string }) {
  const { data } = await http.post<MagnetSubscriptionItem>('/offline-tasks/subscriptions', payload)
  return data
}

export async function updateMagnetSubscription(subId: string, payload: Partial<MagnetSubscriptionItem>) {
  const { data } = await http.patch<MagnetSubscriptionItem>(`/offline-tasks/subscriptions/${encodeURIComponent(subId)}`, payload)
  return data
}

export async function deleteMagnetSubscription(subId: string) {
  const { data } = await http.delete<{ ok: boolean }>(`/offline-tasks/subscriptions/${encodeURIComponent(subId)}`)
  return data
}

export async function runMagnetSubscription(subId: string, dryRun = false) {
  const { data } = await http.post<{
    ok: boolean
    dry_run: boolean
    total_candidates: number
    matched_count: number
    submitted_count: number
    preview_items: Array<Record<string, any>>
    errors: string[]
  }>(`/offline-tasks/subscriptions/${encodeURIComponent(subId)}/run`, { dry_run: dryRun })
  return data
}

// ---------------- Telegram 机器人 & MTProto 群组监控 ----------------
export interface TelegramBotFullConfig {
  enabled: boolean
  configured: boolean
  token: string
  user_id: string
  api_host: string
  proxy_scheme: string
  proxy_host: string
  proxy_port: string
  proxy_auth: string
  auto_save_enabled: boolean
  allowed_chat_ids: string[]
  include_keywords: string[]
  exclude_keywords: string[]
  offline_account_name: string
  offline_savepath: string
  share_savepath: string
  auto_execute_share: boolean
  reply_in_chat: boolean
}

export interface TelegramBotStatus {
  enabled: boolean
  channel_enabled: boolean
  has_token: boolean
  user_id: number
  proxy_source?: 'telegram' | 'outbound_proxy' | 'direct' | string
  proxy_summary?: string
  healthy?: boolean
  last_update_id: number
  last_polled_at: string | null
  last_error: string | null
  last_error_hint?: string | null
}

export interface TelegramBotTestResult {
  ok: boolean
  step?: string
  bot_username?: string | null
  bot_name?: string | null
  message_id?: number | null
  proxy_source?: string
  proxy_summary?: string
  message: string
  raw_error?: string | null
}

export interface TelegramLogItem {
  id: number
  created_at: string | null
  action: string
  status: string
  trigger: string
  summary: string
  error_message: string | null
  detail: Record<string, any>
}

export interface TelegramChatItem {
  id: string
  title: string
  username: string
  type: string
  enabled?: boolean
  unread_count?: number
}

export interface TelegramUserMonitorConfig {
  enabled: boolean
  logged_in: boolean
  telethon_available: boolean
  api_id: string
  api_hash: string
  phone: string
  proxy_scheme: string
  proxy_host: string
  proxy_port: string
  proxy_username: string
  proxy_password: string
  monitored_chats: TelegramChatItem[]
  include_keywords: string[]
  exclude_keywords: string[]
  offline_account_name: string
  offline_savepath: string
  share_savepath: string
  auto_execute_share: boolean
}

export interface TelegramUserMonitorStatus {
  telethon_available: boolean
  enabled: boolean
  logged_in: boolean
  running: boolean
  connected: boolean
  monitored_count: number
  captured_count: number
  last_event_at: string | null
  last_error: string | null
  proxy_source?: string
  proxy_summary?: string
}

export interface TelegramCaptureItem {
  id: string
  created_at: string
  source: string
  chat_id: string
  chat_title: string
  drive_type: string
  title: string
  url: string
  status: string
  task_id: number | null
  account_name: string
  message: string
}

export async function fetchTelegramBotConfig() {
  const { data } = await http.get<TelegramBotFullConfig>('/telegram/bot/config')
  return data
}

export async function saveTelegramBotConfig(payload: Partial<TelegramBotFullConfig>) {
  const { data } = await http.put<TelegramBotFullConfig>('/telegram/bot/config', payload)
  return data
}

export async function fetchTelegramBotStatus() {
  const { data } = await http.get<TelegramBotStatus>('/telegram/bot/status')
  return data
}

export async function testTelegramBot() {
  const { data } = await http.post<TelegramBotTestResult>('/telegram/bot/test', undefined, { timeout: 35000 })
  return data
}

export async function fetchTelegramLogs(limit = 50) {
  const { data } = await http.get<{ items: TelegramLogItem[] }>('/telegram/logs', { params: { limit } })
  return data.items || []
}

export async function fetchTelegramUserMonitorConfig() {
  const { data } = await http.get<TelegramUserMonitorConfig>('/telegram/user-monitor/config')
  return data
}

export async function saveTelegramUserMonitorConfig(payload: Partial<TelegramUserMonitorConfig>) {
  const { data } = await http.put<TelegramUserMonitorConfig>('/telegram/user-monitor/config', payload)
  return data
}

export interface TelegramResolveChatResult {
  ok: boolean
  chat: TelegramChatItem
  joined: boolean
  already_monitored: boolean
  warning: string | null
  monitored_chats: TelegramChatItem[]
  message: string
}

export async function resolveTelegramUserMonitorChat(payload: {
  chat_ref: string
  auto_join: boolean
  add_to_monitor: boolean
}) {
  const { data } = await http.post<TelegramResolveChatResult>('/telegram/user-monitor/resolve-chat', payload)
  return data
}

export async function fetchTelegramUserMonitorStatus() {
  const { data } = await http.get<TelegramUserMonitorStatus>('/telegram/user-monitor/status')
  return data
}

export async function sendTelegramUserAuthCode(payload: {
  api_id: string
  api_hash: string
  phone: string
  proxy_scheme?: string
  proxy_host?: string
  proxy_port?: string
  proxy_username?: string
  proxy_password?: string
}) {
  const { data } = await http.post<{ ok: boolean; session_id: string; message: string }>(
    '/telegram/user-monitor/auth/send-code',
    payload,
  )
  return data
}

export async function verifyTelegramUserAuthCode(payload: { session_id: string; code: string; password?: string }) {
  const { data } = await http.post<{ ok: boolean; needs_2fa: boolean; message: string; user?: Record<string, any> }>(
    '/telegram/user-monitor/auth/verify',
    payload,
  )
  return data
}

export async function logoutTelegramUserMonitor() {
  const { data } = await http.post<{ ok: boolean; message: string }>('/telegram/user-monitor/auth/logout')
  return data
}

export async function fetchTelegramUserDialogs(limit = 100) {
  const { data } = await http.get<{ items: TelegramChatItem[] }>('/telegram/user-monitor/dialogs', { params: { limit } })
  return data.items || []
}

export async function scanTelegramRecentMessages(limitPerChat = 20, dryRun = false) {
  const { data } = await http.post<{
    ok: boolean
    dry_run: boolean
    scanned_chats: number
    scanned_messages: number
    matched_links: number
    processed: number
    results: TelegramCaptureItem[]
  }>('/telegram/user-monitor/scan-recent', { limit_per_chat: limitPerChat, dry_run: dryRun })
  return data
}

export async function fetchTelegramCaptures(limit = 100) {
  const { data } = await http.get<{ items: TelegramCaptureItem[] }>('/telegram/captures', { params: { limit } })
  return data.items || []
}

export async function retryTelegramCapture(captureId: string) {
  const { data } = await http.post<TelegramCaptureItem>(`/telegram/captures/${encodeURIComponent(captureId)}/retry`)
  return data
}

export async function testTelegramExtract(text: string, dryRun = true) {
  const { data } = await http.post<{
    ok: boolean
    matched_links: number
    processed: number
    skipped_reason?: string
    results: TelegramCaptureItem[]
  }>('/telegram/captures/test-extract', { text, dry_run: dryRun })
  return data
}
