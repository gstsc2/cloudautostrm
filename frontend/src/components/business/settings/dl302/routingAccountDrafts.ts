import type { RoutingAccountPatchPayload, RoutingWorkbenchAccountRow } from '@/api/dl302'
import type { AccountTopology, RoutingOffloadMode } from '@/types/dl302'
import { isExistingOnly } from './routingPolicy'

export interface AccountRowDraft {
  priority: number
  capacity_warning_threshold: number
  dl2_weight: number
  dl2_max_qps: string
  dl2_daily_redirect_limit: string
  master_playback_policy: 'inherit' | 'master_active' | 'master_fallback_only' | 'master_storage_only'
  strict_lease_max_ips: string
  ip_switch_cooldown_min: string
  account_group: string
  proxy_url: string
  clear_proxy: boolean
  scan_rps: string
  scan_concurrency: string
  offload_mode: RoutingOffloadMode
  replica_cache_dir: string
  replica_quota_gb: number
  seed_max_file_size_gb: string
  seed_min_free_gb: string
  daily_share_limit: string
  always_proxy: boolean
  always_proxy_baseline?: boolean
}

function savedOffloadMode(acc: RoutingWorkbenchAccountRow, node?: AccountTopology): AccountRowDraft['offload_mode'] {
  const mode = node?.offload_mode
  if (isExistingOnly(mode) || isExistingOnly(acc.offload_mode)) return 'existing_only'
  if (acc.offload_mode === 'post_ingest_mirror' || acc.offload_mode === 'jit') return acc.offload_mode
  if (mode === 'post_ingest_mirror' || mode === 'jit' || mode === 'auto') return mode
  return 'auto'
}

// A topology-only override is a saved limit too. Compare against the same values on submit.
function savedGuard(acc: RoutingWorkbenchAccountRow, node?: AccountTopology) {
  const ips = acc.strict_lease_max_ips ?? (node?.custom_max_egress || null)
  const seconds = acc.ip_switch_cooldown_sec || (node?.custom_ip_history_min ?? 0) * 60
  const minutes = seconds > 0 ? String(Math.round(seconds / 6) / 10) : ''
  return { ips, seconds, minutes }
}

export function accountDraft(acc: RoutingWorkbenchAccountRow, node?: AccountTopology): AccountRowDraft {
  const guard = savedGuard(acc, node)
  const initialAlwaysProxy = Boolean(node?.always_proxy ?? acc.always_proxy ?? false)
  return {
    priority: acc.priority,
    capacity_warning_threshold: acc.capacity_warning_threshold ?? 85,
    dl2_weight: acc.dl2_weight,
    dl2_max_qps: acc.dl2_max_qps != null ? String(acc.dl2_max_qps) : '',
    dl2_daily_redirect_limit: acc.dl2_daily_redirect_limit != null ? String(acc.dl2_daily_redirect_limit) : '',
    master_playback_policy: acc.master_playback_policy,
    strict_lease_max_ips: guard.ips != null ? String(guard.ips) : '',
    ip_switch_cooldown_min: guard.minutes,
    account_group: acc.account_group || '',
    proxy_url: '',
    clear_proxy: false,
    scan_rps: acc.scan_rps != null ? String(acc.scan_rps) : '',
    scan_concurrency: acc.scan_concurrency != null ? String(acc.scan_concurrency) : '',
    offload_mode: savedOffloadMode(acc, node),
    replica_cache_dir: acc.replica_cache_dir || '/_cloudautostrm_play_cache',
    replica_quota_gb: acc.replica_quota_gb ?? 200,
    seed_max_file_size_gb: acc.seed_max_file_size_gb != null ? String(acc.seed_max_file_size_gb) : '',
    seed_min_free_gb: acc.seed_min_free_gb != null ? String(acc.seed_min_free_gb) : '',
    daily_share_limit: acc.daily_share_limit != null ? String(acc.daily_share_limit) : '',
    always_proxy: initialAlwaysProxy,
    always_proxy_baseline: initialAlwaysProxy,
  }
}

function normalizedGuardValue(raw: string, max: number, allowZero = false): number | null {
  if (!raw.trim()) return null
  const value = Number(raw)
  if (!Number.isFinite(value) || value < 0) return null
  if (value === 0) return allowZero ? 0 : null
  return Math.min(max, Math.max(1, Math.round(value)))
}

export function accountPatches(
  accounts: RoutingWorkbenchAccountRow[],
  accountDrafts: Record<number, AccountRowDraft>,
  topology: Map<number, AccountTopology>,
  allowProxy: boolean,
): RoutingAccountPatchPayload[] {
  const patches: RoutingAccountPatchPayload[] = []
  for (const orig of accounts) {
    const draft = accountDrafts[orig.id]
    if (!draft) continue
    const qpsNum = draft.dl2_max_qps.trim() ? Number(draft.dl2_max_qps) : null
    const dailyNum = draft.dl2_daily_redirect_limit.trim() ? Number(draft.dl2_daily_redirect_limit) : null
    const patch: RoutingAccountPatchPayload = { account_id: orig.id }
    if (Number(draft.priority) !== orig.priority) {
      patch.priority = Number(draft.priority) || 0
    }
    if (Number(draft.capacity_warning_threshold) !== (orig.capacity_warning_threshold ?? 85)) {
      patch.capacity_warning_threshold = Math.max(1, Math.min(100, Math.round(Number(draft.capacity_warning_threshold) || 85)))
    }
    if (Number(draft.dl2_weight) !== orig.dl2_weight) {
      patch.dl2_weight = Math.max(0, Math.min(100, Math.round(Number(draft.dl2_weight) || 0)))
    }
    if ((qpsNum ?? null) !== (orig.dl2_max_qps ?? null)) {
      patch.dl2_max_qps = qpsNum != null && Number.isFinite(qpsNum) && qpsNum > 0
        ? Math.min(50, Math.round(qpsNum * 100) / 100) : null
    }
    if ((dailyNum ?? null) !== (orig.dl2_daily_redirect_limit ?? null)) {
      patch.dl2_daily_redirect_limit = dailyNum != null && Number.isFinite(dailyNum) && dailyNum > 0
        ? Math.min(1_000_000, Math.round(dailyNum)) : null
    }
    if (draft.master_playback_policy !== orig.master_playback_policy) {
      patch.master_playback_policy = draft.master_playback_policy
    }
    const guard = savedGuard(orig, topology.get(orig.id))
    const slmNum = draft.strict_lease_max_ips.trim() !== '' ? Math.max(0, Math.min(100, Math.round(Number(draft.strict_lease_max_ips)))) : null
    if (slmNum !== guard.ips) {
      patch.strict_lease_max_ips = slmNum != null && Number.isFinite(slmNum) ? slmNum : -1
    }
    if (draft.ip_switch_cooldown_min.trim() !== guard.minutes) {
      const cdSec = draft.ip_switch_cooldown_min.trim() !== '' ? Math.max(0, Math.min(86400, Math.round(Number(draft.ip_switch_cooldown_min) * 60))) : 0
      if (cdSec !== guard.seconds) {
        patch.ip_switch_cooldown_sec = Number.isFinite(cdSec) ? cdSec : 0
      }
    }
    if (draft.account_group.trim() !== (orig.account_group || '').trim()) {
      patch.account_group = draft.account_group.trim().slice(0, 48)
    }
    if (allowProxy && draft.clear_proxy) {
      patch.clear_proxy = true
    } else if (allowProxy && draft.proxy_url.trim()) {
      patch.proxy_url = draft.proxy_url.trim()
    }
    const sRps = draft.scan_rps.trim() ? Number(draft.scan_rps) : null
    if ((sRps ?? null) !== (orig.scan_rps ?? null)) {
      patch.scan_rps = sRps != null && Number.isFinite(sRps) && sRps > 0 ? Math.min(20, Math.round(sRps * 100) / 100) : 0
    }
    const sConc = draft.scan_concurrency.trim() ? Math.round(Number(draft.scan_concurrency)) : null
    if ((sConc ?? null) !== (orig.scan_concurrency ?? null)) {
      patch.scan_concurrency = sConc != null && Number.isFinite(sConc) && sConc > 0 ? Math.min(16, sConc) : 0
    }
    if (draft.offload_mode !== savedOffloadMode(orig, topology.get(orig.id))) {
      patch.offload_mode = draft.offload_mode
    }
    if (draft.replica_cache_dir.trim() && draft.replica_cache_dir.trim() !== (orig.replica_cache_dir || '/_cloudautostrm_play_cache')) {
      patch.replica_cache_dir = draft.replica_cache_dir.trim()
    }
    if (Number(draft.replica_quota_gb) !== (orig.replica_quota_gb ?? 200)) {
      patch.replica_quota_gb = Math.max(0, Math.min(1_000_000, Math.round(Number(draft.replica_quota_gb) || 0)))
    }
    const maxFileGb = normalizedGuardValue(draft.seed_max_file_size_gb, 10_000)
    if (maxFileGb !== (orig.seed_max_file_size_gb ?? null)) {
      patch.seed_max_file_size_gb = maxFileGb ?? 0
    }
    const minFreeGb = normalizedGuardValue(draft.seed_min_free_gb, 100_000)
    if (minFreeGb !== (orig.seed_min_free_gb ?? null)) {
      patch.seed_min_free_gb = minFreeGb ?? 0
    }
    const shareLim = normalizedGuardValue(draft.daily_share_limit, 2000, true)
    if (shareLim !== (orig.daily_share_limit ?? null)) {
      patch.daily_share_limit = shareLim ?? -1
    }
    const savedAlwaysProxy = Boolean(topology.get(orig.id)?.always_proxy ?? orig.always_proxy ?? false)
    const baselineAlwaysProxy = draft.always_proxy_baseline ?? savedAlwaysProxy
    if (Boolean(draft.always_proxy) !== baselineAlwaysProxy && Boolean(draft.always_proxy) !== savedAlwaysProxy) {
      patch.always_proxy = Boolean(draft.always_proxy)
    }
    if (Object.keys(patch).length > 1) patches.push(patch)
  }
  return patches
}
