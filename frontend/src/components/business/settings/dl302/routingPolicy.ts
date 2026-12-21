import type { RoutingAccountPatchPayload, RoutingWorkbenchState } from '@/api/dl302'
import type { AccountTopology, RoutingDeployment, RoutingWorkbenchV2, RoutingPolicyV2 } from '@/types/dl302'

export function isRoutingOffline(state: RoutingWorkbenchV2) {
  return state.authority_ready === false || state.authority_source === 'ledger_db'
}

export function isRoutingSynced(state: RoutingWorkbenchV2) {
  return !isRoutingOffline(state) && state.go_snapshot_synced && !state.go_snapshot_error &&
    state.saved_revision === state.applied_go_revision
}

export const offlineSaveMessage = '已保存（播放服务离线，待恢复后核对）'

export function isExistingOnly(mode: RoutingAccountPatchPayload['offload_mode'] | AccountTopology['offload_mode']) {
  return mode === 'mirror_only' || mode === 'existing_only'
}

export function proxyBudgetError({ environment, proxy }: RoutingDeployment): string {
  if (environment === 'cloud_vps') return ''
  const validStreams = Number.isSafeInteger(proxy.max_streams) && proxy.max_streams >= 0 && proxy.max_streams <= 64
  const validMbps = Number.isSafeInteger(proxy.max_mbps) && proxy.max_mbps >= 0 && proxy.max_mbps <= 10000
  if (!validStreams || !validMbps) {
    return '本机中转路数请填写 0 到 64 的整数，带宽请填写 0 到 10000 的整数。'
  }
  // Both 0 means pure edge mode (origin does zero relay, only 302 redirects).
  if ((proxy.max_streams === 0) !== (proxy.max_mbps === 0)) {
    return '开启本机中转时，路数和带宽都需要大于 0；如果本机不参与中转，请把两项都填为 0。'
  }
  return ''
}

// Project only edited limits. An absent patch must not reset a V2-only setting.
function applyAccountLimits(node: AccountTopology, patch: RoutingAccountPatchPayload) {
  if (patch.replica_cache_dir !== undefined) node.replica_cache_dir = patch.replica_cache_dir
  if (patch.replica_quota_gb !== undefined) {
    node.replica_limit_gib = patch.replica_quota_gb
  }
  if (patch.dl2_max_qps !== undefined) node.max_qps = patch.dl2_max_qps ?? 0
  if (patch.dl2_daily_redirect_limit !== undefined) {
    node.daily_redirect_limit = patch.dl2_daily_redirect_limit ?? 0
  }
  if (patch.strict_lease_max_ips !== undefined) node.custom_max_egress = Math.max(0, patch.strict_lease_max_ips ?? 0)
  if (patch.ip_switch_cooldown_sec !== undefined) node.custom_ip_history_min = Math.ceil(patch.ip_switch_cooldown_sec / 60)
  if (patch.always_proxy !== undefined) node.always_proxy = patch.always_proxy
}

export function buildRoutingPolicy(
  state: Pick<RoutingWorkbenchV2, 'policy_v2'> & Partial<Pick<RoutingWorkbenchState, 'accounts' | 'global_policy'>>,
  deployment: RoutingDeployment,
  storageById: Map<number, boolean>,
  coldMiss: Record<number, boolean>,
  accountUpdates: RoutingAccountPatchPayload[] = [],
  defaultMasterPolicy = state.global_policy?.default_master_policy,
): RoutingPolicyV2 {
  const { environment } = deployment
  const accounts = new Map(state.accounts?.map(account => [account.id, account]))
  const updates = new Map(accountUpdates.map(patch => [patch.account_id, patch]))
  return {
    ...state.policy_v2,
    deployment: {
      ...deployment,
      verified_home_egress: environment === 'home_nas' && deployment.verified_home_egress,
      proxy: environment === 'cloud_vps'
        ? { enabled_drives: [], max_streams: 0, max_mbps: 0 }
        : deployment.proxy,
      ...(environment === 'home_nas' && deployment.lan_exempt_cidrs !== undefined
        ? { lan_exempt_cidrs: deployment.lan_exempt_cidrs.map(s => s.trim()).filter(Boolean) }
        : {}),
    },
    account_topology: state.policy_v2.account_topology.map(node => {
      const storage = storageById.get(node.account_id)
      const account = accounts.get(node.account_id)
      const patch = updates.get(node.account_id)
      const next: AccountTopology = { ...node }
      if (patch?.offload_mode) {
        next.offload_mode = isExistingOnly(patch.offload_mode) ? 'existing_only' : 'auto'
      } else if (isExistingOnly(node.offload_mode) || isExistingOnly(account?.offload_mode)) {
        next.offload_mode = 'existing_only'
      } else if (account?.account_role === 'sub_player' && !node.offload_mode) {
        next.offload_mode = 'auto'
      }
      if (storage == null) return next
      next.role = storage ? 'storage' : node.role === 'storage' ? 'storage_and_playback' : node.role
      next.cold_miss_master_temp_allow = storage && coldMiss[node.account_id] === true
      if (patch) applyAccountLimits(next, patch)
      if (account?.account_role === 'master' || patch?.master_playback_policy) {
        const policy = patch?.master_playback_policy ?? account?.master_playback_policy
        const inheritedChange = policy === 'inherit' && defaultMasterPolicy !== state.global_policy?.default_master_policy
        if (patch?.master_playback_policy || inheritedChange || !node.master_playback_policy) {
          const resolved = policy === 'inherit' ? defaultMasterPolicy : policy
          if (resolved) next.master_playback_policy = resolved
        }
      }
      return next
    }),
  }
}
