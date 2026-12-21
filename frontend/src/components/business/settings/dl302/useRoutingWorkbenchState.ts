import { computed, watch, toRaw, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useToast } from '@/composables/useToast'
import { registerSettingsDirtyChecker } from '@/composables/useSettingsDirtyGuard'
import { getDriveTypeLabel } from '@/utils/driveType'
import { fetchDriveScanProfiles } from '@/api/extensions'
import type { DriveScanProfileItem } from '@/types/extensions'
import { getDriveBuiltinPolicyInfo, replicaJobTypes, routingMessage } from './dl302Guides'
import { fetchPlaybackStats, fetchSeedingDashboard, type PlaybackStats, type PlaybackSeedingDashboard } from '@/api/extensionsHub'
import { fetchEdgeFleetDashboard, type EdgeFleetDashboard } from '@/api/dl302Edge'
import { fetchRiskAlertsConfig, type RiskAlertsConfig } from '@/api/notifications'
import type { RoutingDeployment, RoutingDrive, RoutingPolicyV2 } from '@/types/dl302'
import { buildRoutingPolicy, isRoutingOffline, isRoutingSynced, offlineSaveMessage, proxyBudgetError } from './routingPolicy'
import {
  autoAssignRoutingRoles,
  fetchReplicaJobs, changeReplicaJob, type ReplicaJobsPage,
  fetchRoutingWorkbench,
  fetchDl2Stats,
  fetchDL302Config,
  type Dl2StatsResult,
  releaseRoutingAccountLeases,
  saveRoutingWorkbench,
  simulateRoutingWorkbench,
  triggerRoutingReplicaCleanup,
  updateRoutingAccountRole,
  type RoutingSimulateResult,
  type RoutingWorkbenchAccountRow,
  type RoutingWorkbenchGlobalPolicy,
  type RoutingWorkbenchState,
} from '@/api/dl302'
import { accountDraft, accountPatches, type AccountRowDraft } from './routingAccountDrafts'

const RECOMMENDED_PROXY_DRIVES: readonly RoutingDrive[] = ['quark', 'uc', 'guangya', 'xunlei', 'baidu']
export const jobsSubtitle = '查看后台正在往播放子号复制哪些影片'
export const modalTitles = { jobs: '子号复制队列', cleanup: '子号清理', risk: '风控告警', 'advanced-engine': '更多设置', proxy: '中转与反向代理' }
const ROLE_LABELS: Record<string, string> = {
  standalone: '主存号',
  master: '主存号',
  sub_player: '播放子号',
  cas_backup: '跨盘备份号',
}

const ROLE_DESCRIPTIONS: Record<string, string> = {
  primary: '负责存片、整理和生成播放文件。可以独立播放，也能分配子号。',
  sub_player: '负责播放，可以同时为同一网盘的多个主号服务。',
}

const ROUTE_STRATEGY_LABELS: Record<string, string> = {
  priority: '按顺序',
  weighted_rr: '按比例',
  smart: '自动选',
  sticky_ip: '固定账号',
  least_used: '按流量均衡',
}

const CROSS_DRIVE_LABELS = {
  off: '仅出故障时换',
  wan_only: '仅外网时换',
  always: '优先换其他盘',
}

function percent(rate?: number | null) {
  return rate == null ? '—' : Number((rate * 100).toFixed(1)) + '%'
}

function formatBytesCompact(n: number): string {
  const v = Math.max(0, Number(n || 0))
  if (v >= 1024 ** 3) return `${(v / 1024 ** 3).toFixed(2)} GB`
  if (v >= 1024 ** 2) return `${(v / 1024 ** 2).toFixed(1)} MB`
  return `${Math.round(v / 1024)} KB`
}

function normalizeDriveLabel(raw: string | null | undefined): string {
  const s = String(raw || '').trim().toLowerCase()
  if (s === '189') return getDriveTypeLabel('cloud189')
  if (s === '139') return getDriveTypeLabel('cloud139')
  if (s === '123' || s === '123pan') return '123 云盘'
  return getDriveTypeLabel(s)
}

function formatDurationCompact(sec: number): string {
  const s = Math.max(0, Math.round(Number(sec || 0)))
  const hours = Math.floor(s / 3600)
  const minutes = Math.floor(s % 3600 / 60)
  const seconds = s % 60
  return [hours && `${hours} 小时`, minutes && `${minutes} 分钟`, seconds && `${seconds} 秒`]
    .filter(Boolean).join(' ') || '0 秒'
}

export function useRoutingWorkbenchState() {
  const { toast } = useToast()
  const dl2Stats = ref<Dl2StatsResult | null>(null)
  const quarkDownload = ref(false)
  const releaseHint = '只清除当前和历史观看地址，不会解除风控冷却，也不会重置复制次数。'

  const traffic = ref<PlaybackStats>()
  const seeding = ref<PlaybackSeedingDashboard>()
  const fleet = ref<EdgeFleetDashboard['fleet_summary']>()
  const peak = computed(() => Math.max(1, ...(traffic.value?.trend ?? []).map(point => point.total)))
  const recentSeeds = computed(() => [...(seeding.value?.by_target ?? [])]
    .sort((a, b) => b.last_at.localeCompare(a.last_at)))
  const lifetime = new AbortController()
  let healthRequest = 0

  async function loadHealthStats() {
    void loadPendingJobs()
    const request = ++healthRequest
    const [stats, playback, seeds, edge] = await Promise.allSettled([
      fetchDl2Stats(), fetchPlaybackStats(24, 1), fetchSeedingDashboard(24), fetchEdgeFleetDashboard(lifetime.signal),
    ])
    if (request !== healthRequest || lifetime.signal.aborted) return
    dl2Stats.value = stats.status === 'fulfilled' ? stats.value : null
    traffic.value = playback.status === 'fulfilled' ? playback.value : undefined
    seeding.value = seeds.status === 'fulfilled' ? seeds.value : undefined
    fleet.value = edge.status === 'fulfilled' ? edge.value.fleet_summary : undefined
  }

  const routingStatsById = computed(() => {
    const map = new Map<number, NonNullable<NonNullable<typeof dl2Stats.value>['routing']>['accounts'][number]>()
    for (const item of dl2Stats.value?.routing?.accounts || []) {
      map.set(Number(item.account_id), item)
    }
    return map
  })

  const loading = ref(true)
  const saving = ref(false)
  const autoAssigning = ref(false)
  const cleaningReplicas = ref(false)
  const releasingAccountId = ref<number | null>(null)

  const drawer = ref<keyof typeof modalTitles>()
  const tuningId = ref<number>()
  const pendingJobs = ref<number>()
  let jobsRequest = 0
  async function loadPendingJobs() {
    const request = ++jobsRequest
    try {
      const result = await fetchReplicaJobs({ page: 1 }, lifetime.signal)
      if (request === jobsRequest && !lifetime.signal.aborted) pendingJobs.value = result.summary.pending
    } catch {
      if (request === jobsRequest) pendingJobs.value = undefined
    }
  }

  const risk = ref<RiskAlertsConfig>()
  const riskLoading = ref(false)

  const jobs = ref<ReplicaJobsPage>()
  const priority = ref('')
  const jobState = ref('')
  const jobStates = { '': '全部状态', pending: '排队中', blocked: '已暂停', completed: '已完成', failed: '失败', cancelled: '已取消' }
  const jobPriorities = { '': '全部优先级', ...replicaJobTypes }
  const jobsBusy = ref(false)
  const jobsFailed = ref(false)
  const jobLabels: Record<string, string> = {
    discovered: '排队中', queued: '排队中', completed: '已完成', verified: '已完成', ready: '已完成',
    failed: '失败', cancelled: '已取消', uncertain: '待核对', blocked: '已暂停', planned: '已计划', retry_wait: '等待重试',
  }
  let jobsTimer: ReturnType<typeof setTimeout> | undefined
  async function loadJobs(page = 1, action?: 'retry' | 'cancel' | 'run-once', id?: number) {
    if (jobsBusy.value || drawer.value !== 'jobs' || (action && locked.value)) return
    ++jobsRequest
    clearTimeout(jobsTimer)
    jobsBusy.value = true
    jobsFailed.value = false
    try {
      if (action) {
        await changeReplicaJob(action, lifetime.signal, id)
        toast.success(action === 'run-once' ? '已提交后台任务' : action === 'cancel' ? '任务已取消' : '已重新排队')
      }
      const data = await fetchReplicaJobs({
        page, priority: priority.value || undefined, state: jobState.value || undefined,
      }, lifetime.signal)
      jobs.value = data
      pendingJobs.value = data.summary.pending
      if (drawer.value === 'jobs' && !lifetime.signal.aborted && (action === 'run-once' || data.summary.running)) {
        jobsTimer = setTimeout(() => loadJobs(data.page), 3000)
      }
    } catch {
      jobsFailed.value = true
    } finally {
      jobsBusy.value = false
    }
  }

  const workbench = ref<RoutingWorkbenchState | null>(null)
  const tuningTarget = computed(() => workbench.value?.accounts.find(a => a.id === tuningId.value))
  const activeReqSeq = ref(0)

  const drivePacks = ref<RoutingPolicyV2['drive_packs']>({})
  function getDriveRouteStrategy(driveType: string): string {
    return drivePacks.value[driveType]?.route_strategy || ''
  }
  function setDriveRouteStrategy(driveType: string, val: string) {
    const pack = drivePacks.value[driveType] ??= { enabled: true }
    if (!val) delete pack.route_strategy
    else pack.route_strategy = val as RoutingWorkbenchGlobalPolicy['route_strategy']
  }
  function getDriveAutoProxyOnDirectFailure(driveType: string): boolean {
    return Boolean(drivePacks.value[driveType]?.auto_proxy_on_direct_failure)
  }
  function setDriveAutoProxyOnDirectFailure(driveType: string, val: boolean) {
    const next = Boolean(val)
    const savedPack = workbench.value?.policy_v2.drive_packs?.[driveType]
    const hadField = Boolean(savedPack && Object.prototype.hasOwnProperty.call(savedPack, 'auto_proxy_on_direct_failure'))
    if (!next && !hadField) {
      const existing = drivePacks.value[driveType]
      if (existing) delete existing.auto_proxy_on_direct_failure
      return
    }
    const pack = drivePacks.value[driveType] ??= { enabled: true }
    pack.auto_proxy_on_direct_failure = next
  }

  const globalDraft = reactive<RoutingWorkbenchGlobalPolicy>({
    route_strategy: 'priority',
    prefer_cached_account: true,
    sticky_scope: 'auto',
    default_master_policy: 'master_fallback_only',
    trusted_proxy_cidrs: [],
    entry_rate_limit_mode: 'observe',
    entry_cold_rpm: 120,
    entry_hot_rpm: 600,
    entry_proxy_concurrency: 32,
    entry_metadata_rpm: 300,
    strict_lease_max_ips: 0,
    strict_lease_hold_sec: 1800,
    playback_write_max_per_min: 30,
    playback_write_max_per_hour: 240,
    dl2_jit_timeout_sec: 10,
    cross_drive_offload_mode: 'off',
    replica_disk_trigger_pct: 80,
    replica_hot_play_threshold: 5,
    strict_lease_proxy_fallback: false,
    peer_sub_relay_enabled: true,
    cloud115_daily_share_limit: 60,
  })
  const trustedCidrsText = ref('')

  const accountDrafts = reactive<Record<number, AccountRowDraft>>({})
  const globalBaseline = ref<Partial<RoutingWorkbenchGlobalPolicy>>({})

  const leaseDetailAccountId = ref<number | null>(null)
  const leaseDetailTarget = computed<RoutingWorkbenchAccountRow | null>(() => {
    if (leaseDetailAccountId.value == null || !workbench.value) return null
    return workbench.value.accounts.find((a) => a.id === leaseDetailAccountId.value) ?? null
  })

  const simModalOpen = ref(false)
  const simLoading = ref(false)
  const simResult = ref<RoutingSimulateResult | null>(null)
  const simDraft = reactive({
    drive_type: '',
    client_ips_text: '113.108.1.10\n221.130.1.20',
    sample_path: '',
  })
  let simRevision = 0
  watch([simDraft, drivePacks, () => globalDraft.route_strategy], () => {
    simRevision++
    simResult.value = null
  }, { deep: true, flush: 'sync' })

  const roleModalOpen = ref(false)
  const roleSaving = ref(false)
  const roleTarget = ref<RoutingWorkbenchAccountRow | null>(null)
  const roleDraft = reactive<{
    ui_role: 'primary' | 'sub_player'
    master_account_id: number | null
    master_account_ids: number[]
    master_playback_policy: 'inherit' | 'master_active' | 'master_fallback_only' | 'master_storage_only'
  }>({
    ui_role: 'primary',
    master_account_id: null,
    master_account_ids: [],
    master_playback_policy: 'inherit',
  })

  function getBoundMasterNames(acc: RoutingWorkbenchAccountRow): string[] {
    if (acc.account_role !== 'sub_player' || !workbench.value) return []
    const mids =
      acc.master_account_ids && acc.master_account_ids.length
        ? acc.master_account_ids
        : acc.master_account_id
          ? [acc.master_account_id]
          : []
    const byId = new Map(workbench.value.accounts.map((a) => [a.id, a.name]))
    return mids.map((id) => byId.get(id) || '未知主号')
  }

  function toggleRoleMasterId(id: number) {
    const idx = roleDraft.master_account_ids.indexOf(id)
    if (idx >= 0) {
      roleDraft.master_account_ids.splice(idx, 1)
    } else {
      roleDraft.master_account_ids.push(id)
    }
    roleDraft.master_account_id = roleDraft.master_account_ids[0] ?? null
  }

  function getBoundSubCount(accId: number): number {
    if (!workbench.value) return 0
    let cnt = 0
    for (const row of workbench.value.accounts) {
      if (row.account_role !== 'sub_player') continue
      const mids = row.master_account_ids?.length ? row.master_account_ids : row.master_account_id ? [row.master_account_id] : []
      if (mids.includes(accId)) cnt++
    }
    return cnt
  }

  const roleTargetSupportsMultiRole = computed(() => {
    if (!roleTarget.value) return true
    if (roleTarget.value.supports_multi_role === false) return false
    return roleTarget.value.drive_type !== 'openlist'
  })

  const topology = computed(() => new Map(workbench.value?.policy_v2.account_topology.map(a => [a.account_id, a])))
  const deployment = ref<RoutingDeployment>()
  const coldMiss = ref<Record<number, boolean>>({})
  const allowProxy = computed(() => deployment.value?.environment === 'home_nas' ||
    deployment.value?.environment === 'cloud_vps_proxy')
  const checking = ref(false)
  const busy = computed(() => cleaningReplicas.value || releasingAccountId.value != null || checking.value || saving.value || roleSaving.value || autoAssigning.value)
  const stale = ref(false)

  function isStorage(acc: RoutingWorkbenchAccountRow) {
    const node = topology.value.get(acc.id)
    const policy = accountDrafts[acc.id].master_playback_policy
    const changed = policy !== acc.master_playback_policy ||
      (policy === 'inherit' && globalDraft.default_master_policy !== workbench.value?.global_policy.default_master_policy)
    if (acc.account_role !== 'master') return false
    if (!changed && node) return node.role === 'storage'
    return (policy === 'inherit' ? globalDraft.default_master_policy : policy) === 'master_storage_only'
  }

  function hasStrictLease(acc: RoutingWorkbenchAccountRow) {
    return acc.active_strict_leases > 0 || Boolean(acc.active_leases?.length)
  }

  function playing(acc: RoutingWorkbenchAccountRow) {
    return hasStrictLease(acc) || (acc.recent_viewer_ip_count ?? 0) > 0 || Boolean(acc.recent_viewer_ips?.length)
  }

  const activeViewerIpTotal = computed(() => {
    const ips = new Set<string>()
    for (const acc of workbench.value?.accounts ?? []) {
      if (!acc.enabled) continue
      for (const item of [...(acc.active_leases ?? []), ...(acc.recent_viewer_ips ?? [])]) {
        const ip = item.client_ip?.trim()
        if (ip) ips.add(ip)
      }
    }
    return Math.max(workbench.value?.strict_lease_total ?? 0, ips.size)
  })

  function cooling(acc: RoutingWorkbenchAccountRow) {
    return !!(acc.share_restricted || acc.dl2_throttled || acc.dl2_quota_exhausted || acc.dl2_in_cooldown || acc.dl2_vip_limited ||
      acc.risk_frozen || acc.cooldown_leases_count || acc.cooldown_leases?.length || routingStatsById.value.get(acc.id)?.in_cooldown)
  }
  const protection115 = computed(() => workbench.value?.compiled_policy.effective_drives?.['115']?.recent_ip_history_min
    ?? workbench.value?.provider_capabilities['115']?.recent_ip_history_min)
  const syncWarnings = computed(() => {
    if (!workbench.value) return []
    const { readiness_summary, compiled_policy, accounts } = workbench.value
    return [...new Set([...readiness_summary.warnings, ...compiled_policy.warnings].map(message => {
      if (message.startsWith('Legacy media proxy settings')) return '原来的中转设置已停用。如需中转，请选择允许中转并填写上限。'
      const match = /^storage (\d+): no enabled player/.exec(message)
      if (!match) return routingMessage(message, '部分播放规则未生效，请检查账号和中转设置。')
      const name = accounts.find(a => a.id === Number(match[1]))?.name || '名称未知'
      return `主号「${name}」只存片，暂无可用播放子号。请绑定子号，或检查其他网盘是否有已校验的同一部影片。`
    }))]
  })

  const availableSimDrives = computed<Array<{ value: string; label: string; count: number }>>(() => {
    if (!workbench.value) return []
    const counts = new Map<string, number>()
    for (const acc of workbench.value.accounts) {
      if (!acc.enabled) continue
      counts.set(acc.drive_type, (counts.get(acc.drive_type) || 0) + 1)
    }
    return Array.from(counts.entries()).map(([dt, count]) => ({
      value: dt,
      label: `${normalizeDriveLabel(dt)}（${count} 个启用账号）`,
      count,
    }))
  })

  const preflightWarnings = computed<Array<{ id: string; text: string; action?: 'trusted_proxy' }>>(() => {
    if (!workbench.value) return []
    const list: Array<{ id: string; text: string; action?: 'trusted_proxy' }> = []
    const hasStrictLeaseEnabled =
      globalDraft.route_strategy === 'sticky_ip' ||
      Object.values(drivePacks.value).some((p) => p?.route_strategy === 'sticky_ip') ||
      Number(globalDraft.strict_lease_max_ips || 0) > 0 ||
      Object.values(accountDrafts).some(
        (d) =>
          (d.strict_lease_max_ips.trim() !== '' && Number(d.strict_lease_max_ips) > 0) ||
          (d.ip_switch_cooldown_min.trim() !== '' && Number(d.ip_switch_cooldown_min) > 0),
      )
    if (hasStrictLeaseEnabled && !workbench.value.proxy_detection.requires_confirmation && parseTrustedCidrsInput().length === 0) {
      list.push({
        id: 'empty_trusted_proxy',
        text: '使用反向代理时，请核对可信服务器地址，避免把多位观众算成同一人。直连可忽略。',
        action: 'trusted_proxy',
      })
    }
    const blockedMasters: string[] = []
    for (const acc of workbench.value.accounts) {
      if (!acc.enabled || acc.account_role !== 'master') continue
      const draft = accountDrafts[acc.id]
      const effMp =
        draft && draft.master_playback_policy !== 'inherit'
          ? draft.master_playback_policy
          : globalDraft.default_master_policy
      if (effMp === 'master_storage_only' && acc.can_master_storage_only === false) {
        blockedMasters.push(acc.name)
      }
    }
    if (blockedMasters.length > 0) {
      list.push({
        id: 'storage_only_no_backup',
        text: `主号「${blockedMasters.join('、')}」没有可用的播放子号，其他网盘也没有可播放的同一部影片。请先绑定子号，再开启「只存片，不播放」。`,
      })
    }
    return list
  })

  type ProxyMemory = Pick<RoutingDeployment, 'proxy' | 'verified_home_egress'> & { limitRevproxy: boolean }
  let lastNonZeroProxy: ProxyMemory | undefined
  let savedProxyMemory: ProxyMemory | undefined

  function rememberProxy(current: RoutingDeployment) {
    if (current.environment === 'cloud_vps') return
    lastNonZeroProxy = {
      proxy: structuredClone(toRaw(current.proxy)),
      limitRevproxy: current.environment === 'cloud_vps_proxy',
      verified_home_egress: current.verified_home_egress,
    }
  }

  function setProxyAllowed(allowed: boolean) {
    const current = deployment.value
    if (!current || !workbench.value || allowed === allowProxy.value) return
    if (!allowed) {
      rememberProxy(current)
      current.environment = 'cloud_vps'
      current.verified_home_egress = false
      current.proxy = { enabled_drives: [], max_streams: 0, max_mbps: 0 }
      return
    }
    const caps = workbench.value.provider_capabilities
    current.environment = lastNonZeroProxy?.limitRevproxy ? 'cloud_vps_proxy' : 'home_nas'
    current.verified_home_egress = current.environment === 'home_nas' && (lastNonZeroProxy?.verified_home_egress ?? false)
    current.proxy = lastNonZeroProxy ? structuredClone(lastNonZeroProxy.proxy) : {
      enabled_drives: RECOMMENDED_PROXY_DRIVES.filter(drive => drive in caps),
      max_streams: 8, max_mbps: 300,
    }
  }

  const presetAutoFilled115Ids = reactive(new Set<number>())
  const accounts115 = computed(() => workbench.value?.accounts.filter(a => a.enabled && a.drive_type === '115') ?? [])
  function isRecommended(id: number) {
    const draft = accountDrafts[id]
    return draft.strict_lease_max_ips === '1' && draft.ip_switch_cooldown_min === '120'
  }
  const allRecommended = computed(() => accounts115.value.every(acc => isRecommended(acc.id)))
  const blank115 = computed(() => accounts115.value.filter(acc => {
    const draft = accountDrafts[acc.id]
    const node = topology.value.get(acc.id)
    return acc.strict_lease_max_ips == null && !acc.ip_switch_cooldown_sec &&
      !node?.custom_max_egress && !node?.custom_ip_history_min &&
      draft.strict_lease_max_ips === '' && draft.ip_switch_cooldown_min === ''
  }))
  function fill115() {
    for (const { id } of blank115.value) {
      accountDrafts[id].strict_lease_max_ips = '1'
      accountDrafts[id].ip_switch_cooldown_min = '120'
      presetAutoFilled115Ids.add(id)
    }
  }
  function undo115() {
    for (const id of presetAutoFilled115Ids) {
      if (!isRecommended(id)) continue
      accountDrafts[id].strict_lease_max_ips = ''
      accountDrafts[id].ip_switch_cooldown_min = ''
    }
    presetAutoFilled115Ids.clear()
  }

  function hydrateFromState(data: RoutingWorkbenchState) {
    workbench.value = data
    stale.value = false
    drivePacks.value = structuredClone(toRaw(data.policy_v2.drive_packs ?? {}))
    deployment.value = structuredClone(toRaw(data.policy_v2.deployment))
    coldMiss.value = Object.fromEntries(data.policy_v2.account_topology.map(node =>
      [node.account_id, node.cold_miss_master_temp_allow ?? false]))
    Object.assign(globalDraft, {
      cross_drive_offload_mode: 'off',
      dl2_jit_timeout_sec: 10,
      replica_disk_trigger_pct: 80,
      replica_hot_play_threshold: 5,
      peer_sub_relay_enabled: true,
      cloud115_daily_share_limit: 60,
      ...data.global_policy,
      strict_lease_proxy_fallback: false,
    })
    trustedCidrsText.value = deployment.value.trusted_proxy_cidrs.join('\n')

    for (const k of Object.keys(accountDrafts)) {
      delete accountDrafts[Number(k)]
    }
    for (const acc of data.accounts) {
      accountDrafts[acc.id] = accountDraft(acc, topology.value.get(acc.id))
    }
    presetAutoFilled115Ids.clear()
    rememberProxy(deployment.value)
    savedProxyMemory = lastNonZeroProxy
    globalBaseline.value = { ...globalDraft }
    baseline.value = draftFields()
  }

  const driveScanProfiles = ref<Record<string, DriveScanProfileItem>>({})
  function driveBuiltinPolicy(drive: string) {
    return getDriveBuiltinPolicyInfo(drive, workbench.value?.provider_capabilities[drive as RoutingDrive],
      driveScanProfiles.value[drive])
  }

  const writeBudgetActiveList = computed(() => {
    const accounts = workbench.value?.write_budget_snapshot?.accounts
    if (!accounts) return []
    const byId = new Map(workbench.value?.accounts.map(a => [String(a.id), a]))
    return Object.entries(accounts)
      .map(([key, st]) => {
        const account = byId.get(key)
        const name = account?.name || st.account_name || (/^\d+$/.test(key) ? '未知账号' : key)
        const drive = account?.drive_type || st.drive_type
        const prefix = drive === '123pan' ? '123 云盘' : drive && normalizeDriveLabel(drive)
        const label = prefix && !name.startsWith(prefix) ? `${prefix} · ${name}` : name
        return { key, label, min: st.last_minute_attempts, hour: st.last_hour_attempts, rejected: st.rejected_total }
      })
      .filter(x => (x.min ?? 0) > 0 || (x.hour ?? 0) > 0 || (x.rejected ?? 0) > 0)
      .sort((a, b) => (b.rejected ?? -1) - (a.rejected ?? -1) || (b.hour ?? -1) - (a.hour ?? -1))
  })
  const hasWriteBudgetRejection = computed(() => writeBudgetActiveList.value.some((x) => x.rejected != null && x.rejected > 0))

  function parseTrustedCidrsInput(): string[] {
    return trustedCidrsText.value
      .split(/[\n,;]+/)
      .map((s) => s.trim())
      .filter(Boolean)
  }

  function confirmProxy(cidr: string) {
    if (!cidr || parseTrustedCidrsInput().includes(cidr)) return
    trustedCidrsText.value = [...parseTrustedCidrsInput(), cidr].join('\n')
    toast.info('已加入草稿，请回主栏保存。')
  }

  // 直接比较草稿，未填完的数字也要立刻锁住即时操作。
  function draftFields() {
    const fields = new Map<string, unknown>(Object.entries(globalDraft))
    for (const { drive_type } of workbench.value?.accounts ?? []) {
      fields.set('strategy.' + drive_type, getDriveRouteStrategy(drive_type))
      fields.set('auto_proxy_on_direct_failure.' + drive_type, getDriveAutoProxyOnDirectFailure(drive_type))
    }
    for (const [id, draft] of Object.entries(accountDrafts)) {
      for (const [name, value] of Object.entries(draft)) fields.set(id + '.' + name, value)
    }
    for (const [id, value] of Object.entries(coldMiss.value)) fields.set('cold.' + id, value)
    const current = deployment.value
    if (current) {
      fields.set('environment', current.environment)
      fields.set('verified', current.verified_home_egress)
      fields.set('drives', [...current.proxy.enabled_drives].sort().join(','))
      fields.set('streams', current.proxy.max_streams)
      fields.set('bandwidth', current.proxy.max_mbps)
      fields.set('lan_exempt', current.proxy.lan_bandwidth_exempt ?? (current.environment === 'home_nas'))
      fields.set('lan_exempt_cidrs', (current.lan_exempt_cidrs ?? []).map(s => s.trim()).filter(Boolean).join(','))
      fields.set('trusted', parseTrustedCidrsInput().join(','))
    }
    return fields
  }
  const baseline = ref(new Map<string, unknown>())
  const changeCount = computed(() => {
    if (!workbench.value) return 0
    let count = 0
    for (const [key, value] of draftFields()) if (baseline.value.get(key) !== value) count++
    return count
  })
  const isDirty = computed(() => changeCount.value > 0)
  const locked = computed(() => busy.value || stale.value || isDirty.value)
  const saveLabel = computed(() => saving.value ? '保存并同步中…' :
    isDirty.value ? '保存并生效 (' + changeCount.value + ')' : '保存并生效')
  const saveDisabled = computed(() => busy.value || stale.value || !isDirty.value ||
    !deployment.value || Boolean(proxyBudgetError(deployment.value)))

  const saveStatus = computed(() => {
    if (stale.value) return '版本已变化，请核对后放弃修改并刷新'
    if (isDirty.value) return changeCount.value + ' 项未保存'
    if (!workbench.value) return ''
    if (isRoutingOffline(workbench.value)) return '播放服务恢复后请重新检查同步'
    return isRoutingSynced(workbench.value) ? '规则已同步生效' : '已保存，等待播放服务确认'
  })

  async function handleAutoAssignRoles() {
    if (!workbench.value || autoAssigning.value) return
    if (locked.value) {
      toast.info('请先保存草稿或放弃修改，再自动分配。')
      return
    }
    autoAssigning.value = true
    try {
      const res = await autoAssignRoutingRoles(workbench.value.routing_revision, workbench.value.saved_revision)
      acceptRoleUpdate(res)
      if (res.assigned_groups?.length) {
        const summary = res.assigned_groups
          .map((g) => `${normalizeDriveLabel(g.drive_type)}（主号「${g.master_name}」，${g.sub_ids.length} 个播放子号）`)
          .join('、')
        toast.success(`一键组队完成：${summary}`)
      } else {
        toast.info('当前没有待自动组队的多账号网盘')
      }
    } catch (err: any) {
      if (err?.response?.status === 409 || err?.response?.data?.code === 'ROUTING_REVISION_CONFLICT') stale.value = true
      toast.error(routingMessage(err?.response?.data?.message || err?.message, '一键自动组队失败'))
    } finally {
      autoAssigning.value = false
    }
  }

  const sameDriveMasters = computed(() => {
    if (!roleTarget.value || !workbench.value) return []
    return workbench.value.accounts.filter(
      (a) =>
        a.id !== roleTarget.value!.id &&
        a.drive_type === roleTarget.value!.drive_type &&
        a.enabled &&
        (a.account_role === 'master' || a.account_role === 'standalone'),
    )
  })

  const roleTargetUnboundSameDrivePeers = computed<RoutingWorkbenchAccountRow[]>(() => {
    if (!roleTarget.value || !workbench.value) return []
    return workbench.value.accounts.filter(
      (a) =>
        a.id !== roleTarget.value!.id &&
        a.drive_type === roleTarget.value!.drive_type &&
        a.enabled &&
        a.account_role !== 'sub_player' &&
        a.account_role !== 'cas_backup',
    )
  })

  const roleStorageOnlyBlocked = computed(() => {
    if (!roleTarget.value) return false
    return (
      roleDraft.ui_role === 'primary' &&
      roleDraft.master_playback_policy === 'master_storage_only' &&
      roleTarget.value.can_master_storage_only === false
    )
  })

  const roleConfirmButtonLabel = computed(() => {
    if (roleSaving.value) return '保存中...'
    if (
      roleTarget.value &&
      roleDraft.ui_role === 'primary' &&
      (roleTarget.value.account_role === 'standalone' || roleTarget.value.account_role === 'master')
    ) {
      return '确认保存'
    }
    return '确认切换角色'
  })

  function switchRoleModalToBindSub(peer: RoutingWorkbenchAccountRow) {
    if (!roleTarget.value) return
    const masterId = roleTarget.value.id
    roleTarget.value = peer
    roleDraft.ui_role = 'sub_player'
    roleDraft.master_account_ids = [masterId]
    roleDraft.master_account_id = masterId
    roleDraft.master_playback_policy = 'inherit'
  }

  async function loadWorkbench() {
    const seq = ++activeReqSeq.value
    loading.value = true
    try {
      void loadHealthStats()
      const data = await fetchRoutingWorkbench()
      if (seq !== activeReqSeq.value) return
      refreshFailed.value = false
      hydrateFromState(data)
      quarkDownload.value = false
      if (data.accounts.some(a => ['quark', 'uc'].includes(a.drive_type))) {
        void fetchDL302Config().then(config => {
          if (seq !== activeReqSeq.value) return
          quarkDownload.value = config.quark_play_mode === 'download'
        }).catch(() => { /* Keep the default if this optional request fails. */ })
      }
    } catch (err: any) {
      if (seq !== activeReqSeq.value) return
      toast.error(routingMessage(err?.message, '暂时无法加载分流与风控工作台，请稍后重试。'))
    } finally {
      if (seq === activeReqSeq.value) loading.value = false
    }
  }

  function buildChangedAccountPatches() {
    return accountPatches(workbench.value?.accounts ?? [], accountDrafts, topology.value, allowProxy.value)
  }

  function changedGlobalFields(state: RoutingWorkbenchState): Partial<RoutingWorkbenchGlobalPolicy> {
    const changes = Object.fromEntries(Object.entries(globalDraft).filter(([key, value]) =>
      key !== 'trusted_proxy_cidrs' && value !== globalBaseline.value[key as keyof RoutingWorkbenchGlobalPolicy]))
    if (!allowProxy.value) delete changes.entry_proxy_concurrency
    delete changes.strict_lease_proxy_fallback
    if (state.global_policy.strict_lease_proxy_fallback) changes.strict_lease_proxy_fallback = false
    // An empty V2 list falls back to legacy trust. Clear that fallback on explicit removal.
    if (!parseTrustedCidrsInput().length && state.policy_v2.deployment.trusted_proxy_cidrs.length &&
        state.global_policy.trusted_proxy_cidrs.length) changes.trusted_proxy_cidrs = []
    return changes
  }

  function acceptRoleUpdate(data: RoutingWorkbenchState) {
    const previous = workbench.value!
    hydrateFromState(data)
    // Role endpoints do not receive the observed client address.
    workbench.value!.proxy_detection = previous.proxy_detection
  }

  const refreshFailed = ref(false)
  let statusTimer: ReturnType<typeof setInterval> | undefined
  function canRefreshInBackground() {
    return !document.hidden && !loading.value && !busy.value && !isDirty.value && !stale.value &&
      !drawer.value && tuningId.value == null && leaseDetailAccountId.value == null &&
      !roleModalOpen.value && !simModalOpen.value
  }

  async function refreshStatus(reconcileSync = false, silent = false) {
    if (busy.value || !workbench.value) return
    if (!silent) checking.value = true
    const previous = workbench.value
    const seq = silent ? activeReqSeq.value : ++activeReqSeq.value
    try {
      const state = await fetchRoutingWorkbench({ reconcileSync, signal: silent ? lifetime.signal : undefined })
      if (seq !== activeReqSeq.value) return
      if (silent && (previous !== workbench.value || !canRefreshInBackground())) return
      refreshFailed.value = false
      if (!isDirty.value) hydrateFromState(state)
      else if (state.saved_revision !== workbench.value.saved_revision ||
               state.routing_revision !== workbench.value.routing_revision) {
        stale.value = true
        if (!silent) toast.info('其他窗口已保存新规则，已保留本页草稿。请核对后放弃草稿并刷新。')
      } else workbench.value = state
      void loadHealthStats()
      if (reconcileSync && !silent && !stale.value) {
        if (isRoutingOffline(state)) toast.info('已刷新，播放服务当前离线，正显示本地记录')
        else if (isRoutingSynced(state)) toast.success('已刷新，规则已同步生效')
        else toast.info('已刷新，规则已保存，正等待播放服务确认')
      }
    } catch {
      if (seq !== activeReqSeq.value || (silent && previous !== workbench.value)) return
      refreshFailed.value = true
      if (!silent) toast.error('无法检查同步，请稍后重试。')
    } finally {
      if (!silent) checking.value = false
    }
  }

  async function handleSaveAll() {
    if (!workbench.value || !deployment.value || busy.value || stale.value || !isDirty.value) return
    const error = proxyBudgetError(deployment.value)
    if (error) return toast.error(error)
    saving.value = true
    const seq = ++activeReqSeq.value
    try {
      const state = workbench.value
      const draft = { ...deployment.value, trusted_proxy_cidrs: parseTrustedCidrsInput() }
      const storageById = new Map(state.accounts.map(acc => [acc.id, isStorage(acc)]))
      const accountUpdates = buildChangedAccountPatches()
      const saved = await saveRoutingWorkbench({
        expected_revision: state.routing_revision,
        expected_policy_revision: state.saved_revision,
        policy_v2: {
          ...buildRoutingPolicy(state, draft, storageById, coldMiss.value, accountUpdates, globalDraft.default_master_policy),
          drive_packs: drivePacks.value,
        },
        global_policy: changedGlobalFields(state),
        account_updates: accountUpdates,
      })
      if (seq !== activeReqSeq.value) return
      hydrateFromState(saved)
      let fresh: RoutingWorkbenchState
      try {
        fresh = await fetchRoutingWorkbench({ reconcileSync: true })
      } catch {
        return toast.info('规则已保存，暂时无法重新检查同步。')
      }
      if (seq !== activeReqSeq.value) return
      hydrateFromState(fresh)
      void loadHealthStats()
      if (fresh.saved_revision !== saved.saved_revision) toast.info('规则已再次更新，请核对最新版本。')
      else if (isRoutingOffline(fresh)) toast.info(offlineSaveMessage)
      else if (isRoutingSynced(fresh)) toast.success('规则已同步生效')
      else toast.info('规则已保存，播放服务尚未确认生效。请重新检查同步。')
    } catch (err: any) {
      const code = err?.response?.data?.code || err?.code
      if (code === 'ROUTING_REVISION_CONFLICT' || err?.response?.status === 409) {
        stale.value = true
        toast.error('检测到配置已在其他窗口更新，为防覆盖已取消本次保存，请刷新最新配置后重做')
      } else {
        toast.error(routingMessage(err?.response?.data?.message || err?.message, '保存配置失败'))
      }
    } finally {
      saving.value = false
    }
  }

  async function handleTriggerReplicaCleanup() {
    if (locked.value) return
    cleaningReplicas.value = true
    try {
      const res = await triggerRoutingReplicaCleanup()
      if (res.skipped === 'already_running') return toast.info('已有清理任务正在执行。')
      const freed = formatBytesCompact(res.freed_bytes || 0)
      if ((res.evicted_count || 0) > 0) {
        toast.success(`已清理 ${res.evicted_count} 条缓存记录，释放 ${freed}。保留热门影片 ${res.skipped_hot || 0} 部、近期观看的影片 ${res.skipped_protected || 0} 部`)
      } else if ((res.disk_triggered_accounts || 0) > 0 || (res.skipped_hot || 0) > 0 || (res.skipped_protected || 0) > 0 || (res.skipped_blocked || 0) > 0) {
        toast.info(`本次无需清理。已跳过热门影片 ${res.skipped_hot || 0} 部、近期观看的影片 ${res.skipped_protected || 0} 部、无回收站网盘中的影片 ${res.skipped_blocked || 0} 部`)
      } else {
        toast.info(`当前空间用量未达 ${res.trigger_pct ?? globalDraft.replica_disk_trigger_pct ?? 80}%，无需清理`)
      }
      void loadHealthStats()
    } catch (err: any) {
      toast.error(routingMessage(err?.response?.data?.message || err?.message, '触发子号缓存清理失败'))
    } finally {
      cleaningReplicas.value = false
    }
  }

  async function handleReleaseAccountLeases(acc: RoutingWorkbenchAccountRow) {
    if (locked.value) return
    releasingAccountId.value = acc.id
    try {
      const res = await releaseRoutingAccountLeases(acc.id)
      if (res.cleared_total > 0) {
        toast.success(`已清空「${acc.name}」的当前和历史观看地址`)
      } else {
        toast.info(`「${acc.name}」没有需要清除的观看地址记录`)
      }
    } catch (err: any) {
      toast.error(routingMessage(err?.response?.data?.message || err?.message, '清除观看地址记录失败'))
      return
    } finally {
      releasingAccountId.value = null
    }
    await refreshStatus()
  }

  function handleDiscardDraft() {
    if (!workbench.value || busy.value) return
    lastNonZeroProxy = savedProxyMemory
    if (stale.value) {
      void loadWorkbench()
      return
    }
    hydrateFromState(workbench.value)
    toast.info('已放弃未保存的修改')
  }

  function openLeaseDetailModal(acc: RoutingWorkbenchAccountRow) {
    leaseDetailAccountId.value = acc.id
  }

  function closeLeaseDetailModal() {
    leaseDetailAccountId.value = null
  }

  function openSimModal() {
    if (!availableSimDrives.value.some(drive => drive.value === simDraft.drive_type) && availableSimDrives.value.length > 0) {
      simDraft.drive_type = availableSimDrives.value[0].value
    }
    simResult.value = null
    simModalOpen.value = true
  }

  function closeSimModal() {
    if (simLoading.value) return
    simModalOpen.value = false
  }

  function applySimPreset(kind: 'cross_province' | 'same_lan' | 'intranet_wan') {
    if (kind === 'cross_province') {
      simDraft.client_ips_text = '113.108.1.10\n221.130.1.20'
    } else if (kind === 'same_lan') {
      simDraft.client_ips_text = '113.108.1.10\n113.108.1.99'
    } else {
      simDraft.client_ips_text = '192.168.1.50\n113.108.1.10'
    }
  }

  async function handleRunSimulate() {
    if (!workbench.value || simLoading.value) return
    const ips = simDraft.client_ips_text
      .split(/[\n,;]+/)
      .map((s) => s.trim())
      .filter(Boolean)
      .slice(0, 5)
    if (!simDraft.drive_type) {
      toast.error('请先选择要预演的网盘')
      return
    }
    if (!ips.length) {
      toast.error('请至少填入 1 个模拟观看地址（IP）')
      return
    }
    simLoading.value = true
    const revision = simRevision
    try {
      const result = await simulateRoutingWorkbench({
        drive_type: simDraft.drive_type,
        client_ips: ips,
        sample_path: simDraft.sample_path.trim() || undefined,
        policy_v2: { ...workbench.value.policy_v2, drive_packs: drivePacks.value },
        draft_global_policy: {
          ...globalDraft,
          strict_lease_proxy_fallback: false,
          trusted_proxy_cidrs: parseTrustedCidrsInput(),
        },
        draft_accounts: buildChangedAccountPatches(),
      })
      if (revision === simRevision) simResult.value = result
    } catch (err: any) {
      if (revision !== simRevision) return
      toast.error(routingMessage(err?.response?.data?.message || err?.message, '分流预演失败'))
    } finally {
      simLoading.value = false
    }
  }

  function openRoleModal(acc: RoutingWorkbenchAccountRow) {
    if (locked.value) return toast.info('请先保存草稿或放弃修改，再改角色。')
    roleTarget.value = acc
    roleDraft.ui_role = acc.account_role === 'sub_player' ? 'sub_player' : 'primary'
    const mids =
      acc.master_account_ids && acc.master_account_ids.length
        ? [...acc.master_account_ids]
        : acc.master_account_id
          ? [acc.master_account_id]
          : []
    roleDraft.master_account_ids = mids
    roleDraft.master_account_id = mids[0] ?? null
    roleDraft.master_playback_policy = accountDrafts[acc.id]?.master_playback_policy ?? acc.master_playback_policy
    roleModalOpen.value = true
  }

  function closeRoleModal() {
    if (roleSaving.value) return
    roleModalOpen.value = false
    roleTarget.value = null
  }

  const nextRole = computed<RoutingWorkbenchAccountRow['account_role']>(() => {
    if (roleDraft.ui_role !== 'primary') return roleDraft.ui_role
    // Providers without role support (e.g. OpenList) only accept the legacy single-account value.
    return roleTargetSupportsMultiRole.value ? 'master' : 'standalone'
  })

  const nextMasterNames = computed(() => nextRole.value !== 'sub_player' ? '无' :
    roleDraft.master_account_ids.map(id => sameDriveMasters.value.find(a => a.id === id)?.name || '未知主号').join('、') || '请选择主号')

  function protectionLabel(role: string, policy: AccountRowDraft['master_playback_policy']) {
    if (role !== 'master') return '不适用'
    return { inherit: '跟随默认', master_active: '参与播放', master_fallback_only: '优先子号', master_storage_only: '只存片，不播放' }[policy]
  }

  function simulationNote(note: string) {
    if (note.includes('全部候选') || note.includes('已开启「满位')) return '没有可用账号，已拦截这次播放。'
    if (note.includes('卸载')) return note.includes('无可用') ? '其他网盘没有可播放的同一部影片，尝试用原盘播放。' : '优先用其他网盘播放同一部影片。'
    return note.replace(/（(master|sub_player|standalone|cas_backup)）/g, (_, role) => '（' + ROLE_LABELS[role] + '）')
      .replace('从直连池硬隔离', '停止直接播放').replace('并发租约与跨 IP 冷却校验', '观看人数和地址检查')
      .replace('复用同 IP 既有活跃租约', '使用当前地址已有的名额').replace('非同 /24 网段拦截', '地址已变化')
      .replace('CAS / 副本容灾接管', '备份播放').replace('已隔离', '已停用')
  }

  async function handleConfirmRoleChange() {
    if (!roleTarget.value || !workbench.value || locked.value || roleStorageOnlyBlocked.value) return
    if (roleDraft.ui_role === 'sub_player' && roleDraft.master_account_ids.length === 0) {
      toast.error('播放子号必须至少绑定一个同网盘主存号')
      return
    }
    const target = roleTarget.value
    const backendRole = nextRole.value
    roleSaving.value = true
    try {
      const targetId = target.id
      const res = await updateRoutingAccountRole({
        account_id: targetId,
        account_role: backendRole,
        master_account_id: backendRole === 'sub_player' ? (roleDraft.master_account_ids[0] ?? null) : null,
        master_account_ids: backendRole === 'sub_player' ? [...roleDraft.master_account_ids] : [],
        master_playback_policy: backendRole === 'master' ? roleDraft.master_playback_policy : 'inherit',
        expected_revision: workbench.value.routing_revision,
        expected_policy_revision: workbench.value.saved_revision,
      })
      acceptRoleUpdate(res)
      roleModalOpen.value = false
      roleTarget.value = null
      if (res.auto_promoted_master_name) {
        toast.success(`账号角色已保存，已为「${res.auto_promoted_master_name}」自动启用主存号分流模式`)
      } else if (res.auto_demoted_master_ids?.length && res.auto_demoted_master_names?.length) {
        toast.success(`账号角色已更新，原主号「${res.auto_demoted_master_names.join('、')}」已无绑定子号`)
      } else {
        toast.success('账号角色已保存')
      }
    } catch (err: any) {
      const code = err?.response?.data?.code || err?.code
      if (code === 'ROUTING_REVISION_CONFLICT' || err?.response?.status === 409) {
        stale.value = true
        toast.error('配置版本已变化，请先刷新工作台状态后再改角色')
      } else {
        toast.error(routingMessage(err?.response?.data?.message || err?.message, '修改账号角色失败'))
      }
    } finally {
      roleSaving.value = false
    }
  }

  watch(drawer, async value => {
    clearTimeout(jobsTimer)
    if (value === 'jobs') void loadJobs()
    if (value !== 'risk' || riskLoading.value) return
    riskLoading.value = true
    try {
      risk.value = await fetchRiskAlertsConfig(lifetime.signal)
    } catch {
      risk.value = undefined
    } finally {
      riskLoading.value = false
    }
  })

  const unregisterDirty = registerSettingsDirtyChecker(
    () => isDirty.value,
    () => {
      if (workbench.value) hydrateFromState(workbench.value)
    },
  )
  onBeforeUnmount(() => {
    activeReqSeq.value++
    clearInterval(statusTimer)
    lifetime.abort()
    clearTimeout(jobsTimer)
    unregisterDirty()
  })

  onMounted(() => {
    void loadWorkbench()
    void Promise.resolve().then(() => fetchDriveScanProfiles())
      .then(profiles => { driveScanProfiles.value = profiles ?? {} }).catch(() => {})
    if (typeof document !== 'undefined') {
      statusTimer = setInterval(() => {
        if (canRefreshInBackground()) void refreshStatus(false, true)
      }, 60_000)
    }
  })

  return {
    workbench, topology, driveScanProfiles, driveBuiltinPolicy, loading, busy, checking, stale, refreshFailed, loadWorkbench, refreshStatus,
    getDriveRouteStrategy, setDriveRouteStrategy,
    getDriveAutoProxyOnDirectFailure, setDriveAutoProxyOnDirectFailure,
    accountDrafts, coldMiss, isStorage, globalDraft, deployment, allowProxy, setProxyAllowed,
    trustedCidrsText, parseTrustedCidrsInput, confirmProxy, preflightWarnings, syncWarnings,
    isDirty, locked, changeCount, saveDisabled, saveLabel, saveStatus, handleSaveAll, handleDiscardDraft,
    traffic, fleet, seeding, recentSeeds, peak, protection115, hasStrictLease, playing, activeViewerIpTotal, cooling, percent,
    normalizeDriveLabel, dl2Stats, routingStatsById, quarkDownload, formatDurationCompact,
    getBoundMasterNames, getBoundSubCount, ROLE_LABELS, ROLE_DESCRIPTIONS, CROSS_DRIVE_LABELS, ROUTE_STRATEGY_LABELS,
    writeBudgetActiveList, hasWriteBudgetRejection, autoAssigning, handleAutoAssignRoles,
    presetAutoFilled115Ids, blank115, allRecommended, fill115, undo115,
    drawer, tuningId, tuningTarget, riskLoading, risk, cleaningReplicas, handleTriggerReplicaCleanup,
    jobs, pendingJobs, jobsBusy, jobsFailed, jobLabels, jobPriorities, jobStates, jobState, priority, loadJobs,
    leaseDetailTarget, openLeaseDetailModal, closeLeaseDetailModal, releaseHint, releasingAccountId, handleReleaseAccountLeases,
    roleTarget, roleDraft, roleModalOpen, roleSaving, roleStorageOnlyBlocked, roleTargetUnboundSameDrivePeers,
    roleTargetSupportsMultiRole, roleConfirmButtonLabel, nextRole, nextMasterNames, sameDriveMasters, protectionLabel,
    openRoleModal, closeRoleModal, handleConfirmRoleChange, switchRoleModalToBindSub, toggleRoleMasterId,
    simModalOpen, simLoading, simDraft, simResult, availableSimDrives, applySimPreset, simulationNote,
    openSimModal, closeSimModal, handleRunSimulate,
  }
}

export type WorkbenchState = ReturnType<typeof useRoutingWorkbenchState>
