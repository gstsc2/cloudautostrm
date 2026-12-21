import { http } from '@/api/http'
import type { EdgeGatewayNodeWithQuota, EdgeHeartbeatMeta, EdgeQuotaSource } from '@/types/edgeGateway'

export interface EdgeFleetNode extends Pick<EdgeGatewayNodeWithQuota, 'name' | 'node_id' | 'group_name' | 'scope' | 'online_status' | 'enabled'> {
  protocol: string
  runtime: string
  agent_version: string
  allocated_quota: { max_streams: number; max_mbps: number; lease_until: number }
  effective_max_proxy_mbps?: number
  effective_max_proxy_streams?: number
  quota_source?: EdgeQuotaSource
  live_metrics: EdgeHeartbeatMeta & {
    bandwidth_utilization_pct: number
    is_bandwidth_saturated: boolean
    resolve_p95_ms: number
    resolve_p50_ms: number
    origin_fallback_total: number
    applied_policy_revision: number
    policy_in_sync: boolean
    delivery_confirmed_total: number
    delivery_abandoned_total: number
    risk_freezes_reported_total: number
  }
}

export interface EdgeFleetDashboard {
  ok: boolean
  protocol: string
  deployment_mode: string
  fleet_summary: {
    total_nodes: number
    enabled_nodes: number
    online_nodes: number
    offline_nodes: number
    saturated_nodes: number
    active_sessions_total: number
    active_302_sessions_total: number
    active_proxy_sessions_total: number
    origin_fallback_total: number
    proxy_mbps_total: number
    redirect_estimated_mbps_total: number
    origin_proxy_mbps?: number
    origin_proxy_streams?: number
    edge_total_proxy_mbps?: number
    edge_total_proxy_streams?: number
    fleet_allocated_streams?: number
    fleet_stream_cap?: number
    global_proxy_budget?: {
      max_streams: number
      allocated_streams: number
      origin_reserved_streams: number
      max_mbps: number
      allocated_mbps: number
      origin_reserved_mbps: number
    }
  }
  nodes: EdgeFleetNode[]
}

export async function fetchEdgeFleetDashboard(signal?: AbortSignal) {
  const { data } = await http.get<EdgeFleetDashboard>('/dl2/edge/dashboard', {
    signal, headers: { 'X-Silent-Toast': '1' },
  })
  return data
}
