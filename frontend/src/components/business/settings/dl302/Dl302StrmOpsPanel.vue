<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Eye,
  FolderOpen,
  GitCompareArrows,
  Globe,
  Pause,
  Play,
  RefreshCw,
  ShieldAlert,
  SlidersHorizontal,
  Trash2,
  X,
  Zap,
} from 'lucide-vue-next'
import ThreeWayReconcileCard from '../ThreeWayReconcileCard.vue'
import StrmDirectoryPreviewCard from '../StrmDirectoryPreviewCard.vue'
import StrmPlatformMigrateCard from './StrmPlatformMigrateCard.vue'
import StrmControlCard from './StrmControlCard.vue'
import StrmSidecarMirrorPanel from './StrmSidecarMirrorPanel.vue'
import { fetchStrmDeleteSyncStatus, type StrmDeleteSyncStatus } from '@/api/dl302'
import { useDl302Context } from './useDl302State'

type ActiveToolKey = 'preview' | 'maintenance' | 'migrate' | null

const {
  router,
  canWrite,
  activeTab,
  strmSubTab,
  healthChecking,
  strmHealthResult,
  handleStrmHealthCheck,
  reconcilingOrphans,
  strmReconcileResult,
  handleStrmReconcile,
  loading,
  form,
  strmSummary,
  savingSidecarPrefs,
  saveSidecarPrefs,
  sidecarMirrorStatus,
  lastSidecarMirrorResult,
  sidecarMirrorCategories,
  sidecarMirrorMaxFiles,
  prefixAudit,
  fullPrefixAuditJob,
  fullPrefixAuditRunning,
  fullPrefixAuditCancelling,
  handleStartFullPrefixAudit,
  handleCancelFullPrefixAudit,
  rewriteLoading,
  rewriteForm,
  rewriteResult,
  lastMigrationSnapshot,
  newPrefixValidation,
  loadPrefixAudit,
  handleRewritePrefix,
  handleRollbackMigration,
  strmSyncing,
  strmFullPruneOrphans,
  strmSkipStaticIfCached,
  strmSyncAccountId,
  strmScanIntervalSec,
  strmScanConcurrency,
  strmSyncResult,
  strmSyncJob,
  rebuildBannerDismissed,
  strmCheckpoints,
  strmRunningScans,
  pausingAccountIds,
  strmSyncAccounts,
  strmFullSyncEstimate,
  strmPausing,
  globalSyncState,
  handleStrmSync,
  handlePauseStrmSync,
  handlePauseAccountScan,
  formatTime,
} = useDl302Context()

// 统一可折叠「STRM 总控卡」+ 3 格运维工具箱单开互斥（默认始终收起，把首屏让给生成方式与全量同步）
const controlCardRef = ref<HTMLElement | null>(null)
const controlCardExpanded = ref(false)
const deleteSyncStatus = ref<StrmDeleteSyncStatus | null>(null)
const deleteSyncLoading = ref(false)
const syncParamsOpen = ref(false)
const sidecarControlsOpen = ref(false)
const missedDirsExpanded = ref(false)
const reconcileEmbeddedOpen = ref(false)
const previewRenderKey = ref(0)

function handleControlCardExpandedChange(nextVal: boolean) {
  controlCardExpanded.value = nextVal
}

function openControlCard({ scroll = true } = {}) {
  controlCardExpanded.value = true
  if (scroll) {
    void nextTick(() => {
      controlCardRef.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    })
  }
}

async function loadDeleteSyncStatus() {
  if (deleteSyncLoading.value) return
  deleteSyncLoading.value = true
  try {
    deleteSyncStatus.value = await fetchStrmDeleteSyncStatus()
  } catch {
    // 后台状态条降级忽略，不打断主页面
  } finally {
    deleteSyncLoading.value = false
  }
}

onMounted(() => {
  if (activeTab.value === 'strm') {
    void loadDeleteSyncStatus()
  }
})

watch(
  () => activeTab.value,
  (tab) => {
    if (tab === 'strm' && !deleteSyncStatus.value) {
      void loadDeleteSyncStatus()
    }
  },
)

function resolveInitialTool(sub: string): ActiveToolKey {
  if (sub === 'preview') return 'preview'
  if (sub === 'reconcile' || sub === 'health') return 'maintenance'
  if (sub === 'migrate') return 'migrate'
  return null
}

const activeTool = ref<ActiveToolKey>(resolveInitialTool(strmSubTab.value))
const syncSectionRef = ref<HTMLElement | null>(null)
const toolWorkspaceRef = ref<HTMLElement | null>(null)

const sidecarCategorySummary = computed(() => {
  const labels: Record<string, string> = { subtitle: '字幕', nfo: 'NFO', artwork: '海报' }
  const picked = sidecarMirrorCategories.value.map((k) => labels[k] || k)
  return picked.length ? picked.join(' · ') : '未选类型'
})

function handleToggleSidecarMirror(enabled: boolean) {
  if (enabled) sidecarControlsOpen.value = true
  void saveSidecarPrefs({ strm_mirror_sidecars: enabled })
}

const sidecarProgress = computed(() => sidecarMirrorStatus.value?.progress || null)

function formatEtaDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return ''
  const s = Math.max(1, Math.round(seconds))
  if (s < 60) return `约 ${s} 秒`
  const mins = Math.floor(s / 60)
  const rem = s % 60
  if (mins < 60) return rem >= 5 ? `约 ${mins} 分 ${rem} 秒` : `约 ${mins} 分钟`
  const hrs = Math.floor(mins / 60)
  const remM = mins % 60
  return remM > 0 ? `约 ${hrs} 小时 ${remM} 分` : `约 ${hrs} 小时`
}

const liveSyncEtaLabel = computed(() => {
  const job = strmSyncJob.value
  if (!job || job.status !== 'running') return ''
  if (job.eta_seconds != null && job.eta_seconds > 0) {
    const dur = formatEtaDuration(job.eta_seconds)
    return job.eta_basis === 'scan_live' ? `预计剩余 ${dur}（动态估算）` : `预计剩余 ${dur}`
  }
  return '预计剩余：估算中...'
})

const refreshErrorsExpanded = ref(false)
const syncIntegrity = computed(() => strmSyncResult.value?.integrity || null)
const syncMissedPaths = computed(() => {
  return syncIntegrity.value?.failed_dir_paths || strmSyncResult.value?.failed_dir_paths || []
})
const syncFailedDirsCount = computed(() => {
  return Number(syncIntegrity.value?.failed_dirs ?? strmSyncResult.value?.failed_dirs ?? 0)
})
const syncRecoveredDirsCount = computed(() => {
  return Number(syncIntegrity.value?.recovered_failed_dirs ?? strmSyncResult.value?.recovered_failed_dirs ?? 0)
})
const syncRefreshErrors = computed(() => {
  return Array.isArray(syncIntegrity.value?.refresh_errors) ? syncIntegrity.value.refresh_errors.filter(Boolean) : []
})
const syncNonFailedDirRefreshErrors = computed(() => {
  return syncRefreshErrors.value.filter((msg) => !String(msg).includes('经 2 轮回炉仍失败'))
})
const syncEmptyCacheAccounts = computed(() => {
  return Array.isArray(strmSyncResult.value?.empty_cache_accounts) ? strmSyncResult.value.empty_cache_accounts : []
})
const syncMissingCount = computed(() => {
  return Number(syncIntegrity.value?.missing_count ?? 0)
})
const syncSkippedOsErrors = computed(() => {
  return Number(syncIntegrity.value?.skipped_os_errors ?? 0)
})
const syncIntegrityIncomplete = computed(() => {
  return (
    syncIntegrity.value?.complete === false ||
    syncFailedDirsCount.value > 0 ||
    syncRefreshErrors.value.length > 0 ||
    syncEmptyCacheAccounts.value.length > 0 ||
    syncMissingCount.value > 0 ||
    syncSkippedOsErrors.value > 0
  )
})
const syncIncompleteReasons = computed(() => {
  const reasons: string[] = []
  if (syncFailedDirsCount.value > 0) {
    reasons.push(`经 2 轮回炉仍有 ${syncFailedDirsCount.value} 个遗漏目录`)
  }
  if (syncNonFailedDirRefreshErrors.value.length > 0) {
    reasons.push(`部分账号缓存刷新未完成或仍在后台首扫（${syncNonFailedDirRefreshErrors.value.length} 项）`)
  }
  if (syncEmptyCacheAccounts.value.length > 0) {
    const names = syncEmptyCacheAccounts.value
      .map((item) => item.name)
      .filter(Boolean)
      .join('、')
    reasons.push(names ? `${names} 目录缓存为空` : `${syncEmptyCacheAccounts.value.length} 个账号目录缓存为空`)
  }
  if (syncMissingCount.value > 0) {
    reasons.push(`缺失 ${syncMissingCount.value} 条候选 .strm`)
  }
  if (syncSkippedOsErrors.value > 0) {
    reasons.push(`本地落盘跳过 ${syncSkippedOsErrors.value} 个 I/O 异常`)
  }
  if (!reasons.length && syncIntegrity.value?.complete === false) {
    reasons.push('部分账号尚未完成全量缓存校验')
  }
  return reasons
})

function toggleTool(key: Exclude<ActiveToolKey, null>) {
  if (activeTool.value === key) {
    activeTool.value = null
    return
  }
  activeTool.value = key
  if (key === 'maintenance' && strmSubTab.value === 'reconcile') {
    reconcileEmbeddedOpen.value = true
  }
  void nextTick(() => {
    toolWorkspaceRef.value?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  })
}

function openTool(key: Exclude<ActiveToolKey, null>, { expandReconcile = false } = {}) {
  activeTool.value = key
  if (key === 'maintenance' && expandReconcile) {
    reconcileEmbeddedOpen.value = true
  }
  void nextTick(() => {
    toolWorkspaceRef.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}

function scrollToSync() {
  void nextTick(() => {
    syncSectionRef.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}

// 重写完成时自动刷新目录预览
watch(
  () => [strmSyncJob.value?.job_id, strmSyncJob.value?.mode, strmSyncJob.value?.finished] as const,
  ([, mode, finished], [, , prevFinished]) => {
    if (mode === 'rebuild' && finished && !prevFinished) {
      previewRenderKey.value += 1
    }
  },
)

// 兼容所有 ?sub= 深链定位
watch(
  () => strmSubTab.value,
  (sub) => {
    if (sub === 'config') {
      openControlCard({ scroll: false })
    } else if (sub === 'preview') {
      openTool('preview')
    } else if (sub === 'reconcile') {
      openTool('maintenance', { expandReconcile: true })
    } else if (sub === 'health') {
      openTool('maintenance')
    } else if (sub === 'migrate') {
      openTool('migrate')
    } else if (sub === 'sidecars') {
      sidecarControlsOpen.value = true
      scrollToSync()
    }
  },
  { immediate: true },
)

const activeToolMeta = computed(() => {
  switch (activeTool.value) {
    case 'preview':
      return { title: '各网盘目录缓存状态', subtitle: '核对各盘缓存条数与单盘一键刷新（查看 /strm 文件请直达文件管理）', icon: FolderOpen }
    case 'maintenance':
      return { title: 'STRM 巡检、孤儿回收与三方对账', subtitle: '死链自愈、孤儿安全移入 .trash/ 与缓存/磁盘/媒体库差集核对', icon: ShieldAlert }
    case 'migrate':
      return { title: '跨平台迁移与播放地址切换', subtitle: '原地改写他平台 .strm 保留 NFO、只读导入元数据或批量换前缀', icon: Globe }
    default:
      return null
  }
})
</script>

<template>
  <!-- ================= STRM 同步极简工作台（v2.53.0） ================= -->
  <div v-show="activeTab === 'strm'" class="space-y-4">
    <!-- ① 统一可折叠「STRM 总控卡」（整合总开关、核心配置、115 外部实时删源与 Emby 局部刷新） -->
    <div ref="controlCardRef">
      <StrmControlCard
        :expanded="controlCardExpanded"
        :delete-sync-status="deleteSyncStatus"
        @update:expanded="handleControlCardExpandedChange"
        @delete-sync-updated="(st) => { deleteSyncStatus = st }"
        @refresh-delete-sync="loadDeleteSyncStatus"
      />
    </div>

    <div
      v-if="strmSummary.cookie_missing_accounts.length"
      class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-500/30 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-700 dark:text-amber-300"
    >
      <span>
        已跳过 {{ strmSummary.cookie_missing_accounts.length }} 个缺网页 Cookie 的账号（{{ strmSummary.cookie_missing_accounts.map((a) => a.name).join('、') }}）
      </span>
      <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" @click="router.push('/drives')">前往网盘账号</Button>
    </div>

    <!-- 配置变更后 0-API 重写实时横幅（仅重写进行中或刚完成时展示） -->
    <div
      v-if="strmSyncJob && strmSyncJob.mode === 'rebuild' && !strmSyncJob.finished"
      class="rounded-2xl border border-sky-500/35 bg-sky-500/[0.06] px-4 py-3 space-y-2 text-xs"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <span class="inline-flex items-center gap-1.5 font-semibold text-sky-700 dark:text-sky-300">
          <RefreshCw class="h-3.5 w-3.5 animate-spin" />
          后台按本地缓存快速重写存量 .strm 中（{{ strmSyncJob.write_done }} / {{ strmSyncJob.write_total || '...' }}）
        </span>
        <span class="font-mono font-semibold tabular-nums">{{ Math.max(0, Math.min(100, strmSyncJob.percent || 0)) }}%</span>
      </div>
      <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
        <div class="h-full rounded-full bg-sky-500 transition-all duration-300" :style="{ width: `${Math.max(4, Math.min(100, strmSyncJob.percent || 0))}%` }" />
      </div>
    </div>

    <div
      v-else-if="strmSyncJob && strmSyncJob.mode === 'rebuild' && strmSyncJob.finished && !rebuildBannerDismissed"
      class="flex flex-wrap items-center justify-between gap-2 rounded-2xl border px-4 py-2.5 text-xs"
      :class="strmSyncJob.status === 'success' ? 'border-emerald-500/35 bg-emerald-500/[0.07] text-emerald-800 dark:text-emerald-200' : 'border-rose-500/35 bg-rose-500/[0.07] text-rose-800 dark:text-rose-200'"
    >
      <div class="flex items-center gap-2 min-w-0">
        <CheckCircle2 v-if="strmSyncJob.status === 'success'" class="h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
        <AlertTriangle v-else class="h-4 w-4 shrink-0 text-rose-600 dark:text-rose-400" />
        <span class="truncate font-medium">{{ strmSyncJob.message }}</span>
      </div>
      <div class="flex items-center gap-1.5 shrink-0">
        <Button v-if="strmSyncJob.status === 'success'" size="sm" variant="outline" class="h-7 px-2.5 text-[11px]" @click="router.push('/organize/files')">
          查看 /strm
          <ArrowRight class="ml-1 h-3 w-3" />
        </Button>
        <button type="button" class="inline-flex h-6 w-6 items-center justify-center rounded-md opacity-70 hover:opacity-100 cursor-pointer" @click="rebuildBannerDismissed = true">
          <X class="h-3.5 w-3.5" />
        </button>
      </div>
    </div>

    <!-- ② 极简同步主卡（聚焦日常最高频动作：全量 / 增量 + 进度 + 零遗漏核验） -->
    <div ref="syncSectionRef">
      <SettingCard
        title="全量 / 增量同步"
        description="首次建库点「全量同步」（支持断点续扫与遗漏目录自动回炉补扫），日常新增点「增量同步」"
        :icon="RefreshCw"
      >
        <div class="space-y-3 text-xs">
          <!-- 最近执行时间 + 轻量耗时估算 -->
          <div class="flex flex-wrap items-center justify-between gap-2 text-[hsl(var(--muted-foreground))]">
            <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
              <span>上次全量：{{ globalSyncState?.last_full_at ? formatTime(globalSyncState.last_full_at) : '尚未执行' }}</span>
              <span class="opacity-40">|</span>
              <span>上次增量：{{ globalSyncState?.last_incremental_at ? formatTime(globalSyncState.last_incremental_at) : '尚未执行' }}</span>
            </div>
            <span
              v-if="!strmSyncing && strmFullSyncEstimate?.summary_text"
              class="inline-flex items-center gap-1 rounded-full bg-sky-500/10 px-2.5 py-0.5 text-[11px] font-medium text-sky-700 dark:text-sky-300"
            >
              <Clock class="h-3 w-3 shrink-0" />
              {{ strmFullSyncEstimate.summary_text }}
            </span>
          </div>

          <!-- 后台正在活跃扫盘进度条 -->
          <div
            v-if="strmRunningScans.length && !strmSyncing"
            class="rounded-xl border border-sky-500/35 bg-sky-500/10 px-3 py-2.5 text-sky-800 dark:text-sky-200 space-y-2"
          >
            <div class="flex items-center gap-1.5 font-medium">
              <RefreshCw class="h-3.5 w-3.5 animate-spin shrink-0" />
              <span>后台正在扫描 {{ strmRunningScans.length }} 个网盘缓存，完成后将自动就绪</span>
            </div>
            <div
              v-for="rs in strmRunningScans"
              :key="`rs-${rs.account_id}`"
              class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5"
            >
              <div class="min-w-0">
                <span class="font-medium text-[hsl(var(--foreground))]">{{ rs.account_name }}</span>
                <span class="ml-2 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
                  已扫 {{ rs.scanned_dirs }} 目录 · 待扫 {{ rs.pending_dirs }} · 缓存 {{ rs.cached_items }}
                </span>
              </div>
              <Button
                size="sm"
                variant="outline"
                class="h-6 px-2 text-[11px] border-amber-500/45 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
                :disabled="!canWrite || pausingAccountIds[rs.account_id]"
                @click="handlePauseAccountScan(rs.account_id)"
              >
                <Pause class="mr-1 h-3 w-3" />
                {{ pausingAccountIds[rs.account_id] ? '暂停中...' : '安全暂停' }}
              </Button>
            </div>
          </div>

          <!-- 可续扫断点 / 遗漏目录补扫横幅 -->
          <div
            v-if="strmCheckpoints.length && !strmSyncing"
            class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2.5 text-amber-800 dark:text-amber-200 space-y-2"
          >
            <div class="font-medium">
              检测到 {{ strmCheckpoints.length }} 个可续扫断点 / 待补扫遗漏目录（直接续扫，无需重扫已完成的目录）
            </div>
            <div
              v-for="cp in strmCheckpoints"
              :key="cp.account_id"
              class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5"
            >
              <div class="min-w-0">
                <span class="font-medium text-[hsl(var(--foreground))]">{{ cp.account_name }}</span>
                <span class="ml-2 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
                  已扫 {{ cp.scanned_dirs }} · 待补 {{ cp.pending_dirs }} · 缓存 {{ cp.cached_items }}
                </span>
                <div v-if="cp.last_error" class="truncate text-[10px] text-amber-700 dark:text-amber-300" :title="cp.last_error">
                  原因：{{ cp.last_error }}
                </div>
              </div>
              <Button size="sm" variant="outline" class="h-6 px-2 text-[11px]" :disabled="!canWrite || strmSyncing" @click="handleStrmSync('full', cp.account_id)">
                <Play class="mr-1 h-3 w-3" />
                {{ cp.status === 'failed' ? '一键补扫遗漏' : '从断点继续' }}
              </Button>
            </div>
          </div>

          <!-- 同步实时进度面板 -->
          <div
            v-if="strmSyncJob && strmSyncJob.mode !== 'rebuild' && (strmSyncJob.status === 'running' || strmSyncJob.status === 'paused')"
            class="rounded-xl border p-3.5 space-y-2.5"
            :class="strmSyncJob.status === 'paused' ? 'border-amber-500/40 bg-amber-500/10' : 'border-sky-500/35 bg-sky-500/8'"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-2">
                <span
                  class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11px] font-semibold"
                  :class="strmSyncJob.status === 'paused' ? 'bg-amber-500/20 text-amber-700 dark:text-amber-300' : 'bg-sky-500/20 text-sky-700 dark:text-sky-300'"
                >
                  <RefreshCw v-if="strmSyncJob.status === 'running'" class="h-3 w-3 animate-spin" />
                  <Pause v-else class="h-3 w-3" />
                  {{
                    strmSyncJob.status === 'paused'
                      ? '已安全暂停（断点已保留）'
                      : strmSyncJob.stage === 'write_files'
                        ? '流式并发写入 .strm 中'
                        : '扫盘缓存刷新中'
                  }}
                </span>
                <span class="text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
                  已耗时 {{ Math.round(strmSyncJob.elapsed_sec || 0) }}s
                </span>
                <span
                  v-if="liveSyncEtaLabel"
                  class="inline-flex items-center gap-1 rounded-full bg-sky-500/12 px-2 py-0.5 text-[10.5px] font-medium text-sky-700 dark:text-sky-300 tabular-nums"
                >
                  <Clock class="h-3 w-3" />
                  {{ liveSyncEtaLabel }}
                </span>
              </div>
              <div class="flex items-center gap-2">
                <span class="font-mono text-xs font-semibold tabular-nums">{{ Math.max(0, Math.min(100, strmSyncJob.percent || 0)) }}%</span>
                <Button
                  v-if="strmSyncJob.status === 'running'"
                  size="sm"
                  variant="outline"
                  class="h-7 px-2.5 text-xs border-amber-500/40 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
                  :disabled="!canWrite || strmPausing || strmSyncJob.pause_requested"
                  @click="handlePauseStrmSync"
                >
                  <Pause class="mr-1 h-3 w-3" />
                  {{ strmPausing || strmSyncJob.pause_requested ? '正在存断点...' : '安全暂停' }}
                </Button>
                <Button
                  v-else
                  size="sm"
                  class="h-7 px-2.5 text-xs"
                  :disabled="!canWrite || strmSyncing"
                  @click="handleStrmSync(strmSyncJob.mode === 'incremental' ? 'incremental' : 'full', strmSyncJob.account_ids?.length === 1 ? strmSyncJob.account_ids[0] : undefined)"
                >
                  <Play class="mr-1 h-3 w-3" />
                  从断点继续
                </Button>
              </div>
            </div>

            <div class="h-2 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
              <div
                class="h-full rounded-full transition-all duration-300"
                :class="strmSyncJob.status === 'paused' ? 'bg-amber-500' : 'bg-sky-500'"
                :style="{ width: `${Math.max(2, Math.min(100, strmSyncJob.percent || 0))}%` }"
              />
            </div>

            <div class="grid grid-cols-2 gap-2 sm:grid-cols-4 text-[11px]">
              <div class="rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5">
                <div class="text-[hsl(var(--muted-foreground))]">已扫 / 待扫目录</div>
                <div class="font-semibold tabular-nums">{{ strmSyncJob.scanned_dirs }} / {{ strmSyncJob.pending_dirs }}</div>
              </div>
              <div class="rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5">
                <div class="text-[hsl(var(--muted-foreground))]">已缓存条目</div>
                <div class="font-semibold tabular-nums">{{ strmSyncJob.cached_items }}</div>
              </div>
              <div class="rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5">
                <div class="text-[hsl(var(--muted-foreground))]">速率 / 限流</div>
                <div class="font-semibold tabular-nums">
                  {{ strmSyncJob.current_rps ? `${strmSyncJob.current_rps} req/s` : '自适应' }}
                  <span v-if="strmSyncJob.rate_limited_events > 0" class="text-amber-600 dark:text-amber-300">
                    (退避 {{ strmSyncJob.rate_limited_events }})
                  </span>
                </div>
              </div>
              <div class="rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5">
                <div class="text-[hsl(var(--muted-foreground))]">写入 .strm</div>
                <div class="font-semibold tabular-nums">
                  {{ strmSyncJob.write_total > 0 ? `${strmSyncJob.write_done} / ${strmSyncJob.write_total}` : '扫盘后写入' }}
                </div>
              </div>
            </div>

            <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]" :title="strmSyncJob.current_path || strmSyncJob.message">
              {{ strmSyncJob.message }}
            </div>
          </div>

          <!-- v2.57.1 伴随外挂字幕 / NFO / 海报补全（唯一真相来源：手动同步 + 后台自动入库共用） -->
          <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.16)] overflow-hidden">
            <div class="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5">
              <div class="flex flex-wrap items-center gap-2.5 min-w-0">
                <ToggleSwitch
                  :model-value="Boolean(form.strm_mirror_sidecars)"
                  :disabled="!canWrite || savingSidecarPrefs"
                  @update:model-value="handleToggleSidecarMirror"
                />
                <div class="min-w-0">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span class="font-medium text-[hsl(var(--foreground))]">同步时伴随补全外挂字幕 / NFO / 海报</span>
                    <span
                      class="rounded-full px-2 py-0.5 text-[10.5px] font-medium tabular-nums"
                      :class="
                        form.strm_mirror_sidecars
                          ? 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300'
                          : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                      "
                    >
                      {{ form.strm_mirror_sidecars ? `${sidecarCategorySummary} · 单批 ${sidecarMirrorMaxFiles}` : '未开启' }}
                    </span>
                    <span
                      v-if="sidecarMirrorStatus?.running"
                      class="inline-flex items-center gap-1 rounded-full bg-sky-500/15 px-2 py-0.5 text-[10.5px] font-medium text-sky-700 dark:text-sky-300 tabular-nums"
                    >
                      <RefreshCw class="h-2.5 w-2.5 animate-spin" />
                      阶段 2 镜像中 {{ sidecarProgress ? `${sidecarProgress.percent}%` : '' }}
                    </span>
                  </div>
                  <p class="mt-0.5 text-[10.5px] text-[hsl(var(--muted-foreground))]">
                    .strm 先落盘秒播，随后后台直连限速补全（全量=所选账号全库补漏；增量/后台入库=仅补变动目录）
                  </p>
                </div>
              </div>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted)/0.6)] hover:text-[hsl(var(--foreground))] cursor-pointer shrink-0"
                @click="sidecarControlsOpen = !sidecarControlsOpen"
              >
                <span>{{ sidecarControlsOpen ? '收起细项' : '细项 / 仅补伴随' }}</span>
                <ChevronDown v-if="sidecarControlsOpen" class="h-3.5 w-3.5" />
                <ChevronRight v-else class="h-3.5 w-3.5" />
              </button>
            </div>
            <div
              v-if="sidecarControlsOpen || sidecarMirrorStatus?.running || lastSidecarMirrorResult"
              class="border-t border-[hsl(var(--border)/0.6)] px-3 py-3"
            >
              <StrmSidecarMirrorPanel :show-controls="sidecarControlsOpen" />
            </div>
          </div>

          <!-- 可折叠的高级同步参数（账号 / 间隔 / 并发 / 静态归档 / 全量清孤儿统一收口，默认隐藏） -->
          <div v-if="syncParamsOpen" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3 space-y-3">
            <div class="grid gap-2.5 sm:grid-cols-3">
              <label class="space-y-1">
                <span class="block text-[11px] font-medium text-[hsl(var(--foreground))]">同步账号范围</span>
                <select
                  v-model="strmSyncAccountId"
                  :disabled="!canWrite || strmSyncing"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                >
                  <option value="">全部已配目录账号（未填目录的播放号自动跳过）</option>
                  <option v-for="acc in strmSyncAccounts" :key="acc.id" :value="String(acc.id)">
                    {{ acc.name }} ({{ acc.drive_type }})
                  </option>
                </select>
              </label>
              <label class="space-y-1">
                <span class="block text-[11px] font-medium text-[hsl(var(--foreground))]">单账号请求间隔（秒）</span>
                <Input
                  v-model="strmScanIntervalSec"
                  type="number"
                  min="0.2"
                  max="30"
                  step="0.2"
                  placeholder="留空自动（115 均衡带抖动）"
                  class="h-8 text-xs"
                  :disabled="!canWrite || strmSyncing"
                />
              </label>
              <label class="space-y-1">
                <span class="block text-[11px] font-medium text-[hsl(var(--foreground))]">跨账号并发线程</span>
                <select
                  v-model.number="strmScanConcurrency"
                  :disabled="!canWrite || strmSyncing"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                >
                  <option :value="1">1 线程（最稳）</option>
                  <option :value="2">2 线程（默认）</option>
                  <option :value="3">3 线程</option>
                  <option :value="4">4 线程</option>
                </select>
              </label>
            </div>
            <div class="space-y-1.5 border-t border-[hsl(var(--border)/0.6)] pt-2.5">
              <label class="flex items-center gap-2 cursor-pointer text-[11px] text-[hsl(var(--foreground))]">
                <input v-model="strmSkipStaticIfCached" type="checkbox" class="rounded" :disabled="!canWrite || strmSyncing" />
                增量同步跳过已完成首扫的「静态归档库」（推荐勾选）
              </label>
              <label class="flex items-center gap-2 cursor-pointer text-[11px] text-[hsl(var(--foreground))]">
                <input v-model="strmFullPruneOrphans" type="checkbox" class="rounded" :disabled="!canWrite || strmSyncing" />
                全量同步时清理源端已不存在的旧 .strm（默认不勾；扫盘不完整或有遗漏目录时自动保护禁删）
              </label>
            </div>
          </div>

          <!-- 最近一次同步结果与 v2.53.0 零遗漏完整性核验 -->
          <div v-if="strmSyncResult" class="space-y-2 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.2)] p-3">
            <div class="grid grid-cols-2 gap-2 sm:grid-cols-5">
              <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5">
                <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">候选</div>
                <div class="font-bold tabular-nums">{{ strmSyncResult.candidates ?? 0 }}</div>
              </div>
              <div class="rounded-lg bg-emerald-500/10 px-2.5 py-1.5">
                <div class="text-[10.5px] text-emerald-600 dark:text-emerald-400">新增</div>
                <div class="font-bold text-emerald-600 dark:text-emerald-400 tabular-nums">{{ strmSyncResult.added ?? 0 }}</div>
              </div>
              <div class="rounded-lg bg-sky-500/10 px-2.5 py-1.5">
                <div class="text-[10.5px] text-sky-600 dark:text-sky-400">更新</div>
                <div class="font-bold text-sky-600 dark:text-sky-400 tabular-nums">{{ strmSyncResult.updated ?? 0 }}</div>
              </div>
              <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5">
                <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">未变</div>
                <div class="font-bold tabular-nums">{{ strmSyncResult.unchanged ?? 0 }}</div>
              </div>
              <div class="rounded-lg bg-amber-500/10 px-2.5 py-1.5">
                <div class="text-[10.5px] text-amber-600 dark:text-amber-400">清理孤儿</div>
                <div class="font-bold text-amber-600 dark:text-amber-400 tabular-nums">{{ strmSyncResult.pruned ?? 0 }}</div>
              </div>
            </div>

            <!-- 零遗漏核验条（严格以 syncIntegrityIncomplete 派生，绝不因 failed_dirs===0 伪绿） -->
            <div
              v-if="syncIntegrity || syncIntegrityIncomplete || syncRecoveredDirsCount > 0"
              class="flex flex-wrap items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-[11px]"
              :class="syncIntegrityIncomplete ? 'bg-amber-500/12 text-amber-800 dark:text-amber-200' : 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'"
            >
              <div class="flex flex-wrap items-center gap-1.5">
                <AlertTriangle v-if="syncIntegrityIncomplete" class="h-3.5 w-3.5 shrink-0" />
                <CheckCircle2 v-else class="h-3.5 w-3.5 shrink-0" />
                <span v-if="syncIntegrityIncomplete" class="font-medium">
                  完整性核验未通过（已保护禁删孤儿）：{{ syncIncompleteReasons.join('；') }}
                </span>
                <span v-else class="font-medium">
                  完整性核验通过：0 遗漏
                  <template v-if="syncRecoveredDirsCount > 0">（自动回炉恢复 {{ syncRecoveredDirsCount }} 个瞬时失败目录）</template>
                </span>
              </div>
              <div v-if="syncIntegrityIncomplete" class="flex flex-wrap items-center gap-2">
                <button
                  v-if="syncMissedPaths.length"
                  type="button"
                  class="underline cursor-pointer"
                  @click="missedDirsExpanded = !missedDirsExpanded"
                >
                  {{ missedDirsExpanded ? '收起遗漏目录' : `查看 ${syncMissedPaths.length} 个遗漏目录` }}
                </button>
                <button
                  v-if="syncRefreshErrors.length"
                  type="button"
                  class="underline cursor-pointer"
                  @click="refreshErrorsExpanded = !refreshErrorsExpanded"
                >
                  {{ refreshErrorsExpanded ? '收起刷新异常' : `查看 ${syncRefreshErrors.length} 条刷新明细` }}
                </button>
                <Button
                  v-if="syncFailedDirsCount > 0 || syncRefreshErrors.length > 0 || syncEmptyCacheAccounts.length > 0 || syncMissingCount > 0 || syncSkippedOsErrors > 0"
                  size="sm"
                  variant="outline"
                  class="h-6 px-2 text-[11px]"
                  :disabled="!canWrite || strmSyncing"
                  @click="handleStrmSync('full')"
                >
                  <Play class="mr-1 h-3 w-3" />
                  {{ syncFailedDirsCount > 0 ? '一键补扫遗漏' : '重新全量同步' }}
                </Button>
              </div>
            </div>

            <div
              v-if="missedDirsExpanded && syncMissedPaths.length"
              class="max-h-28 overflow-auto rounded-lg bg-amber-500/8 p-2 font-mono text-[10.5px] text-amber-800 dark:text-amber-200 space-y-0.5"
            >
              <div v-for="mp in syncMissedPaths" :key="mp" class="truncate">{{ mp }}</div>
            </div>

            <div
              v-if="refreshErrorsExpanded && syncRefreshErrors.length"
              class="max-h-32 overflow-auto rounded-lg bg-amber-500/8 p-2 text-[10.5px] text-amber-800 dark:text-amber-200 space-y-1"
            >
              <div v-for="(err, idx) in syncRefreshErrors" :key="`${idx}-${err}`" class="break-all">{{ err }}</div>
            </div>

            <div v-if="strmSyncResult.message" class="text-[11px] text-[hsl(var(--muted-foreground))]">
              {{ strmSyncResult.message }}
            </div>
          </div>

          <div
            v-if="!loading && strmSummary.path_ready_account_count === 0"
            class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
          >
            <span>尚未给网盘账号配置 STRM 扫描路径；配置完成后点击「全量同步」将自动生成 .strm 并激活后台自动联动。</span>
            <Button size="sm" variant="outline" class="h-6 px-2.5 text-[11px] shrink-0" @click="router.push('/drives')">
              前往网盘账号配置
            </Button>
          </div>
        </div>

        <template #footer>
          <div class="flex w-full flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <Button size="sm" :disabled="!canWrite || strmSyncing" @click="handleStrmSync('full')">
                <RefreshCw class="mr-1 h-4 w-4" :class="strmSyncing ? 'animate-spin' : ''" />
                全量同步
              </Button>
              <Button size="sm" variant="outline" :disabled="!canWrite || strmSyncing" @click="handleStrmSync('incremental')">
                <Zap class="mr-1 h-4 w-4" />
                增量同步
              </Button>
            </div>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted)/0.55)] hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click="syncParamsOpen = !syncParamsOpen"
            >
              <SlidersHorizontal class="h-3.5 w-3.5" />
              <span>同步参数</span>
              <span class="rounded-full bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px]">
                {{ strmSyncAccountId ? '单账号' : '全盘' }} · {{ strmScanConcurrency }} 线程
              </span>
              <ChevronDown v-if="syncParamsOpen" class="h-3.5 w-3.5" />
              <ChevronRight v-else class="h-3.5 w-3.5" />
            </button>
          </div>
        </template>
      </SettingCard>
    </div>

    <!-- ③ 轻量 3 格运维工具箱（单开互斥，按需展开，伴随补全已合并进主同步卡） -->
    <div class="space-y-3">
      <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
        <button
          type="button"
          class="group flex items-start gap-3 rounded-2xl border p-3.5 text-left transition cursor-pointer"
          :class="
            activeTool === 'preview'
              ? 'border-[hsl(var(--primary)/0.65)] bg-[hsl(var(--primary)/0.07)] shadow-xs'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:border-[hsl(var(--primary)/0.35)] hover:bg-[hsl(var(--muted)/0.25)]'
          "
          @click="toggleTool('preview')"
        >
          <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-sky-500/12 text-sky-600 dark:text-sky-300">
            <FolderOpen class="h-4 w-4" />
          </span>
          <div class="min-w-0 flex-1">
            <div class="flex items-center justify-between gap-1 text-xs font-semibold text-[hsl(var(--foreground))]">
              <span class="truncate">各网盘目录缓存状态</span>
              <ChevronDown v-if="activeTool === 'preview'" class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))]" />
              <ChevronRight v-else class="h-3.5 w-3.5 shrink-0 opacity-45 group-hover:opacity-90" />
            </div>
            <p class="mt-0.5 line-clamp-1 text-[11px] text-[hsl(var(--muted-foreground))]">
              核对各盘缓存 · 单盘刷新 · 直达 /strm
            </p>
          </div>
        </button>

        <button
          type="button"
          class="group flex items-start gap-3 rounded-2xl border p-3.5 text-left transition cursor-pointer"
          :class="
            activeTool === 'maintenance'
              ? 'border-[hsl(var(--primary)/0.65)] bg-[hsl(var(--primary)/0.07)] shadow-xs'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:border-[hsl(var(--primary)/0.35)] hover:bg-[hsl(var(--muted)/0.25)]'
          "
          @click="toggleTool('maintenance')"
        >
          <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-amber-500/12 text-amber-600 dark:text-amber-300">
            <ShieldAlert class="h-4 w-4" />
          </span>
          <div class="min-w-0 flex-1">
            <div class="flex items-center justify-between gap-1 text-xs font-semibold text-[hsl(var(--foreground))]">
              <span class="truncate">巡检、孤儿与对账</span>
              <ChevronDown v-if="activeTool === 'maintenance'" class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))]" />
              <ChevronRight v-else class="h-3.5 w-3.5 shrink-0 opacity-45 group-hover:opacity-90" />
            </div>
            <p class="mt-0.5 line-clamp-1 text-[11px] text-[hsl(var(--muted-foreground))]">
              死链自愈 · 孤儿回收 · 三方差集对账
            </p>
          </div>
        </button>

        <button
          type="button"
          class="group flex items-start gap-3 rounded-2xl border p-3.5 text-left transition cursor-pointer"
          :class="
            activeTool === 'migrate'
              ? 'border-[hsl(var(--primary)/0.65)] bg-[hsl(var(--primary)/0.07)] shadow-xs'
              : prefixAudit?.mismatch || prefixAudit?.truncated
                ? 'border-amber-500/45 bg-amber-500/[0.04] hover:bg-amber-500/[0.08]'
                : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:border-[hsl(var(--primary)/0.35)] hover:bg-[hsl(var(--muted)/0.25)]'
          "
          @click="toggleTool('migrate')"
        >
          <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-violet-500/12 text-violet-600 dark:text-violet-300">
            <Globe class="h-4 w-4" />
          </span>
          <div class="min-w-0 flex-1">
            <div class="flex items-center justify-between gap-1 text-xs font-semibold text-[hsl(var(--foreground))]">
              <span class="truncate">跨平台迁移 / 换前缀</span>
              <span
                v-if="prefixAudit?.mismatch"
                class="rounded-full bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300 shrink-0"
              >
                前缀不一致
              </span>
              <span
                v-else-if="prefixAudit?.truncated"
                class="rounded-full bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300 shrink-0"
              >
                抽样截断
              </span>
              <ChevronDown v-else-if="activeTool === 'migrate'" class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))]" />
              <ChevronRight v-else class="h-3.5 w-3.5 shrink-0 opacity-45 group-hover:opacity-90" />
            </div>
            <p class="mt-0.5 line-clamp-1 text-[11px] text-[hsl(var(--muted-foreground))]">
              CMS/OpenList 改 STRM 保 NFO · 换 IP
            </p>
          </div>
        </button>
      </div>

      <!-- 当前展开的单工具工作区 -->
      <div
        v-if="activeTool && activeToolMeta"
        ref="toolWorkspaceRef"
        class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-2xs overflow-hidden"
      >
        <div class="flex items-center justify-between gap-3 border-b border-[hsl(var(--border)/0.7)] px-4 py-3">
          <div class="flex min-w-0 items-center gap-2.5">
            <component :is="activeToolMeta.icon" class="h-4 w-4 shrink-0 text-[hsl(var(--primary))]" />
            <div class="min-w-0">
              <div class="text-sm font-semibold text-[hsl(var(--foreground))]">{{ activeToolMeta.title }}</div>
              <p class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ activeToolMeta.subtitle }}</p>
            </div>
          </div>
          <button
            type="button"
            class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            title="收起工具"
            @click="activeTool = null"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <!-- 工具 1：目录预览与缓存 -->
        <div v-if="activeTool === 'preview'" class="p-3 sm:p-4">
          <StrmDirectoryPreviewCard
            :key="previewRenderKey"
            @jump-sync="scrollToSync"
            @jump-config="openControlCard()"
          />
        </div>

        <!-- 工具 2：巡检、孤儿回收与三方对账 -->
        <div v-else-if="activeTool === 'maintenance'" class="p-4 space-y-3 text-xs">
          <div class="flex flex-wrap items-center gap-2">
            <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="!canWrite || healthChecking" @click="handleStrmHealthCheck(false)">
              <RefreshCw class="mr-1 h-3 w-3" :class="healthChecking ? 'animate-spin' : ''" />
              {{ healthChecking ? '巡检中...' : '扫描死链' }}
            </Button>
            <Button size="sm" class="h-7 px-2.5 text-xs" :disabled="!canWrite || healthChecking" @click="handleStrmHealthCheck(true)">
              一键自愈
            </Button>
            <span class="mx-0.5 hidden h-4 w-px bg-[hsl(var(--border))] sm:inline-block" />
            <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="!canWrite || reconcilingOrphans" @click="handleStrmReconcile(true)">
              <Eye class="mr-1 h-3 w-3" />
              {{ reconcilingOrphans ? '对账中...' : '预览孤儿' }}
            </Button>
            <Button size="sm" variant="destructive" class="h-7 px-2.5 text-xs" :disabled="!canWrite || reconcilingOrphans" @click="handleStrmReconcile(false)">
              <Trash2 class="mr-1 h-3 w-3" />
              移入 .trash/
            </Button>
            <span class="mx-0.5 hidden h-4 w-px bg-[hsl(var(--border))] sm:inline-block" />
            <Button
              size="sm"
              :variant="reconcileEmbeddedOpen ? 'secondary' : 'outline'"
              class="h-7 px-2.5 text-xs"
              @click="reconcileEmbeddedOpen = !reconcileEmbeddedOpen"
            >
              <GitCompareArrows class="mr-1 h-3 w-3" />
              {{ reconcileEmbeddedOpen ? '收起三方对账' : '展开三方对账' }}
            </Button>
          </div>

          <div v-if="strmHealthResult" class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-3 space-y-1.5">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-medium">死链巡检</span>
                <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] tabular-nums">检查 {{ strmHealthResult.checked }}</span>
                <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10.5px] text-emerald-600 dark:text-emerald-400 tabular-nums">健康 {{ strmHealthResult.healthy }}</span>
                <span
                  class="rounded-full px-2 py-0.5 text-[10.5px] tabular-nums"
                  :class="strmHealthResult.broken > 0 ? 'bg-rose-500/15 text-rose-600 dark:text-rose-400' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                >
                  异常 {{ strmHealthResult.broken }}
                </span>
                <span class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ strmHealthResult.message }}</span>
              </div>
              <button type="button" class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer" @click="strmHealthResult = null">
                收起
              </button>
            </div>
            <div v-if="strmHealthResult.broken_items.length" class="max-h-32 overflow-auto rounded-lg border border-rose-500/30 bg-rose-500/5 px-2.5 py-1.5 space-y-1">
              <div v-for="bi in strmHealthResult.broken_items" :key="bi.rel_path" class="flex justify-between gap-2 text-[11px]">
                <span class="truncate font-mono">{{ bi.rel_path }}</span>
                <span class="shrink-0 text-rose-500">{{ bi.reason }}</span>
              </div>
            </div>
          </div>

          <div v-if="strmReconcileResult" class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-3 space-y-1.5">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-medium">孤儿对账</span>
                <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] tabular-nums">应有 {{ strmReconcileResult.expected_count }}</span>
                <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] tabular-nums">磁盘 {{ strmReconcileResult.disk_count }}</span>
                <span class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10.5px] text-amber-600 dark:text-amber-400 tabular-nums">孤儿 {{ strmReconcileResult.orphan_count }}</span>
                <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10.5px] text-emerald-600 dark:text-emerald-400 tabular-nums">已移入 {{ strmReconcileResult.trashed_count }}</span>
                <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  {{ strmReconcileResult.message }}
                  <span v-if="strmReconcileResult.trash_dir" class="font-mono">（{{ strmReconcileResult.trash_dir }}）</span>
                </span>
              </div>
              <button type="button" class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer" @click="strmReconcileResult = null">
                收起
              </button>
            </div>
            <div v-if="strmReconcileResult.orphans.length" class="max-h-32 overflow-auto rounded-lg border border-amber-500/30 bg-amber-500/5 px-2.5 py-1.5 space-y-1">
              <div v-for="op in strmReconcileResult.orphans" :key="op" class="truncate font-mono text-[11px] text-amber-800 dark:text-amber-200">
                {{ op }}
              </div>
            </div>
          </div>

          <div v-if="reconcileEmbeddedOpen" class="border-t border-[hsl(var(--border)/0.7)] pt-3">
            <ThreeWayReconcileCard embedded />
          </div>
        </div>

        <!-- 工具 4：跨平台迁移与前缀替换 -->
        <div v-else-if="activeTool === 'migrate'" class="p-4">
          <StrmPlatformMigrateCard
            :can-write="canWrite"
            :default-strm-root-dir="form.strm_root_dir || '/strm'"
            :accounts="strmSyncAccounts"
            :prefix-mismatch="Boolean(prefixAudit?.mismatch)"
            @migrated="loadPrefixAudit()"
          >
            <template #prefix-rewrite>
              <div class="space-y-3 text-xs">
                <div
                  v-if="prefixAudit?.mismatch"
                  class="rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-amber-700 dark:text-amber-300"
                >
                  检测到磁盘上有 .strm 文件的播放地址前缀与当前配置的「{{ prefixAudit.configured_prefix }}」不一致，建议按下方步骤一键迁移。
                </div>
                <div
                  v-if="prefixAudit?.truncated"
                  class="rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-amber-700 dark:text-amber-300"
                >
                  本次快速审计因文件量较大已提前抽样截断（最多 8 秒或 20,000 个文件），当前仅统计前 {{ prefixAudit.total_files }} 个 .strm，可能尚未发现全部历史前缀；建议点击下方「全量后台审计」获取 PB 级完整分布。
                </div>
                <div
                  v-if="fullPrefixAuditRunning && fullPrefixAuditJob"
                  class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-500/35 bg-sky-500/10 px-3 py-2 text-sky-700 dark:text-sky-300"
                >
                  <span class="inline-flex items-center gap-1.5 font-medium">
                    <RefreshCw class="h-3.5 w-3.5 animate-spin" />
                    {{ fullPrefixAuditJob.message || `后台全量审计中（已扫 ${fullPrefixAuditJob.done || 0} 个 .strm）...` }}
                  </span>
                  <Button
                    size="sm"
                    variant="outline"
                    class="h-7 px-2.5 text-[11px]"
                    :disabled="fullPrefixAuditCancelling"
                    @click="handleCancelFullPrefixAudit"
                  >
                    {{ fullPrefixAuditCancelling ? '取消中...' : '取消全量审计' }}
                  </Button>
                </div>
                <div v-if="prefixAudit" class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-3 space-y-1.5">
                  <div class="flex flex-wrap items-center justify-between gap-2 font-medium">
                    <span>
                      步骤 1 · 磁盘现有 .strm 分布（共 <strong>{{ prefixAudit.total_files }}</strong> 个，目录 <code>{{ prefixAudit.root_dir }}</code>）
                    </span>
                    <span
                      v-if="prefixAudit.full_scan && !prefixAudit.truncated"
                      class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-300"
                    >
                      全量精确统计
                    </span>
                    <span
                      v-else-if="prefixAudit.truncated"
                      class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300"
                    >
                      抽样结果（未全扫）
                    </span>
                  </div>
                  <div v-if="!prefixAudit.entries.length" class="text-[hsl(var(--muted-foreground))]">当前目录下暂未发现 .strm 文件</div>
                  <div v-for="ent in prefixAudit.entries" :key="ent.base" class="flex items-center justify-between gap-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                    <span>{{ ent.base }} — {{ ent.count }} 个</span>
                    <button type="button" class="text-[hsl(var(--primary))] hover:underline cursor-pointer" @click="rewriteForm.old_prefix = ent.base">填入旧前缀</button>
                  </div>
                </div>

                <div class="grid gap-3 sm:grid-cols-2">
                  <label class="block">
                    <span class="mb-1 block font-medium text-[hsl(var(--foreground))]">旧前缀（可选，留空匹配所有 .strm）</span>
                    <Input v-model="rewriteForm.old_prefix" placeholder="例如：http://192.168.1.100:5115" :disabled="!canWrite" />
                  </label>
                  <label class="block">
                    <span class="mb-1 block font-medium text-[hsl(var(--foreground))]">新前缀（必填，仅含协议 + 域名/IP + 端口）</span>
                    <Input v-model="rewriteForm.new_prefix" placeholder="例如：http://192.168.1.200:5115 或 https://vod.example.com" :disabled="!canWrite" />
                    <p v-if="newPrefixValidation.error" class="mt-1 text-[11px] text-rose-500">{{ newPrefixValidation.error }}</p>
                    <p v-else-if="newPrefixValidation.warning" class="mt-1 text-[11px] text-amber-600 dark:text-amber-300">{{ newPrefixValidation.warning }}</p>
                  </label>
                </div>
                <div class="flex flex-wrap gap-4">
                  <label class="inline-flex items-center gap-2 cursor-pointer">
                    <input v-model="rewriteForm.backup" type="checkbox" class="rounded" :disabled="!canWrite" />
                    迁移前自动打包 ZIP 备份
                  </label>
                  <label class="inline-flex items-center gap-2 cursor-pointer">
                    <input v-model="rewriteForm.apply_to_config" type="checkbox" class="rounded" :disabled="!canWrite" />
                    同步更新系统 STRM 前缀配置
                  </label>
                </div>

                <div v-if="rewriteResult" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-2">
                  <div class="font-medium">{{ rewriteResult.message }}</div>
                  <div v-if="rewriteResult.backup_path" class="font-mono text-[11px] text-emerald-500">
                    备份文件：{{ rewriteResult.backup_path }}
                  </div>
                  <div v-if="rewriteResult.samples.length" class="space-y-1 font-mono text-[11px]">
                    <div v-for="sp in rewriteResult.samples" :key="sp.path" class="rounded bg-[hsl(var(--background)/0.6)] p-2">
                      <div class="truncate text-[hsl(var(--muted-foreground))]">{{ sp.path }}</div>
                      <div class="truncate text-rose-400">- {{ sp.before }}</div>
                      <div class="truncate text-emerald-500">+ {{ sp.after }}</div>
                    </div>
                  </div>
                </div>
                <div v-if="strmHealthResult" class="rounded-xl border border-emerald-500/25 bg-emerald-500/5 px-3 py-2 text-[11px] text-emerald-700 dark:text-emerald-300">
                  迁移后自动巡检：检查 {{ strmHealthResult.checked }} / 健康 {{ strmHealthResult.healthy }} / 异常 {{ strmHealthResult.broken }}
                </div>

                <div class="flex flex-wrap items-center gap-2 border-t border-[hsl(var(--border)/0.6)] pt-3">
                  <Button size="sm" variant="outline" :disabled="!canWrite || rewriteLoading || Boolean(newPrefixValidation.error)" @click="handleRewritePrefix(true)">
                    步骤 2 · 预览变更
                  </Button>
                  <Button size="sm" :disabled="!canWrite || rewriteLoading || Boolean(newPrefixValidation.error)" @click="handleRewritePrefix(false)">
                    步骤 3 · 执行迁移并巡检
                  </Button>
                  <Button v-if="lastMigrationSnapshot && canWrite" size="sm" variant="outline" :disabled="rewriteLoading" @click="handleRollbackMigration">
                    一键回滚至 {{ lastMigrationSnapshot.from }}
                  </Button>
                  <Button size="sm" variant="ghost" @click="loadPrefixAudit">
                    <RefreshCw class="mr-1 h-3.5 w-3.5" />
                    重新扫描分布
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    :disabled="fullPrefixAuditRunning"
                    @click="handleStartFullPrefixAudit"
                  >
                    <RefreshCw class="mr-1 h-3.5 w-3.5" :class="fullPrefixAuditRunning ? 'animate-spin' : ''" />
                    {{ fullPrefixAuditRunning ? '全量审计中...' : '全量后台审计' }}
                  </Button>
                </div>
              </div>
            </template>
          </StrmPlatformMigrateCard>
        </div>
      </div>
    </div>
  </div>
</template>
