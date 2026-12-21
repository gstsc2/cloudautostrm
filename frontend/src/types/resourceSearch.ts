export type ResourceSearchSourceKey = 'net' | 'tg_web' | 'mikan' | 'cloudsaver' | 'pansou' | 'juying' | 're0' | 'torznab' | 'magnet_rss' | 'tg_user'

export const RESOURCE_SEARCH_SOURCE_LABELS: Record<string, string> = {
  net: '内置聚合',
  tg_web: 'Telegram 公开频道',
  mikan: '蜜柑动漫',
  cloudsaver: 'CloudSaver',
  pansou: 'PanSou',
  juying: '聚影（jying.top）',
  re0: 'RE0 / 影巢 (re0.me)',
  torznab: 'Torznab 磁力源',
  magnet_rss: '磁力 RSS 聚合',
  tg_user: 'Telegram 频道（已绑定账号）',
}

export type ResourceSearchSourceItem = {
  key: ResourceSearchSourceKey
  enabled: boolean
  configured?: boolean
  token_configured?: boolean
  password_configured?: boolean
  checkin_enabled?: boolean
  checkin_is_gambler?: boolean
  last_checkin_at?: string | null
  last_checkin_result?: string | null
  drive_scopes?: string[]
  default_drive_scopes?: string[]
  drive_scopes_source?: 'default' | 'explicit' | string
  server?: string | null
  username?: string | null
  password?: string | null
  token?: string | null
  tg_monitored_chats_count?: number | null
  tg_monitor_connected?: boolean | null
  tg_monitor_running?: boolean | null
  default_channels?: string[]
  default_channel_labels?: Record<string, string>
  effective_channels_count?: number | null
  proxy_mode?: string | null
  proxy_summary?: string | null
}

export type ResourceSearchSourceCheckinResult = {
  ok: boolean
  source_key: string
  checked_today: boolean
  points_awarded: number
  my_total_days?: number | null
  today?: string | null
  next_reset_at?: string | null
  message: string
}

export type ResourceSearchSourceListResponse = {
  sources: ResourceSearchSourceItem[]
}

export type TaskSuggestionAlternative = {
  shareurl: string
  drive_type?: string | null
  account_name?: string | null
  priority?: number | null
  source?: string | null
  taskname?: string | null
}

export type TaskSuggestionItem = {
  /** 用户已在预览中确认目录（含根目录），不要再次自动下钻。 */
  directorySelected?: boolean
  taskname: string
  shareurl: string
  content?: string | null
  datetime?: string | null
  channel?: string | null
  source?: string | null
  source_key?: string | null
  drive_type?: string | null
  account_name?: string | null
  priority?: number | null
  group_key?: string | null
  group_size?: number
  alternatives?: TaskSuggestionAlternative[]
  requires_offline?: boolean
  offline_targets?: Array<{ account_name: string; drive_type: string }>
  verify?: boolean | null
  verifyStatus?: 'verifying' | 'verified' | 'unverified'
  rank_score?: number | null
  quality_label?: string | null
  episode_hint?: string | null
  merged_sources?: string[]
  maxFileSize?: number | null
  isLargest?: boolean
}

export type TaskSuggestionResponse = {
  success: boolean
  data: TaskSuggestionItem[]
  message?: string | null
}

export type TaskSuggestionVerifyItem = {
  shareurl: string
  drive_type?: string | null
  ok: boolean
  message?: string | null
  pdir_fid?: string | null
  max_file_size?: number | null
  latest_video?: Record<string, any> | null
  is_largest?: boolean
}

export type TaskSuggestionVerifyResponse = {
  items: TaskSuggestionVerifyItem[]
  total: number
  valid: number
  invalid: number
}

