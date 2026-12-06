export type EdgeGatewayScope = 'redirect_only' | 'stream_headers'

export type EdgeSecretStatus = 'encrypted_ok' | 'plaintext' | 'empty' | 'corrupted' | string

export interface EdgeGatewayNode {
  id?: number
  node_id: string
  name: string
  scope: EdgeGatewayScope
  invalidate_webhook_url: string | null
  allowed_cidrs: string | null
  enabled: boolean
  has_secret: boolean
  secret_status?: EdgeSecretStatus
  last_seen_at: string | null
  last_ip: string | null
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
  enabled?: boolean
}

export interface EdgeNodeCreateResult extends EdgeGatewayNode {
  ok?: boolean
  protocol?: string
  node_secret: string
}

export interface EdgeNodeUpdatePayload {
  name?: string
  scope?: EdgeGatewayScope
  invalidate_webhook_url?: string | null
  allowed_cidrs?: string | null
  enabled?: boolean
}

export interface EdgeNodeRotateSecretResult {
  ok: boolean
  node_id: string
  node_secret: string
  rotated_at: string
}

export interface EdgeNodeDeleteResult {
  ok: boolean
  deleted?: boolean
  node_id: string
}
