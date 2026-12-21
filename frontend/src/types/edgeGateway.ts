export type EdgeGatewayScope = 'redirect_only' | 'stream_headers'

export type EdgeSecretStatus = 'encrypted_ok' | 'plaintext' | 'empty' | 'corrupted' | string

export type EdgeOnlineStatus = 'online' | 'offline' | 'never_connected' | 'disabled' | string

export interface EdgeHeartbeatMeta {
  agent_version?: string | null
  active_sessions?: number
  active_302_sessions?: number
  active_proxy_sessions?: number
  proxy_mbps?: number
  redirect_estimated_mbps?: number
  l1_hit_rate?: number
  l2_hit_rate?: number
  failovers_total?: number
  uptime_sec?: number
}

export interface EdgeGatewayNode {
  id?: number
  node_id: string
  name: string
  scope: EdgeGatewayScope
  invalidate_webhook_url: string | null
  allowed_cidrs: string | null
  group_name?: string | null
  admin_url?: string | null
  allowed_drives?: string | null
  max_resolve_qps?: number
  max_proxy_mbps?: number | null
  max_proxy_streams?: number | null
  proxy_policy_revision?: number
  effective_max_proxy_mbps?: number
  effective_max_proxy_streams?: number
  quota_source?: EdgeQuotaSource
  enabled: boolean
  has_secret: boolean
  secret_status?: EdgeSecretStatus
  online_status?: EdgeOnlineStatus
  last_seen_at: string | null
  last_ip: string | null
  last_heartbeat_at?: string | null
  heartbeat_meta?: EdgeHeartbeatMeta | null
  last_webhook_at?: string | null
  last_webhook_status?: 'ok' | 'failed' | string | null
  last_webhook_latency_ms?: number | null
  last_webhook_error?: string | null
  consecutive_webhook_failures?: number
  key_rotation_grace_active?: boolean
  prev_secret_expires_at?: string | null
  created_at: string
  updated_at: string
}

export interface EdgePairPayload {
  origin_url?: string | null
  scope?: EdgeGatewayScope
}

export interface EdgePairResult {
  ok: boolean
  protocol: string
  pair_code: string
  origin_url: string
  scope: EdgeGatewayScope
  pairing_token: string
  expires_in: number
  expires_at: string
}

export interface EdgeNodeCreatePayload {
  name: string
  scope?: EdgeGatewayScope
  invalidate_webhook_url?: string | null
  allowed_cidrs?: string | null
  group_name?: string | null
  admin_url?: string | null
  allowed_drives?: string | null
  max_resolve_qps?: number
  max_proxy_mbps?: number | null
  max_proxy_streams?: number | null
  enabled?: boolean
}

export type EdgeQuotaSource = 'custom' | 'inherited' | 'disabled'

export interface EdgeNodeQuotaFields {
  max_proxy_mbps?: number | null
  max_proxy_streams?: number | null
}

export interface EdgeNodeEffectiveQuotaFields {
  effective_max_proxy_mbps?: number
  effective_max_proxy_streams?: number
  quota_source?: EdgeQuotaSource
  proxy_policy_revision?: number
}

export type EdgeGatewayNodeWithQuota = EdgeGatewayNode & EdgeNodeQuotaFields & EdgeNodeEffectiveQuotaFields

export type EdgeNodeCreatePayloadWithQuota = EdgeNodeCreatePayload & EdgeNodeQuotaFields

export type EdgeNodeUpdatePayloadWithQuota = EdgeNodeUpdatePayload & EdgeNodeQuotaFields

export interface EdgeNodeCreateResult extends EdgeGatewayNodeWithQuota {
  ok?: boolean
  protocol?: string
  node_secret: string
}

export interface EdgeNodeUpdatePayload {
  name?: string
  scope?: EdgeGatewayScope
  invalidate_webhook_url?: string | null
  allowed_cidrs?: string | null
  group_name?: string | null
  admin_url?: string | null
  allowed_drives?: string | null
  max_resolve_qps?: number
  max_proxy_mbps?: number | null
  max_proxy_streams?: number | null
  enabled?: boolean
}

export interface EdgeNodeRotateSecretResult {
  ok: boolean
  node_id: string
  node_secret: string
  rotated_at: string
  grace_seconds?: number
  prev_secret_expires_at?: string | null
}

export interface EdgeBatchToggleResult {
  ok: boolean
  updated: number
  enabled: boolean
}

export interface EdgeNodeDeleteResult {
  ok: boolean
  deleted?: boolean
  node_id: string
}

export interface EdgeWebhookTestResult {
  ok: boolean
  node_id: string
  webhook_url: string
  http_status: number | null
  latency_ms: number
  pong: boolean
  evicted: number
  error: string | null
}

export interface EdgeInvalidateAllPayload {
  group_name?: string | null
  node_ids?: string[]
  drive?: string
  clear_all?: boolean
}

export interface EdgeInvalidateNodeResult {
  node_id: string
  name: string
  ok: boolean
  http_status: number | null
  latency_ms: number
  evicted: number
  error: string | null
}

export interface EdgeInvalidateAllResult {
  ok: boolean
  sent: number
  failed: number
  skipped: number
  results: EdgeInvalidateNodeResult[]
}
