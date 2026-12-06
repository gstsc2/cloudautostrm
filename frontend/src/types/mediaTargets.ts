/**
 * 媒体库目标（自建外部媒体库：Emby / Plex / fnv）的前端类型。
 *
 * 字段以后端为准：
 * - GET    /api/media-targets
 * - POST   /api/media-targets
 * - PATCH  /api/media-targets/{id}
 * - DELETE /api/media-targets/{id}
 * - POST   /api/media-targets/{id}/test
 * - POST   /api/media-targets/{id}/refresh
 * - GET    /api/media-targets/{id}/logs?limit=50
 */

/** 媒体库类型：emby / plex / fnv */
export type MediaTargetKind = 'emby' | 'plex' | 'fnv'

/** 刷新日志触发器：manual 手动 / post_process 整理后自动 */
export type MediaRefreshTrigger = 'manual' | 'post_process'

export type MediaTargetItem = {
  id: number
  name: string
  kind: string
  url: string
  /** 后端只回 ***（有值）或 null（无值），编辑时留空表示不修改 */
  token: string | null
  username?: string | null
  password?: string | null
  secret?: string | null
  api_key?: string | null
  extra_config?: Record<string, unknown> | null
  library_id_or_path: string | null
  path_prefix: string | null
  enabled: boolean
  last_test_at: string | null
  last_test_ok: boolean | null
  last_error: string | null
  created_at: string | null
  updated_at: string | null
}

export type MediaTargetPayload = {
  name: string
  kind: MediaTargetKind
  url: string
  /** 传 *** 或不传 = 保持原 token */
  token?: string
  username?: string | null
  password?: string
  secret?: string
  api_key?: string
  extra_config?: Record<string, unknown> | null
  library_id_or_path: string | null
  path_prefix: string | null
  enabled: boolean
}

export type MediaTargetCreatePayload = MediaTargetPayload

/** 编辑时只传改过的字段；敏感字段留空则不传（不修改） */
export type MediaTargetUpdatePayload = Partial<MediaTargetPayload>

/** 弹窗提交体：敏感字段为空串表示不修改（编辑时留空） */
export type MediaTargetFormPayload = Omit<MediaTargetPayload, 'token' | 'password' | 'secret' | 'api_key'> & {
  token?: string
  password?: string
  secret?: string
  api_key?: string
}

export type RemoteLibraryItem = {
  id: string
  name: string
  type: string
  paths: string[]
}

export type RemoteLibrariesResult = {
  ok: boolean
  target_id: number
  kind: string
  libraries: RemoteLibraryItem[]
  message: string | null
}

/** POST /media-targets/{id}/test 与 /refresh 的返回 */
export type MediaTargetActionResult = {
  ok: boolean
  message: string
  /** 仅 refresh 返回：本次触发的刷库路径数 */
  refreshed?: number
  /** v2.50.0 (Opt #3): 测试连接时自动比对 VirtualFolders 路径映射的告警 */
  mapping_warning?: string | null
}

export type MediaTargetRefreshPayload = {
  paths?: string[]
}

export type MediaRefreshLogItem = {
  id: number
  target_id: number
  kind: string
  trigger: string
  success: boolean
  message: string | null
  /** 后端把 detail_json 解析后再回出来，可能是对象或原始字符串 */
  detail?: unknown
  created_at: string | null
}
