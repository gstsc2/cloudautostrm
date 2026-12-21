<script setup lang="ts">
import { computed, ref } from 'vue'
import { LayoutGrid, SlidersHorizontal, Sparkles, Unlock, UserCog } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import AccountPlaybackStatus from '../AccountPlaybackStatus.vue'
import DriveIcon from '@/components/business/drive/DriveIcon.vue'
import type { RoutingWorkbenchAccountRow } from '@/api/dl302'
import Dl302AccountSeedingChips from './Dl302AccountSeedingChips.vue'
import { getDriveSeedingHint } from './dl302Guides'
import { isRoutingOffline } from './routingPolicy'
import type { WorkbenchState } from './useRoutingWorkbenchState'

const props = defineProps<{ state: WorkbenchState }>()
const {
  workbench, refreshStatus, topology, driveBuiltinPolicy, accountDrafts, globalDraft, allowProxy, busy, stale, locked, refreshFailed, coldMiss,
  quarkDownload, normalizeDriveLabel, hasStrictLease, playing, activeViewerIpTotal, cooling, isStorage, routingStatsById, dl2Stats,
  writeBudgetActiveList, hasWriteBudgetRejection, recentSeeds, autoAssigning, handleAutoAssignRoles,
  ROUTE_STRATEGY_LABELS, getDriveRouteStrategy, setDriveRouteStrategy,
  getDriveAutoProxyOnDirectFailure, setDriveAutoProxyOnDirectFailure,
  ROLE_LABELS, getBoundMasterNames, getBoundSubCount, releaseHint, formatDurationCompact,
  allRecommended, blank115, presetAutoFilled115Ids, fill115, undo115, tuningId, openLeaseDetailModal, openRoleModal,
} = props.state

const driveStrategies = {
  least_used: '按流量均衡（123 推荐）',
  sticky_ip: '固定账号（115 推荐）',
  smart: '自动选',
  weighted_rr: '按比例',
  priority: '按顺序',
}

const disabledAccountTitle = '请先前往「网盘账号」页启用后再调整'
const accents: Record<string, string> = {
  '115': '#f68b28', quark: '#527bff', baidu: '#3761ef', xunlei: '#2995e0', aliyun: '#ff7c34',
  uc: '#8665f4', '123pan': '#428aff', cloud189: '#3596e9', cloud139: '#27afe7', guangya: '#12b985',
}
function formatTrafficBytes(bytes: number) {
  if (bytes >= 1024 ** 3) return (bytes / 1024 ** 3).toFixed(1) + ' GB'
  if (bytes >= 1024 ** 2) return Math.round(bytes / 1024 ** 2) + ' MB'
  return '< 1 MB'
}

function orderDriveAccounts(accounts: RoutingWorkbenchAccountRow[]) {
  const masters = accounts.filter(a => a.account_role === 'master')
  const subs = accounts.filter(a => a.account_role === 'sub_player')
  const other = accounts.filter(a => a.account_role !== 'master' && a.account_role !== 'sub_player')
  const placed = new Set<number>()
  const ordered: Array<{ acc: RoutingWorkbenchAccountRow; isIndentedChild: boolean }> = []
  for (const master of masters) {
    ordered.push({ acc: master, isIndentedChild: false })
    for (const sub of subs) {
      const ids = sub.master_account_ids?.length ? sub.master_account_ids : [sub.master_account_id]
      if (!placed.has(sub.id) && ids.includes(master.id)) {
        ordered.push({ acc: sub, isIndentedChild: true })
        placed.add(sub.id)
      }
    }
  }
  for (const acc of [...subs, ...other]) {
    if (!placed.has(acc.id)) ordered.push({ acc, isIndentedChild: false })
  }
  return ordered
}

const AUTO_ASSIGN_ELIGIBLE_DRIVES = new Set(['115', '123pan', 'cloud139', 'cloud189', 'guangya', 'quark', 'uc', 'aliyun'])

const statusOptions = [
  { key: 'all', title: '全部' }, { key: 'playing', title: '正在播放' },
  { key: 'alert', title: '冷却 / 异常' }, { key: 'protected', title: '只存片，不播放' },
] as const
type StatusKey = typeof statusOptions[number]['key']
const statusFilter = ref<StatusKey>('all')
function matchesStatus(acc: RoutingWorkbenchAccountRow, key: StatusKey) {
  const stats = routingStatsById.value.get(acc.id)
  if (key === 'alert') return acc.share_restricted || stats?.quota_exhausted || cooling(acc) || !acc.enabled || !!stats?.vip_limited || (stats?.health_score ?? 100) < 50
  if (key === 'playing') return acc.enabled && playing(acc)
  if (key === 'protected') return isStorage(acc)
  return true
}
function effectiveMaxIps(acc: RoutingWorkbenchAccountRow) {
  return workbench.value?.compiled_policy.effective_accounts[acc.id]?.max_egress ?? acc.strict_lease_max_ips ?? 0
}

function effectiveIpHistoryMin(acc: RoutingWorkbenchAccountRow) {
  const minutes = workbench.value?.compiled_policy.effective_accounts[acc.id]?.ip_history_min ?? 0
  return Math.max(minutes, (acc.ip_switch_cooldown_sec ?? 0) / 60)
}

function hasNoAddressLimit(acc: RoutingWorkbenchAccountRow) {
  return effectiveMaxIps(acc) <= 0 && effectiveIpHistoryMin(acc) <= 0 &&
    (acc.active_strict_leases ?? 0) === 0 && !acc.cooldown_leases_count && !acc.ip_history_count
}

function seedStatFor(acc: RoutingWorkbenchAccountRow) {
  const drive = normalizeDriveLabel(acc.drive_type)
  return recentSeeds.value.find(s => s.account_name === acc.name && normalizeDriveLabel(s.drive) === drive)
}

function humanizeLastError(raw?: string | null): string {
  const text = String(raw || '').trim()
  if (!text) return '近期播放不稳定，已减少使用此账号'
  const low = text.toLowerCase()
  if (/\b5113\b/.test(low) || low.includes('quota_exhausted') || low.includes('quotaexhausted') || low.includes('流量不足') || low.includes('流量已用完')) {
    return '今日播放流量已用完，已优先使用其他账号'
  }
  if (low.includes('upstream_rate_limit') || low.includes('rate_limit') || /\b429\b/.test(low) || low.includes('限流') || low.includes('频繁')) {
    return '网盘接口请求过频（限流），已减少使用此账号'
  }
  if (/\b401\b/.test(low) || low.includes('unauthorized') || low.includes('登录失效') || low.includes('cookie')) {
    return '账号登录状态已失效，请重新登录或更新凭证'
  }
  if (/\b50006\b/.test(low)) {
    return '123 网盘节点拦截直链，已尝试切换其他账号或副本'
  }
  if (/\b403\b/.test(low) || low.includes('forbidden')) {
    return '网盘拒绝播放访问，已减少使用此账号'
  }
  if (low.includes('timeout') || low.includes('超时')) {
    return '网盘响应超时，已减少使用此账号'
  }
  if (low.includes('protocol_error')) {
    return '网盘返回数据异常，已减少使用此账号'
  }
  return '近期播放不稳定，已减少使用此账号'
}

function accountReason(acc: RoutingWorkbenchAccountRow) {
  const stats = routingStatsById.value.get(acc.id)
  const reasons = []
  if (acc.share_restricted) reasons.push('网盘暂时限制了分享，冷却结束后会自动重试')
  if (acc.dl2_throttled) reasons.push('网盘限制了播放速度，已优先使用其他账号或中转加速')
  if (acc.dl2_quota_exhausted || stats?.quota_exhausted) reasons.push('今日播放流量已用完，已优先使用其他账号')
  else if (acc.dl2_vip_limited || stats?.vip_limited) reasons.push('当前会员权限暂时无法播放大文件')
  else if (acc.dl2_in_cooldown || stats?.in_cooldown) reasons.push('播放请求暂时受限，冷却结束后会自动重试')
  else if (stats?.last_error && stats.health_score < 80) reasons.push(humanizeLastError(stats.last_error))
  return reasons.join(' · ')
}

const accountCounts = computed(() => statusOptions.map(option => ({
  ...option, count: workbench.value?.accounts.filter(a => matchesStatus(a, option.key)).length ?? 0,
})))

const groupedDriveCards = computed(() => {
  const enabledDriveTypes = new Set((workbench.value?.accounts ?? []).filter(a => a.enabled).map(a => a.drive_type))
  const byDrive = new Map<string, RoutingWorkbenchAccountRow[]>()
  for (const account of workbench.value?.accounts ?? []) {
    const drive = account.drive_type
    if (!byDrive.has(drive)) byDrive.set(drive, [])
    byDrive.get(drive)!.push(account)
  }
  return Array.from(byDrive, ([driveType, accounts]) => {
    const enabled = accounts.filter(a => a.enabled)
    const disabled = accounts.filter(a => !a.enabled)
    const entries = [...orderDriveAccounts(enabled), ...orderDriveAccounts(disabled)]
      .map(entry => ({
        ...entry,
        trafficBytes: entry.acc.drive_type === '123pan'
          ? Math.max(routingStatsById.value.get(entry.acc.id)?.daily_streamed_bytes ?? 0, entry.acc.dl2_daily_streamed_bytes ?? 0)
          : undefined,
        reason: entry.acc.enabled ? accountReason(entry.acc) : '',
        unrestricted: entry.acc.enabled && hasNoAddressLimit(entry.acc),
      }))
    const count = (role: string) => enabled.filter(a => a.account_role === role).length
    const subCount = count('sub_player')
    const seedingHint = getDriveSeedingHint(driveType)
    const targets = seedingHint?.crossTargetDrives ?? []
    const missingCrossTargets = targets.filter(dt => !enabledDriveTypes.has(dt))
    const existingCrossTargets = targets.filter(dt => enabledDriveTypes.has(dt))
    const needsSubAction = Boolean(seedingHint?.supportsSameDriveSub && subCount === 0)
    let addDriveActionLabel = ''
    if (missingCrossTargets.length) {
      addDriveActionLabel = `去添加${needsSubAction ? '播放子号或' : ''}${missingCrossTargets.map(normalizeDriveLabel).join(' / ')} →`
    } else if (needsSubAction) {
      addDriveActionLabel = `去添加${normalizeDriveLabel(driveType)}播放子号 →`
    }
    const effective = workbench.value!.compiled_policy.effective_accounts
    const playable = enabled.filter(a => {
      const node = topology.value.get(a.id)
      return node ? effective[a.id]?.enabled && ['playback', 'storage_and_playback'].includes(node.role)
        : a.account_role !== 'cas_backup'
    })
    const warnings: Array<{ text: string; action?: 'quark_mode' }> = []
    if (driveType === 'guangya' && workbench.value!.provider_capabilities.guangya?.remote_delete === false) {
      warnings.push({ text: '光鸭没有回收站，已禁用远程删除。空间不足时请手动整理。' })
    }
    if (['quark', 'uc'].includes(driveType) && subCount && quarkDownload.value) {
      warnings.push({ text: '多人观看原画会消耗下载额度，可改用云端转码。', action: 'quark_mode' })
    }
    return {
      builtin: driveBuiltinPolicy(driveType),
      driveType, entries, warnings, accent: accents[driveType] ?? '#9ca3af',
      active: enabled.filter(playing).length,
      alerts: accounts.filter(a => matchesStatus(a, 'alert')).length,
      enabledCount: enabled.length, driveLabel: normalizeDriveLabel(driveType),
      seedingHint, existingCrossTargets, addDriveActionLabel,
      masterCount: count('master') + count('standalone'), enabledSubCount: subCount, casCount: count('cas_backup'),
      autoAssign: AUTO_ASSIGN_ELIGIBLE_DRIVES.has(driveType) && !subCount &&
        count('standalone') > 0 && count('standalone') + count('master') >= 2,
      capacityLabel: `按已保存设置，可直接播放的账号有 ${playable.length} 个`,
      seedingLabel: driveType === 'guangya' ? '仅使用已有影片' : ['115', 'quark', 'uc'].includes(driveType) && subCount >= 2 && globalDraft.peer_sub_relay_enabled
        ? '已允许子号互传' : '',
    }
  })
})
const autoAssignCandidates = computed(() => groupedDriveCards.value.filter(g => g.autoAssign).map(g => g.driveLabel))
const driveWarnings = computed(() => groupedDriveCards.value.flatMap(group =>
  group.warnings.map(w => ({ ...w, drive: group.driveLabel }))))
const selection = ref<string>()
const selectedDrive = computed(() => {
  const groups = groupedDriveCards.value
  if (selection.value === 'overview' || groups.some(g => g.driveType === selection.value)) return selection.value
  return groups.find(g => g.alerts)?.driveType ?? groups.find(g => g.enabledCount > 1)?.driveType ?? 'overview'
})
function selectDrive(drive: string) {
  selection.value = drive
  statusFilter.value = 'all'
}
const visibleGroups = computed(() => statusFilter.value === 'all'
  ? groupedDriveCards.value.filter(g => g.driveType === selectedDrive.value)
  : groupedDriveCards.value.map(group => ({
    ...group, entries: group.entries.filter(({ acc }) => matchesStatus(acc, statusFilter.value)),
  })).filter(group => group.entries.length))
const filterSummary = computed(() => accountCounts.value.find(option => option.key === statusFilter.value))
function counts(group: typeof groupedDriveCards.value[number]) {
  return group.masterCount + ' 个主号 · ' + group.enabledSubCount + ' 个子号' + (group.casCount ? ' · ' + group.casCount + ' 个备份号' : '')
}

function getAccountGuardChips(acc: RoutingWorkbenchAccountRow): Array<{ text: string; tone: 'amber' | 'sky' | 'muted' }> {
  const d = accountDrafts[acc.id]
  if (!acc.enabled || !d) return []
  const chips: Array<{ text: string; tone: 'amber' | 'sky' | 'muted' }> = []
  if (d.strict_lease_max_ips.trim() !== '') {
    const v = Number(d.strict_lease_max_ips)
    chips.push({ text: v === 0 ? '不另设地址限制' : `同时限 ${v} 个观看地址`, tone: 'amber' })
  }
  if (d.ip_switch_cooldown_min.trim() !== '' && Number(d.ip_switch_cooldown_min) > 0) {
    chips.push({ text: `换地址等 ${d.ip_switch_cooldown_min} 分钟`, tone: 'sky' })
  }
  if (isStorage(acc)) chips.push({ text: '只存片，不播放', tone: 'amber' })
  const effAlwaysProxy = Boolean(workbench.value?.compiled_policy.effective_accounts[acc.id]?.always_proxy)
  if (effAlwaysProxy) {
    chips.push({ text: '始终走服务器中转', tone: 'sky' })
  }
  if (Boolean(d.always_proxy) !== effAlwaysProxy) {
    chips.push({
      text: d.always_proxy ? '待保存：始终走服务器中转' : '待保存：取消始终走服务器中转',
      tone: 'amber',
    })
  }
  if (allowProxy.value && workbench.value?.compiled_policy.effective_accounts[acc.id]?.proxy) {
    chips.push({ text: '已允许本机中转', tone: 'sky' })
  }
  if (Number(d.dl2_weight) !== 100) {
    chips.push({
      text: Number(d.dl2_weight) === 0 ? '最后使用（比例 0）' : `分流比例 ${d.dl2_weight}`,
      tone: 'muted',
    })
  }
  if (d.dl2_max_qps.trim()) {
    chips.push({ text: `每秒最多获取 ${d.dl2_max_qps} 次链接`, tone: 'muted' })
  }
  if (d.dl2_daily_redirect_limit.trim()) {
    chips.push({ text: `每天最多获取 ${d.dl2_daily_redirect_limit} 次链接`, tone: 'muted' })
  }
  if (allowProxy.value && ((acc.proxy_url_masked && !d.clear_proxy) || d.proxy_url.trim())) {
    chips.push({ text: '账号专用代理', tone: 'sky' })
  }
  if (acc.account_role === 'sub_player' && Number(d.replica_quota_gb || 0) > 0) {
    chips.push({ text: `缓存上限 ${d.replica_quota_gb} GB`, tone: 'muted' })
  }
  if (d.seed_max_file_size_gb.trim() && Number(d.seed_max_file_size_gb) > 0) {
    chips.push({ text: `复制单个文件上限 ${d.seed_max_file_size_gb} GB`, tone: 'muted' })
  }
  if (d.seed_min_free_gb.trim() && Number(d.seed_min_free_gb) > 0) {
    chips.push({ text: `复制前预留 ${d.seed_min_free_gb} GB`, tone: 'muted' })
  }
  if (acc.drive_type === '115' && acc.daily_share_used != null && (acc.effective_daily_share_limit ?? 0) > 0) {
    const used = Number(acc.daily_share_used || 0)
    const lim = Number(acc.effective_daily_share_limit || 0)
    chips.push({ text: `今日分享 ${used}/${lim}`, tone: used >= lim ? 'amber' : 'muted' })
  }
  if (Number(d.priority) !== 100) {
    chips.push({ text: `顺序 ${d.priority}`, tone: 'muted' })
  }
  return chips
}
</script>

<template>
  <section v-if="workbench" data-testid="workbench-multi-account-topology" class="min-w-0 space-y-3 text-xs">
    <div
      v-for="w in driveWarnings"
      :key="w.drive"
      class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-1.5 text-[11px] text-amber-800 dark:text-amber-200"
    >
      <span>{{ w.drive }} · {{ w.text }}</span>
      <a
        v-if="w.action === 'quark_mode'"
        href="/settings?section=dl302&sub=quark" target="_blank" rel="noopener"
        class="shrink-0 rounded-md border border-amber-500/45 bg-[hsl(var(--background)/0.85)] px-2 py-0.5 text-[11px] font-medium text-amber-800 hover:bg-amber-500/15 dark:text-amber-200 cursor-pointer"
      >
        查看网盘播放策略 →
      </a>
    </div>
    <div v-if="workbench.accounts.length" class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap gap-1.5">
        <button v-for="option in accountCounts" :key="option.key" type="button" :aria-pressed="statusFilter === option.key"
          :data-testid="'status-' + option.key" class="choice inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1.5 text-xs"
          @click="statusFilter = option.key">
          <span v-if="option.key !== 'all'" class="size-1.5 rounded-full"
            :class="option.key === 'playing' ? 'bg-emerald-500' : option.key === 'alert' ? 'bg-amber-500' : 'bg-[#E5B869]'" />
          {{ option.title }} <b class="tabular-nums">{{ option.count }}</b>
        </button>
      </div>
      <div class="flex flex-wrap items-center gap-2 tabular-nums text-muted-foreground">
        <span v-if="refreshFailed || stale || isRoutingOffline(workbench)">显示上次记录，在播和冷却状态可能有延迟。</span>
        <span title="包括近 30 分钟请求过播放的地址">当前观看地址（IP） {{ activeViewerIpTotal }} 个</span>
        <span>· 故障切换次数 {{ dl2Stats?.failover_switches ?? '—' }}</span>
        <Button v-if="autoAssignCandidates.length" size="sm" variant="outline" data-testid="workbench-auto-assign-btn"
          :disabled="locked" @click="handleAutoAssignRoles">
          <Sparkles class="size-3.5" />{{ autoAssigning ? '正在分配…' : '全盘一键组队' }}
        </Button>
      </div>
    </div>
    <p v-if="autoAssignCandidates.length" data-testid="workbench-auto-assign-banner"
      class="rounded-xl bg-[#E5B869]/10 px-3 py-2 text-xs leading-relaxed">
      {{ autoAssignCandidates.join('、') }} 可按已有影片和转存记录自动选择主号。转为子号会清除该账号的转存、扫描和整理目录设置。
    </p>
    <div
      v-if="writeBudgetActiveList.length"
      data-testid="workbench-write-budget-strip"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3.5 py-2 text-[11px]"
      :class="
        hasWriteBudgetRejection
          ? 'border-amber-500/45 bg-amber-500/10 text-amber-800 dark:text-amber-200'
          : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] text-[hsl(var(--muted-foreground))]'
      "
    >
      <div class="flex flex-wrap items-center gap-1.5">
        <span class="font-semibold text-[hsl(var(--foreground))]">近期尝试复制到子号的次数</span>
        <span
          v-for="item in writeBudgetActiveList"
          :key="item.key"
          class="inline-flex flex-wrap items-center gap-x-2 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2 py-0.5 font-mono text-[10.5px] text-[hsl(var(--foreground))]"
        >
          <strong class="font-medium">{{ item.label }}</strong>
          <span class="text-[hsl(var(--muted-foreground))]">近 1 分钟 {{ item.min ?? '—' }} · 近 1 小时 {{ item.hour ?? '—' }}</span>
          <span :class="{ 'font-semibold text-rose-600 dark:text-rose-400': item.rejected != null && item.rejected > 0 }">拦截 {{ item.rejected ?? '—' }}</span>
        </span>
      </div>
      <span class="font-mono text-[10.5px]">
        上限 {{ workbench.write_budget_snapshot?.max_per_minute ?? workbench.global_policy.playback_write_max_per_min }} 次/分钟 · {{ workbench.write_budget_snapshot?.max_per_hour ?? workbench.global_policy.playback_write_max_per_hour }} 次/小时
      </span>
    </div>
    <div v-if="!groupedDriveCards.length" class="cockpit-card text-center">
      <p class="my-3 text-sm font-medium">尚未添加网盘账号</p>
      <a href="/drives" class="inline-block pb-3 text-[var(--ink-gold)] hover:underline">前往添加网盘账号 →</a>
    </div>
    <div v-else class="grid min-w-0 grid-cols-1 items-start gap-3 lg:grid-cols-[248px_minmax(0,1fr)]">
      <nav data-testid="workbench-drive-rail" aria-label="选择网盘"
        class="flex min-w-0 gap-2 overflow-x-auto pb-1 lg:flex-col lg:rounded-[22px] lg:border lg:bg-[var(--panel)] lg:p-3">
        <button type="button" class="choice rail" data-testid="drive-overview"
          :aria-pressed="statusFilter === 'all' && selectedDrive === 'overview'" @click="selectDrive('overview')">
          <LayoutGrid class="mx-1 size-5 text-[var(--ink-gold)]" />全部总览
          <span class="ml-auto text-muted-foreground">{{ workbench.accounts.length }} 个账号</span>
        </button>
        <button v-for="group in groupedDriveCards" :key="group.driveType" type="button" class="choice rail"
          :data-testid="'drive-nav-' + group.driveType" :aria-pressed="statusFilter === 'all' && selectedDrive === group.driveType"
          @click="selectDrive(group.driveType)">
          <DriveIcon :code="group.driveType" size="sm" />
          <span class="text-left">{{ group.driveLabel }}
            <small class="mt-0.5 hidden text-[11px] font-normal text-muted-foreground lg:block">{{ counts(group) }}</small>
          </span>
          <span class="ml-auto flex items-center gap-1.5 text-muted-foreground">{{ group.entries.length }}
            <span class="size-2 rounded-full" :class="group.alerts ? 'bg-amber-500' : group.active ? 'bg-emerald-500' : 'bg-muted-foreground/30'" />
          </span>
        </button>
      </nav>

      <div data-testid="workbench-drive-cards" class="cockpit-card space-y-3">
        <div v-if="statusFilter !== 'all'" class="flex flex-wrap items-center justify-between gap-2">
          <strong>跨全盘筛选 · {{ filterSummary?.title }}（{{ filterSummary?.count }} 个账号）</strong>
          <button type="button" class="text-[var(--ink-gold)] hover:underline" @click="statusFilter = 'all'">返回分盘视图</button>
        </div>
        <template v-else-if="selectedDrive === 'overview'">
          <h3 class="text-sm font-semibold">全部网盘健康总览</h3>
          <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
            <button v-for="group in groupedDriveCards" :key="group.driveType" type="button"
              :data-testid="'overview-' + group.driveType" :style="{ borderLeftColor: group.accent }"
              class="min-w-0 space-y-3 rounded-2xl border border-l-4 bg-card p-3.5 text-left transition hover:shadow-md"
              @click="selectDrive(group.driveType)">
              <span class="flex flex-wrap items-center gap-2">
                <DriveIcon :code="group.driveType" size="sm" />
                <strong class="mr-auto text-sm">{{ group.driveLabel }}</strong>{{ counts(group) }}
              </span>
              <span class="flex flex-wrap gap-1.5">
                <Badge v-if="group.active" class="bg-emerald-500/10 text-emerald-600">{{ group.active }} 个账号正在播放</Badge>
                <Badge v-else variant="secondary">{{ group.enabledCount ? '暂无播放' : '已禁用' }}</Badge>
                <Badge v-if="group.alerts" class="bg-amber-500/10 text-amber-600">冷却 / 异常 {{ group.alerts }}</Badge>
                <Badge v-if="group.existingCrossTargets.length" variant="outline">已接入接收盘 · {{ group.existingCrossTargets.map(normalizeDriveLabel).join(' / ') }}</Badge>
                <Badge v-else-if="group.seedingHint?.crossTargetDrives.length" variant="outline">可添加其他网盘</Badge>
              </span>
              <span class="block leading-relaxed text-muted-foreground">{{ group.seedingHint?.crossDriveText || group.capacityLabel }}</span>
            </button>
          </div>
        </template>
        <p v-if="statusFilter !== 'all' && !visibleGroups.length" class="py-8 text-center text-muted-foreground">暂无符合筛选条件的账号</p>
        <article v-for="group in visibleGroups" :key="group.driveType" class="drive-cluster space-y-2"
          :data-testid="'workbench-drive-card-' + group.driveType">
          <header class="space-y-2 rounded-xl border-l-4 p-3" :style="{ borderColor: group.accent, backgroundColor: group.accent + '12' }">
            <div class="flex flex-wrap items-center gap-2">
              <DriveIcon :code="group.driveType" />
              <strong class="text-sm">{{ group.driveLabel }}</strong>
              <Badge variant="outline">{{ counts(group) }}</Badge>
              <button v-if="statusFilter !== 'all'" type="button" class="ml-auto text-[var(--ink-gold)]" @click="selectDrive(group.driveType)">进入 {{ group.driveLabel }} →</button>
              <template v-else>
                <Badge v-if="group.driveType === 'guangya' && workbench.provider_capabilities.guangya?.remote_delete === false" variant="secondary">
                  仅存不删 · 保护原片
                </Badge>
                <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-1 text-xs">{{ group.capacityLabel }}</span>
                <div class="ml-auto flex min-w-0 max-w-full flex-wrap items-center gap-2.5">
                  <label class="flex min-w-0 max-w-full items-center gap-1.5">
                    <span class="shrink-0">分流方式</span>
                    <select :data-testid="`drive-route-strategy-${group.driveType}`" :disabled="busy || stale"
                      class="min-w-0 max-w-full rounded-md border bg-background px-2 py-1.5 text-xs disabled:opacity-60"
                      :value="getDriveRouteStrategy(group.driveType)"
                      @change="setDriveRouteStrategy(group.driveType, ($event.target as HTMLSelectElement).value)">
                      <option value="">跟随全局（{{ ROUTE_STRATEGY_LABELS[globalDraft.route_strategy] || '按顺序' }}）</option>
                      <option v-for="(label, strategy) in driveStrategies" :key="strategy" :value="strategy">{{ label }}</option>
                    </select>
                  </label>
                  <label
                    class="flex min-w-0 max-w-full cursor-pointer items-center gap-1.5 rounded-md border border-[hsl(var(--border))] bg-background/70 px-2 py-1 text-xs"
                    :class="busy || stale ? 'cursor-not-allowed opacity-60' : 'hover:border-[var(--rim)]'"
                    title="仅在所有直连账号因异地地址受限或 403/限流无法播放时，自动借已开启的本机/边缘中转临时救场，不影响正常直连。"
                  >
                    <input
                      type="checkbox"
                      role="switch"
                      class="size-3.5 shrink-0 accent-amber-500 disabled:cursor-not-allowed"
                      :data-testid="`drive-auto-proxy-${group.driveType}`"
                      :disabled="busy || stale"
                      :checked="getDriveAutoProxyOnDirectFailure(group.driveType)"
                      @change="setDriveAutoProxyOnDirectFailure(group.driveType, ($event.target as HTMLInputElement).checked)"
                    />
                    <span class="min-w-0 whitespace-normal">直连受限时自动借中转兜底</span>
                  </label>
                </div>
                <span v-if="group.seedingLabel" class="text-xs text-[hsl(var(--muted-foreground))]">{{ group.seedingLabel }}</span>
              </template>
            </div>
            <div
              v-if="statusFilter === 'all' && group.seedingHint"
              :data-testid="`workbench-drive-seeding-hint-${group.driveType}`"
              class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]"
            >
              <div class="min-w-0">
                同盘复制：{{ group.seedingHint.sameDriveText }}
                <span aria-hidden="true" class="mx-1 opacity-50">|</span>
                跨盘秒传：{{ group.seedingHint.crossDriveText }}
                <span
                  v-if="group.existingCrossTargets.length"
                  class="ml-1 inline-block rounded-full bg-emerald-500/10 px-2 text-[11px] text-emerald-700 dark:text-emerald-300"
                >已接入接收盘：{{ group.existingCrossTargets.map(normalizeDriveLabel).join(' / ') }}</span>
              </div>
              <a
                v-if="group.addDriveActionLabel"
                href="/drives"
                :data-testid="`workbench-drive-add-link-${group.driveType}`"
                class="shrink-0 font-medium text-amber-700 underline-offset-4 hover:underline dark:text-[#E5B869]"
              >{{ group.addDriveActionLabel }}</a>
            </div>
            <div :data-testid="`workbench-drive-builtin-policy-${group.driveType}`" :title="group.builtin.summary"
              class="flex min-w-0 items-center gap-1 overflow-x-auto whitespace-nowrap text-[11px] text-muted-foreground">
              内置默认：
              <span v-for="chip in group.builtin.chips" :key="chip" class="rounded-md bg-background/70 px-1.5 py-0.5">{{ chip }}</span>
            </div>
          </header>
          <div v-if="group.driveType === '115' && group.enabledCount > 0 && statusFilter === 'all'" data-testid="guard-115"
            class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#E5B869]/40 bg-[#E5B869]/10 p-3">
            <div class="space-y-1">
              <strong>115 防风控保护 · {{ presetAutoFilled115Ids.size ? '已预填 ' + presetAutoFilled115Ids.size + ' 个账号'
                : allRecommended ? '推荐保护已生效' : blank115.length ? blank115.length + ' 个账号可预填' : '已自定义' }}</strong>
              <p class="text-muted-foreground">推荐每个账号限 1 个观看地址，换地址等待 120 分钟。只填空白项，也可在「单号设置」中调整。</p>
            </div>
            <Button v-if="presetAutoFilled115Ids.size" size="sm" variant="outline" @click="undo115">撤回本次自动预填</Button>
            <Button v-if="blank115.length" size="sm" variant="outline" @click="fill115">一键开启推荐保护</Button>
          </div>
          <div v-for="({ acc, isIndentedChild, reason, unrestricted, trafficBytes }, index) in group.entries" :key="acc.id" class="account-branch"
            :class="{ child: isIndentedChild && statusFilter === 'all', continued: group.entries[index + 1]?.isIndentedChild }">
            <article class="account-row rounded-xl border text-xs"
              :class="{
                'bg-[hsl(var(--card))]': acc.enabled,
                'bg-muted opacity-60': !acc.enabled,
                'border-amber-500/50': acc.enabled && cooling(acc),
              }">
              <div class="account-grid">
                <div class="min-w-0 break-words">
                  <div class="min-w-0">
                    <div class="flex flex-wrap items-center gap-1.5 font-medium text-[hsl(var(--foreground))]">
                      <span class="truncate">{{ acc.name }}</span>
                      <span v-if="trafficBytes && trafficBytes > 0" class="rounded-full bg-muted px-2 py-0.5 text-[11px] tabular-nums text-muted-foreground"
                        title="直连播放按文件大小估算，中转播放按实际发送量统计">今日约用 {{ formatTrafficBytes(trafficBytes) }}</span>
                      <Badge v-if="!acc.enabled" variant="outline" class="text-[11px]">已禁用 · 不参与分流播放</Badge>
                      <template v-else>
                        <AccountPlaybackStatus :account="acc.drive_type === '123pan' ? { ...acc, dl2_daily_streamed_bytes: 0 } : acc" can-write :disabled="busy" @cleared="refreshStatus()"
                          :cooling="routingStatsById.get(acc.id)?.quota_exhausted || routingStatsById.get(acc.id)?.in_cooldown || routingStatsById.get(acc.id)?.vip_limited" />
                        <span v-if="acc.risk_frozen" class="restriction-pill">风控冻结</span>
                        <span v-if="acc.dl2_quota_exhausted || routingStatsById.get(acc.id)?.quota_exhausted" class="restriction-pill">流量耗尽</span>
                        <span v-else-if="!acc.risk_frozen && (acc.dl2_in_cooldown || routingStatsById.get(acc.id)?.in_cooldown)" class="restriction-pill">播放冷却中</span>
                        <span v-if="acc.active_strict_leases > 0 && effectiveMaxIps(acc) > 0 && acc.active_strict_leases >= effectiveMaxIps(acc)"
                          class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-700 dark:text-amber-300">观看地址已满</span>
                        <span v-else-if="acc.cooldown_leases_count"
                          class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[11px] text-sky-700 dark:text-sky-300">更换观看地址需等待</span>
                        <span v-if="playing(acc)" class="inline-block shrink-0 rounded-full bg-emerald-500/10 px-2 py-0.5 text-[10.5px] font-medium text-emerald-700 dark:text-emerald-300">正在播放</span>
                      </template>
                    </div>
                    <div v-if="acc.enabled" class="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
                      <button
                        type="button"
                        :data-testid="`workbench-lease-detail-btn-${acc.id}`"
                        :title="unrestricted ? '当前网盘或账号未限制同时观看地址数，不统计地址占用；如需限制，请点右侧「单号设置」' : undefined"
                        class="inline-flex flex-wrap items-center gap-1 rounded px-1 py-0.5 transition cursor-pointer"
                        :class="
                          acc.active_strict_leases > 0 || (acc.cooldown_leases_count || 0) > 0
                            ? 'bg-amber-500/15 font-medium text-amber-700 hover:bg-amber-500/25 dark:text-amber-300'
                            : 'hover:bg-[hsl(var(--muted))]'
                        "
                        @click="openLeaseDetailModal(acc)"
                      >
                        <span v-if="unrestricted">未设地址上限（不限同时观看）</span>
                        <span v-else>当前观看地址（IP） {{ acc.active_strict_leases ?? 0 }} 个 · 明细</span>
                        <span v-if="(acc.cooldown_leases_count || 0) > 0">· 冷却 {{ acc.cooldown_leases_count }}</span>
                      </button>
                      <button v-if="acc.recent_viewer_ips?.length" type="button"
                        :data-testid="`workbench-recent-ips-${acc.id}`"
                        class="max-w-full break-all rounded px-1 py-0.5 text-left font-medium text-sky-700 hover:underline dark:text-sky-300"
                        @click="openLeaseDetailModal(acc)">
                        近 30 分钟请求 IP（{{ acc.recent_viewer_ips.length }}）：{{ acc.recent_viewer_ips.slice(0, 2).map(item => item.client_ip).join('、') }}<template
                          v-if="acc.recent_viewer_ips.length > 2"> 等 {{ acc.recent_viewer_ips.length }} 个</template>
                      </button>
                      <span v-if="acc.runtime_source">
                        {{ acc.runtime_source === 'go_authority' ? '实时数据' : acc.runtime_source === 'ledger_db' ? '已保存记录' : '历史记录' }}
                      </span>
                      <span v-if="(acc.ip_history_count != null || acc.ip_history_remaining_sec != null) && (!unrestricted || (acc.ip_history_remaining_sec ?? 0) > 0)">
                        {{ group.driveType === '115' ? '115 保护期内的历史观看地址' : '历史观看地址' }} {{ acc.ip_history_count ?? '—' }} 个
                        <template v-if="acc.ip_history_remaining_sec != null"> · 剩余 {{ formatDurationCompact(acc.ip_history_remaining_sec) }}</template>
                      </span>
                      <span v-if="acc.risk_frozen" class="font-medium text-amber-700 dark:text-amber-300">
                        风控冷却中，已冻结<template v-if="acc.risk_freeze_remaining_sec != null"> · 剩余 {{ formatDurationCompact(acc.risk_freeze_remaining_sec) }}</template>
                      </span>
                      <span v-else-if="acc.risk_frozen === false">未冻结</span>
                    </div>
                  </div>
                </div>
                <div class="min-w-0">
                  <Badge variant="secondary" class="text-[11px]">
                    {{
                      acc.account_role === 'master'
                        ? getBoundSubCount(acc.id) > 0
                          ? `主存号 · ${getBoundSubCount(acc.id)} 个子号`
                          : acc.can_master_storage_only
                            ? '主存号 · 有其他网盘备份'
                            : '主存号 · 未绑子号'
                        : ROLE_LABELS[acc.account_role] || '未知角色'
                    }}
                  </Badge>
                  <div
                    v-if="acc.account_role === 'sub_player' && getBoundMasterNames(acc).length"
                    class="mt-0.5 max-w-[160px] truncate text-[10.5px] text-[hsl(var(--muted-foreground))]"
                    :title="`已绑定主号：${getBoundMasterNames(acc).join('、')}`"
                  >
                    {{
                      getBoundMasterNames(acc).length > 1
                        ? `已绑定 ${getBoundMasterNames(acc).length} 个主号`
                        : `→ ${getBoundMasterNames(acc)[0]}`
                    }}
                  </div>
                </div>
                <div class="min-w-0">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <!-- 主号保护 -->
                    <select
                      v-if="acc.account_role === 'master'"
                      v-model="accountDrafts[acc.id].master_playback_policy"
                      :disabled="!acc.enabled"
                      :title="!acc.enabled ? disabledAccountTitle : undefined"
                      :data-testid="`workbench-inline-master-policy-${acc.id}`"
                      class="h-7 max-w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--card))] px-2 text-[11px] text-[hsl(var(--foreground))]"
                    >
                      <option value="inherit">主号跟随默认</option>
                      <option value="master_fallback_only">优先子号，主号接手</option>
                      <option value="master_storage_only" :disabled="acc.can_master_storage_only === false">
                        {{ acc.can_master_storage_only === false ? '只存片，不播放（需先绑定子号或在其他网盘备份）' : '只存片，不播放' }}
                      </option>
                      <option value="master_active">主号正常参与播放</option>
                    </select>
                    <Dl302AccountSeedingChips v-if="acc.enabled"
                      :budget="workbench.write_budget_snapshot?.accounts?.[String(acc.id)]"
                      :seed-stat="seedStatFor(acc)" :is-player="acc.account_role === 'sub_player'" />
                    <template v-for="chip in getAccountGuardChips(acc)" :key="chip.text">
                      <span
                        class="rounded-full px-2 py-0.5 text-[10.5px] font-medium"
                        :class="
                          chip.tone === 'amber'
                            ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                            : chip.tone === 'sky'
                              ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                              : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                        "
                      >
                        {{ chip.text }}
                      </span>
                    </template>
                    <span
                      v-if="acc.enabled && !getAccountGuardChips(acc).length"
                      :title="group.builtin.chips.join(' · ')"
                      class="text-[11px] text-[hsl(var(--muted-foreground))]"
                    >
                      跟随网盘内置默认
                    </span>
                  </div>
                </div>
                <div class="min-w-0" aria-label="实时健康 / 延迟">
                  <span v-if="!acc.enabled" class="text-[11px] text-muted-foreground">已停用</span>
                  <div v-else-if="routingStatsById.get(acc.id)" class="space-y-0.5 tabular-nums">
                    <div class="flex flex-wrap items-center gap-1.5">
                      <span
                        class="font-semibold"
                        :class="
                          (routingStatsById.get(acc.id)?.health_score ?? 100) >= 80
                            ? 'text-emerald-600 dark:text-emerald-400'
                            : (routingStatsById.get(acc.id)?.health_score ?? 100) >= 50
                              ? 'text-amber-600 dark:text-amber-400'
                              : 'text-rose-500'
                        "
                      >
                        {{ routingStatsById.get(acc.id)?.health_score }}分
                      </span>
                      <span
                        v-if="!acc.risk_frozen && routingStatsById.get(acc.id)?.in_cooldown"
                        class="rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-400"
                        :title="reason"
                      >
                        冷却 {{ routingStatsById.get(acc.id)?.cooldown_remaining_s }} 秒
                      </span>
                      <span
                        v-else-if="routingStatsById.get(acc.id)?.vip_limited"
                        class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                      >
                        暂时少用 {{ routingStatsById.get(acc.id)?.vip_limited_remaining_s }} 秒
                      </span>
                    </div>
                    <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">
                      获取链接成功 {{ routingStatsById.get(acc.id)?.success_count }} / {{ routingStatsById.get(acc.id)?.selected_count }}
                      · {{ routingStatsById.get(acc.id)?.avg_resolve_ms != null ? `${routingStatsById.get(acc.id)?.avg_resolve_ms}ms` : '-' }}
                    </div>
                  </div>
                  <span v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">暂无记录</span>
                </div>
                <div class="row-actions flex flex-wrap items-center justify-end gap-1" :title="!acc.enabled ? disabledAccountTitle : undefined">
                  <Button
                    v-if="hasStrictLease(acc) || acc.cooldown_leases_count || acc.ip_history_count"
                    variant="outline"
                    size="sm"
                    class="h-7 shrink-0 px-2 text-[11px] text-amber-700 dark:text-amber-300"
                    :data-testid="`workbench-quick-release-${acc.id}`"
                    :title="!acc.enabled && !hasStrictLease(acc) ? disabledAccountTitle : releaseHint"
                    :disabled="busy || (!acc.enabled && !hasStrictLease(acc))"
                    @click="openLeaseDetailModal(acc)"
                  >
                    <Unlock class="mr-1 h-3 w-3" />
                    {{ acc.cooldown_leases_count || acc.ip_history_count ? '清除地址记录' : '释放观看地址' }}
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    class="h-8 shrink-0 px-2 text-xs"
                    :data-testid="`workbench-tune-${acc.id}`"
                    :disabled="!acc.enabled"
                    :title="!acc.enabled ? disabledAccountTitle : undefined"
                    @click="tuningId = acc.id"
                  >
                    <SlidersHorizontal class="mr-1 size-3.5" />
                    单号设置
                  </Button>
                  <Button variant="ghost" size="sm" class="h-8 shrink-0 px-2 text-xs" :disabled="!acc.enabled || locked"
                    :title="!acc.enabled ? disabledAccountTitle : undefined" @click="openRoleModal(acc)">
                    <UserCog class="mr-1 h-3.5 w-3.5" />
                    改角色
                  </Button>
                </div>
              </div>
              <div v-if="reason" :data-testid="`workbench-account-error-${acc.id}`"
                class="border-t border-amber-500/20 bg-amber-500/10 px-3 py-2 text-amber-800 dark:text-amber-200">
                <p class="line-clamp-2 break-words" :title="reason">{{ reason }}</p>
              </div>
              <div v-if="acc.enabled && acc.account_role === 'master' && isStorage(acc)" class="border-t p-3">
                <label class="flex cursor-pointer items-start gap-3 text-xs">
                  <input
                    type="checkbox" role="switch" class="mt-0.5 size-4 shrink-0 accent-amber-500"
                    :data-testid="'cold-miss-' + acc.id" v-model="coldMiss[acc.id]"
                  />
                  <span>
                    <strong class="font-medium">其他账号都没有这部影片时，允许主号临时播放</strong>
                    <span class="mt-1 block max-w-xl whitespace-normal leading-relaxed text-[hsl(var(--muted-foreground))]">
                      子号和其他网盘都没有可播放的同一部影片时，主号通过风控检查后可播放一次，同时在后台复制到子号。
                    </span>
                  </span>
                </label>
              </div>
            </article>
          </div>
        </article>
      </div>
    </div>
  </section>
</template>

<style scoped>
.rail { display: flex; flex-shrink: 0; align-items: center; gap: 10px; border: 1px solid transparent; padding: 8px 12px; border-radius: 999px; font-weight: 600; }
@media (min-width: 1024px) { .rail { border-radius: 14px; padding: 12px; } }
.choice { cursor: pointer; transition: background-color .18s, border-color .18s; }
.restriction-pill { color: #be123c; background: #f43f5e1a; border-radius: 999px; padding: 2px 8px; font-size: 11px; }
.dark .restriction-pill { color: #fda4af; }
.choice:hover, .account-row:hover { border-color: var(--rim); }
.choice[aria-pressed=true] {
  color: var(--ink-gold);
  background: var(--wash);
  border-color: var(--rim);
}
.drive-cluster { container-type: inline-size; }
.account-grid {
  display: grid;
  align-items: center;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
  padding: 10px 12px;
}
.row-actions { grid-column: 1 / -1; }
.account-branch.child { position: relative; padding-left: 23px; }
.account-branch.child::before, .account-branch.child.continued::after {
  content: '';
  position: absolute;
  left: 9px;
  top: -9px;
  bottom: 50%;
  width: 14px;
  border-left: 1.5px solid var(--rim);
}
.account-branch.child::before {
  border-bottom: 1.5px solid var(--rim);
  border-bottom-left-radius: 8px;
}
.account-branch.child.continued::after { top: 50%; bottom: -9px; }
@container (min-width: 570px) {
  .account-grid { grid-template-columns: minmax(0, 1.35fr) minmax(0, 0.85fr) minmax(0, 1.15fr) minmax(0, 1fr); }
}
@container (min-width: 900px) {
  .account-grid {
    grid-template-columns: minmax(0, 1.55fr) minmax(0, 0.78fr) minmax(0, 1.25fr) minmax(0, 1.02fr) auto;
    gap: 10px 14px;
    padding: 9px 14px;
  }
  .row-actions {
    grid-column: auto;
    flex-wrap: nowrap;
    justify-self: end;
    white-space: nowrap;
  }
}
@container (max-width: 350px) {
  .account-grid { grid-template-columns: minmax(0, 1fr); }
}
</style>
