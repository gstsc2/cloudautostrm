<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import SettingsSubRail, { type SettingsSubRailItem } from '../SettingsSubRail.vue'
import { Save, Eye, FolderOpen, FolderOutput, Play, Pause, RefreshCw, Zap, Globe, FileCode2, Trash2, BookOpen, History, ShieldAlert, GitCompareArrows, AlertTriangle, ChevronDown, ChevronRight, SlidersHorizontal } from 'lucide-vue-next'
import ThreeWayReconcileCard from '../ThreeWayReconcileCard.vue'
import StrmDirectoryPreviewCard from '../StrmDirectoryPreviewCard.vue'
import { useDl302Context } from './useDl302State'

const {
  router,
  canWrite,
  activeTab,
  strmSubTab,
  activeStrmGroup,
  selectStrmSubTab,
  selectStrmGroup,
  sessionsLoading,
  playbackSessions,
  sessionsOnlyErrors,
  loadPlaybackSessions,
  healthChecking,
  strmHealthResult,
  handleStrmHealthCheck,
  reconcilingOrphans,
  strmReconcileResult,
  handleStrmReconcile,
  loading,
  form,
  strmSummary,
  savingStrm,
  generatingStrm,
  mirroringSidecars,
  sidecarMirrorAccountId,
  sidecarMirrorMaxFiles,
  sidecarMirrorStatus,
  lastSidecarMirrorResult,
  clearSidecarMirrorResult,
  enabledEmbyTargetCount,
  saveStrm,
  quickEnableStrm,
  handleMirrorSidecars,
  handleGenerateStrm,
  prefixAudit,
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
  strmCheckpoints,
  strmRunningScans,
  pausingAccountIds,
  strmSyncAccounts,
  strmPausing,
  globalSyncState,
  handleStrmSync,
  handlePauseStrmSync,
  handlePauseAccountScan,
  formatTime,
  formatBytes,
} = useDl302Context()

const strmRailItems = computed<SettingsSubRailItem[]>(() => [
  {
    key: 'ops_group',
    label: '同步与巡检',
    description: '同页直达：同步、目录预览与维护对账',
    icon: RefreshCw,
  },
  {
    key: 'config_group',
    label: 'STRM 开关与配置',
    description: '根目录、播放前缀与生成模式',
    icon: FileCode2,
    badge: !loading.value && !strmSummary.enabled
      ? '未开启'
      : prefixAudit.value?.mismatch
        ? '待迁移'
        : undefined,
    dot: !loading.value && (!strmSummary.enabled || prefixAudit.value?.mismatch) ? 'warn' : 'ok',
  },
])

// v2.49.1 / v2.51.0 方案 A：单页三层工作台：顶部主同步卡（含高级扫盘+伴随字幕折叠条）→ 紧贴目录预览与缓存对照 → 底部死链/孤儿维护与三方对账
const advancedSyncParamsOpen = ref(false)
const sidecarDrawerOpen = ref(false)
const sidecarErrorsOpen = ref(false)
const previewCardOpen = ref(strmSubTab.value === 'preview')
const reconcileCardOpen = ref(strmSubTab.value === 'reconcile')
const previewSectionRef = ref<HTMLElement | null>(null)
const reconcileSectionRef = ref<HTMLElement | null>(null)
const healthSectionRef = ref<HTMLElement | null>(null)

watch(
  () => [Boolean(sidecarMirrorStatus.value?.running), Boolean(lastSidecarMirrorResult.value)] as const,
  ([running, hasResult]) => {
    if (running || hasResult) sidecarDrawerOpen.value = true
  },
  { immediate: true },
)

function openAndScrollTo(target: 'preview' | 'reconcile' | 'health') {
  if (target === 'preview') previewCardOpen.value = true
  if (target === 'reconcile') reconcileCardOpen.value = true
  void nextTick(() => {
    const el =
      target === 'preview'
        ? previewSectionRef.value
        : target === 'reconcile'
          ? reconcileSectionRef.value
          : healthSectionRef.value
    el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}

watch(
  () => strmSubTab.value,
  (sub) => {
    if (sub === 'preview') openAndScrollTo('preview')
    else if (sub === 'reconcile') openAndScrollTo('reconcile')
    else if (sub === 'health') openAndScrollTo('health')
  },
)
</script>

<template>
  <!-- ================= STRM 运维（F-057b 首屏整合卡片） ================= -->
  <div v-show="activeTab === 'strm'" class="space-y-5">
    <!-- metrics -->
    <div class="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <button
        type="button"
        class="glass-tile text-left transition hover:border-[hsl(var(--primary)/0.5)] cursor-pointer"
        :class="!strmSummary.enabled ? 'border-amber-500/40 bg-amber-500/[0.06]' : ''"
        title="点击直达「STRM 开关与配置」"
        @click="selectStrmSubTab('config')"
      >
        <div class="glass-tile__top">
          <span class="glass-tile__emoji">📡</span>
          <span class="glass-tile__label">生成状态</span>
        </div>
        <div class="glass-tile__value flex items-baseline gap-1.5" :class="strmSummary.enabled ? 'text-green-600 dark:text-green-400' : 'text-amber-600 dark:text-amber-400'">
          <span>{{ strmSummary.enabled ? '开启' : '未开启' }}</span>
          <span v-if="!strmSummary.enabled" class="text-[11px] font-normal opacity-80">点此配置</span>
        </div>
      </button>
      <div class="glass-tile">
        <div class="glass-tile__top">
          <span class="glass-tile__emoji">⚙️</span>
          <span class="glass-tile__label">生成模式</span>
        </div>
        <div class="glass-tile__value">{{ strmSummary.mode === 'independent' ? '独立' : '自动' }}</div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top">
          <span class="glass-tile__emoji">🔗</span>
          <span class="glass-tile__label">可参与账号</span>
        </div>
        <div class="glass-tile__value">{{ strmSummary.path_ready_account_count }} <span class="text-sm font-normal text-[hsl(var(--muted-foreground))]">/ {{ strmSummary.source_account_count }}</span></div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top">
          <span class="glass-tile__emoji">📄</span>
          <span class="glass-tile__label">已生成文件</span>
        </div>
        <div class="glass-tile__value">{{ strmSummary.generated_file_count }}</div>
      </div>
    </div>

    <!-- v2.41.5: 全局 STRM 必选总开关未开启醒目引导横幅 -->
    <div
      v-if="!loading && !strmSummary.enabled"
      class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs text-amber-800 dark:text-amber-200"
    >
      <div class="flex items-start gap-2.5 min-w-0">
        <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <div class="space-y-0.5">
          <div class="font-semibold">
            全局 STRM 生成总开关尚未开启（必选项），当前不会自动生成 .strm 文件
          </div>
          <p class="opacity-90">
            仅配置网盘媒体目录还不够，需开启下方「开启生成 STRM」开关，系统才会自动生成供 Emby / Jellyfin 刮削播放的 .strm 文件。
          </p>
        </div>
      </div>
      <div class="flex shrink-0 items-center gap-2">
        <Button v-if="canWrite" size="sm" :disabled="savingStrm" @click="quickEnableStrm">
          <Zap class="mr-1 h-3.5 w-3.5" />
          {{ savingStrm ? '开启中...' : '一键开启 STRM' }}
        </Button>
        <Button v-if="activeStrmGroup !== 'config_group'" size="sm" variant="outline" @click="selectStrmSubTab('config')">
          查看开关与配置
        </Button>
      </div>
    </div>

    <!-- 缺网页 Cookie 跳过提示 -->
    <div
      v-if="strmSummary.cookie_missing_accounts.length"
      class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-xs text-amber-700 dark:text-amber-300"
    >
      <div class="space-y-0.5">
        <div class="font-semibold">
          已自动跳过 {{ strmSummary.cookie_missing_accounts.length }} 个缺少网页 Cookie 的账号（避免生成无法播放的 .strm）
        </div>
        <p class="opacity-90">
          涉及账号：{{ strmSummary.cookie_missing_accounts.map((a) => a.name).join('、') }}。夸克现已支持网页扫码自动获取 Cookie。
        </p>
      </div>
      <Button size="sm" variant="outline" @click="router.push('/drives')">前往网盘账号</Button>
    </div>

    <!-- STRM 运维二级轻竖栏：同步与巡检 | STRM 开关与配置 -->
    <SettingsSubRail
      :items="strmRailItems"
      :model-value="activeStrmGroup"
      :top-divider="true"
      aria-label="STRM 运维导航"
      @update:model-value="selectStrmGroup($event as 'ops_group' | 'config_group')"
    >
      <div class="space-y-4">
        <!-- v2.51.0 方案 A：主同步卡（含高级参数+伴随字幕抽屉）→ 紧贴目录预览与缓存对照 → 底部死链/孤儿回收与三方对账 -->

    <!-- 第一层（常驻主工作区）：全量 / 增量同步 -->
    <SettingCard
      v-show="activeStrmGroup === 'ops_group'"
      title="STRM 全量 / 增量同步（后台异步 · 断点续扫）"
      description="首次大库建库用「全量同步」（后台运行不超时，支持手动安全暂停保留断点）；日常新增用「增量同步」（默认跳过已扫完的静态归档库）"
      :icon="RefreshCw"
    >
      <div class="space-y-3 text-xs">
        <div class="flex flex-wrap items-center gap-3 text-[hsl(var(--muted-foreground))]">
          <span>上次全量：{{ globalSyncState?.last_full_at ? formatTime(globalSyncState.last_full_at) : '尚未执行' }}</span>
          <span>｜</span>
          <span>上次增量：{{ globalSyncState?.last_incremental_at ? formatTime(globalSyncState.last_incremental_at) : '尚未执行' }}</span>
        </div>

        <!-- 后台实时扫盘进度面板（开机自动续扫 / 网盘缓存重建等非手动同步作业触发的活跃扫盘） -->
        <div
          v-if="strmRunningScans.length > 0 && !strmSyncing"
          class="rounded-xl border border-sky-500/35 bg-sky-500/8 p-3 space-y-2"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2 font-medium text-sky-700 dark:text-sky-300">
              <RefreshCw class="h-3.5 w-3.5 animate-spin" />
              <span>{{ strmRunningScans.length }} 个网盘正在后台持续扫盘（实时自动续扫中，无需重复点击继续）</span>
            </div>
          </div>
          <div class="space-y-1.5">
            <div
              v-for="rs in strmRunningScans"
              :key="`running-${rs.account_id}-${rs.base_path}`"
              class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[hsl(var(--background)/0.75)] px-2.5 py-1.5"
            >
              <div class="min-w-0 flex-1 space-y-0.5 text-[11px] text-[hsl(var(--foreground))]">
                <div>
                  <span class="font-semibold">{{ rs.account_name }}</span>
                  <span class="mx-1 text-[hsl(var(--muted-foreground))]">({{ rs.base_path }})</span>
                  <span class="tabular-nums">
                    已扫 {{ rs.scanned_dirs }} 目录 · 队列剩 {{ rs.pending_dirs }} 目录 · 已缓存 {{ rs.cached_items }} 项
                  </span>
                </div>
                <div v-if="rs.current_path" class="truncate text-[10px] text-[hsl(var(--muted-foreground))]" :title="rs.current_path">
                  当前扫描：{{ rs.current_path }}
                </div>
              </div>
              <Button
                size="sm"
                variant="outline"
                class="h-6 px-2 text-[11px] border-amber-500/40 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
                :disabled="!canWrite || Boolean(pausingAccountIds[rs.account_id])"
                @click="handlePauseAccountScan(rs.account_id)"
              >
                <Pause class="mr-1 h-3 w-3" />
                {{ pausingAccountIds[rs.account_id] ? '暂停中...' : '安全暂停' }}
              </Button>
            </div>
          </div>
        </div>

        <!-- 已暂停/中断的可续扫断点提示横幅（仅展示已停止且可续扫的断点，绝不误报运行中扫盘） -->
        <div
          v-if="strmCheckpoints.length > 0 && !strmSyncing"
          class="rounded-xl border border-amber-500/35 bg-amber-500/8 p-3 space-y-2"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="font-medium text-amber-700 dark:text-amber-300">
              检测到 {{ strmCheckpoints.length }} 个网盘存在已暂停/中断的扫盘断点（可从中断处直接续扫）
            </div>
          </div>
          <div class="space-y-1.5">
            <div
              v-for="cp in strmCheckpoints"
              :key="`${cp.account_id}-${cp.base_path}`"
              class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5"
            >
              <div class="min-w-0 flex-1 space-y-0.5 text-[11px] text-[hsl(var(--foreground))]">
                <div>
                  <span class="font-semibold">{{ cp.account_name }}</span>
                  <span class="mx-1 text-[hsl(var(--muted-foreground))]">({{ cp.base_path }})</span>
                  <span class="tabular-nums">已扫 {{ cp.scanned_dirs }} 目录 · 待续扫 {{ cp.pending_dirs }} 目录 · 已缓存 {{ cp.cached_items }} 项</span>
                </div>
                <div v-if="cp.last_error" class="truncate text-[10px] text-amber-700 dark:text-amber-300" :title="cp.last_error">
                  上次中断原因：{{ cp.last_error }}
                </div>
              </div>
              <Button size="sm" variant="outline" class="h-6 px-2 text-[11px]" :disabled="!canWrite || strmSyncing" @click="handleStrmSync('full', cp.account_id)">
                <Play class="mr-1 h-3 w-3" />
                从断点继续
              </Button>
            </div>
          </div>
        </div>

        <!-- 实时可视化进度面板 -->
        <div
          v-if="strmSyncJob && (strmSyncJob.status === 'running' || strmSyncJob.status === 'paused')"
          class="rounded-xl border p-3.5 space-y-2.5"
          :class="strmSyncJob.status === 'paused' ? 'border-amber-500/35 bg-amber-500/6' : 'border-sky-500/35 bg-sky-500/6'"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <span
                class="inline-flex items-center rounded-full px-2 py-0.5 text-[10px] font-semibold"
                :class="
                  strmSyncJob.status === 'paused'
                    ? 'bg-amber-500/20 text-amber-700 dark:text-amber-300'
                    : 'bg-sky-500/20 text-sky-700 dark:text-sky-300'
                "
              >
                {{
                  strmSyncJob.status === 'paused'
                    ? '已安全暂停（断点已保留）'
                    : strmSyncJob.stage === 'write_files'
                      ? '正在写入 .strm'
                      : '后台扫盘建缓存中'
                }}
              </span>
              <span
                v-if="strmSyncJob.resumed_from_checkpoint"
                class="inline-flex items-center rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
              >
                已命中断点续扫
              </span>
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
                已耗时 {{ Math.round(strmSyncJob.elapsed_sec || 0) }}s
              </span>
            </div>
            <div class="flex items-center gap-2">
              <span class="font-mono text-xs font-semibold text-[hsl(var(--foreground))]">
                {{ Math.max(0, Math.min(100, strmSyncJob.percent || 0)) }}%
              </span>
              <Button
                v-if="strmSyncJob.status === 'running'"
                size="sm"
                variant="outline"
                class="h-7 px-2.5 text-xs border-amber-500/40 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
                :disabled="strmPausing || strmSyncJob.pause_requested"
                @click="handlePauseStrmSync"
              >
                <Pause class="mr-1 h-3 w-3" />
                {{ strmPausing || strmSyncJob.pause_requested ? '正在存断点...' : '安全暂停（保留断点）' }}
              </Button>
              <Button
                v-else-if="strmSyncJob.status === 'paused'"
                size="sm"
                class="h-7 px-2.5 text-xs"
                :disabled="!canWrite || strmSyncing"
                @click="handleStrmSync(strmSyncJob.mode, strmSyncJob.account_ids?.length === 1 ? strmSyncJob.account_ids[0] : undefined)"
              >
                <Play class="mr-1 h-3 w-3" />
                从断点继续
              </Button>
            </div>
          </div>

          <!-- 进度条轨道 -->
          <div class="h-2 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
            <div
              class="h-full rounded-full transition-all duration-300"
              :class="strmSyncJob.status === 'paused' ? 'bg-amber-500' : 'bg-sky-500'"
              :style="{ width: `${Math.max(2, Math.min(100, strmSyncJob.percent || 0))}%` }"
            />
          </div>

          <div class="grid grid-cols-2 gap-2 sm:grid-cols-4 text-[11px]">
            <div class="rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5">
              <div class="text-[hsl(var(--muted-foreground))]">已扫目录 / 队列剩余</div>
              <div class="font-semibold tabular-nums">{{ strmSyncJob.scanned_dirs }} / {{ strmSyncJob.pending_dirs }}</div>
            </div>
            <div class="rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5">
              <div class="text-[hsl(var(--muted-foreground))]">已缓存条目</div>
              <div class="font-semibold tabular-nums">{{ strmSyncJob.cached_items }}</div>
            </div>
            <div class="rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5">
              <div class="text-[hsl(var(--muted-foreground))]">扫盘速率 / 限流次数</div>
              <div class="font-semibold tabular-nums">
                {{ strmSyncJob.current_rps ? `${strmSyncJob.current_rps} req/s` : '自适应' }}
                <span v-if="strmSyncJob.rate_limited_events > 0" class="text-amber-600 dark:text-amber-300">
                  (退避 {{ strmSyncJob.rate_limited_events }})
                </span>
              </div>
            </div>
            <div class="rounded-lg bg-[hsl(var(--background)/0.65)] px-2.5 py-1.5">
              <div class="text-[hsl(var(--muted-foreground))]">写入 .strm 进度</div>
              <div class="font-semibold tabular-nums">
                {{ strmSyncJob.write_total > 0 ? `${strmSyncJob.write_done} / ${strmSyncJob.write_total}` : '待扫盘后写入' }}
              </div>
            </div>
          </div>

          <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]" :title="strmSyncJob.current_path || strmSyncJob.message">
            {{ strmSyncJob.message }}
          </div>
        </div>

        <!-- 扫盘范围、节奏间隔与跨账号并发配置（默认折叠收紧首屏，按需展开调优） -->
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] overflow-hidden">
          <button
            type="button"
            class="flex w-full items-center justify-between gap-2 px-3 py-2 text-left transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
            @click="advancedSyncParamsOpen = !advancedSyncParamsOpen"
          >
            <span class="inline-flex items-center gap-1.5 text-[11px] font-medium text-[hsl(var(--foreground))]">
              <SlidersHorizontal class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
              高级扫盘参数（账号范围 / 请求间隔 / 并发）
              <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] font-normal text-[hsl(var(--muted-foreground))]">
                {{ strmSyncAccountId ? '指定单账号' : '全部启用账号' }} · {{ strmScanIntervalSec ? `${strmScanIntervalSec}s` : '各盘自动最优' }} · {{ strmScanConcurrency }} 线程
              </span>
            </span>
            <ChevronDown v-if="advancedSyncParamsOpen" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            <ChevronRight v-else class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
          </button>
          <div v-if="advancedSyncParamsOpen" class="grid gap-2.5 border-t border-[hsl(var(--border)/0.7)] p-3 sm:grid-cols-3">
            <label class="space-y-1">
              <span class="block text-[11px] font-medium text-[hsl(var(--foreground))]">同步账号范围</span>
              <select
                v-model="strmSyncAccountId"
                :disabled="!canWrite || strmSyncing"
                class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
              >
                <option value="">全部启用网盘账号</option>
                <option v-for="acc in strmSyncAccounts" :key="acc.id" :value="String(acc.id)">
                  {{ acc.name }} ({{ acc.drive_type }})
                </option>
              </select>
            </label>
            <label class="space-y-1">
              <span class="block text-[11px] font-medium text-[hsl(var(--foreground))]">单账号请求间隔（秒，防风控）</span>
              <Input
                v-model="strmScanIntervalSec"
                type="number"
                min="0.2"
                max="30"
                step="0.2"
                placeholder="留空按网盘默认（115 为 2.0s）"
                class="h-8 text-xs"
                :disabled="!canWrite || strmSyncing"
              />
            </label>
            <label class="space-y-1">
              <span class="block text-[11px] font-medium text-[hsl(var(--foreground))]">跨账号并发线程数（1~4）</span>
              <select
                v-model.number="strmScanConcurrency"
                :disabled="!canWrite || strmSyncing"
                class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
              >
                <option :value="1">1 线程（逐账号串行，最稳）</option>
                <option :value="2">2 线程（默认，双盘并行）</option>
                <option :value="3">3 线程（多网盘同时扫）</option>
                <option :value="4">4 线程（上限）</option>
              </select>
            </label>
            <p class="sm:col-span-3 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              防风控说明：单账号内部严格串行扫描（115 不建议并发，建议间隔 ≥ 1.5~2.0s，遇限流自动降速并每 20 目录保存断点）；跨账号并发仅在同时同步多个不同网盘时生效。
            </p>
          </div>
        </div>

        <!-- v2.51.0：伴随外挂字幕 / NFO / 海报补全（收纳进主同步卡折叠条，随需展开不占首屏） -->
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] overflow-hidden">
          <button
            type="button"
            class="flex w-full items-center justify-between gap-2 px-3 py-2 text-left transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
            @click="sidecarDrawerOpen = !sidecarDrawerOpen"
          >
            <span class="inline-flex flex-wrap items-center gap-1.5 text-[11px] font-medium text-[hsl(var(--foreground))]">
              <FileCode2 class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
              伴随外挂字幕 / NFO / 海报补全（限速 · 后台异步）
              <span
                v-if="sidecarMirrorStatus?.running || mirroringSidecars"
                class="inline-flex items-center gap-1 rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] font-medium text-sky-700 dark:text-sky-300"
              >
                <RefreshCw class="h-2.5 w-2.5 animate-spin" />
                镜像中…
              </span>
              <span
                v-else
                class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] font-normal text-[hsl(var(--muted-foreground))]"
              >
                同步后自动镜像：{{ form.strm_mirror_sidecars ? '已开' : '未开' }} · 单批 {{ sidecarMirrorMaxFiles }}
              </span>
            </span>
            <ChevronDown v-if="sidecarDrawerOpen" class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
            <ChevronRight v-else class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
          </button>

          <div v-if="sidecarDrawerOpen" class="space-y-3 border-t border-[hsl(var(--border)/0.7)] p-3 text-xs">
            <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              从网盘目录缓存中挑选同目录 <code>.ass/.srt/.vtt/.sup</code> 字幕、<code>.nfo</code> 与 <code>poster/fanart</code> 海报镜像到本地 <code>.strm</code> 旁，已有同名同大小自动跳过。
            </p>
            <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              <label class="block">
                <span class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">目标账号范围</span>
                <select
                  v-model="sidecarMirrorAccountId"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                  :disabled="!canWrite || mirroringSidecars"
                >
                  <option value="">全部启用网盘账号</option>
                  <option v-for="acc in strmSyncAccounts" :key="acc.id" :value="acc.id">
                    {{ acc.name }}（{{ acc.drive_type }}）
                  </option>
                </select>
              </label>
              <label class="block">
                <span class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单批最多镜像文件数（10–2000）</span>
                <Input
                  v-model.number="sidecarMirrorMaxFiles"
                  type="number"
                  min="10"
                  max="2000"
                  step="50"
                  class="h-8 text-xs"
                  :disabled="!canWrite || mirroringSidecars"
                />
              </label>
            </div>

            <div class="flex flex-wrap items-center gap-2">
              <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="!canWrite || mirroringSidecars" @click="handleMirrorSidecars(true)">
                <Eye class="mr-1 h-3.5 w-3.5" />
                {{ mirroringSidecars ? '预演中...' : 'Dry-Run 预演' }}
              </Button>
              <Button size="sm" class="h-7 px-2.5 text-xs" :disabled="!canWrite || mirroringSidecars" @click="handleMirrorSidecars(false)">
                <RefreshCw class="mr-1 h-3.5 w-3.5" :class="mirroringSidecars ? 'animate-spin' : ''" />
                {{ mirroringSidecars ? '后台镜像中...' : '立即异步镜像字幕/NFO' }}
              </Button>
            </div>

            <div
              v-if="sidecarMirrorStatus?.running"
              class="flex items-center gap-2 rounded-xl border border-sky-500/35 bg-sky-500/10 px-3 py-2 text-sky-700 dark:text-sky-300"
            >
              <RefreshCw class="h-3.5 w-3.5 animate-spin shrink-0" />
              <span>后台正在限速镜像伴随字幕与元数据（待处理目录：{{ sidecarMirrorStatus.pending_dirs ?? 0 }}），完成后将自动刷新结果…</span>
            </div>

            <div
              v-if="lastSidecarMirrorResult"
              class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] p-3 space-y-2"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-2 font-medium text-[hsl(var(--foreground))]">
                  <span>{{ lastSidecarMirrorResult.dry_run ? '伴随元数据预演结果（未落盘）' : '最近一次伴随元数据镜像结果' }}</span>
                  <span class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">
                    候选 {{ lastSidecarMirrorResult.candidates ?? 0 }}
                  </span>
                  <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] text-emerald-700 dark:text-emerald-300">
                    {{ lastSidecarMirrorResult.dry_run ? '将镜像' : '已镜像' }} {{ lastSidecarMirrorResult.mirrored_files ?? 0 }}
                  </span>
                  <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                    已存在跳过 {{ lastSidecarMirrorResult.skipped_existing ?? 0 }}
                  </span>
                  <span
                    v-if="(lastSidecarMirrorResult.failed_files ?? 0) > 0"
                    class="rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] text-rose-700 dark:text-rose-300"
                  >
                    失败 {{ lastSidecarMirrorResult.failed_files }}
                  </span>
                  <span class="text-[10px] text-[hsl(var(--muted-foreground))]">
                    {{ lastSidecarMirrorResult.duration_ms ?? 0 }}ms
                  </span>
                </div>
                <button
                  type="button"
                  class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  @click="clearSidecarMirrorResult"
                >
                  收起
                </button>
              </div>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ lastSidecarMirrorResult.message }}</p>
              <div v-if="(lastSidecarMirrorResult.samples || []).length" class="space-y-1 border-t border-[hsl(var(--border))]/60 pt-2">
                <div class="text-[10px] font-medium text-[hsl(var(--muted-foreground))]">命中示例（前 {{ Math.min(8, (lastSidecarMirrorResult.samples || []).length) }} 项）：</div>
                <div
                  v-for="(item, idx) in (lastSidecarMirrorResult.samples || []).slice(0, 8)"
                  :key="idx"
                  class="flex items-center justify-between gap-2 font-mono text-[11px] text-[hsl(var(--foreground))]/85"
                >
                  <span class="truncate">{{ item.rel_path }}</span>
                  <span class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">{{ item.drive }}</span>
                </div>
              </div>
              <div v-if="(lastSidecarMirrorResult.errors || []).length" class="space-y-1 border-t border-rose-500/30 pt-2">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 text-[11px] font-medium text-rose-600 dark:text-rose-300 hover:underline cursor-pointer"
                  @click="sidecarErrorsOpen = !sidecarErrorsOpen"
                >
                  <ChevronDown v-if="sidecarErrorsOpen" class="h-3 w-3" />
                  <ChevronRight v-else class="h-3 w-3" />
                  查看 {{ lastSidecarMirrorResult.errors?.length }} 条失败详情
                </button>
                <div v-if="sidecarErrorsOpen" class="max-h-36 overflow-auto rounded-lg bg-rose-500/8 p-2 font-mono text-[10px] text-rose-700 dark:text-rose-200 space-y-1">
                  <div v-for="(errLine, eIdx) in lastSidecarMirrorResult.errors" :key="eIdx" class="break-all">{{ errLine }}</div>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div class="space-y-1.5">
          <label class="inline-flex items-center gap-2 cursor-pointer text-[hsl(var(--foreground))]">
            <input v-model="strmSkipStaticIfCached" type="checkbox" class="rounded" :disabled="!canWrite || strmSyncing" />
            增量同步跳过已完成首扫的「静态归档库」（80T 大库推荐勾选，避免重复全扫；新整理入库文件由定向刷新自动秒出 STRM）
          </label>
          <label class="flex items-center gap-2 cursor-pointer text-[hsl(var(--foreground))]">
            <input v-model="strmFullPruneOrphans" type="checkbox" class="rounded" :disabled="!canWrite || strmSyncing" />
            全量同步时同时清理源端已不存在的旧 .strm（默认不勾，且扫盘未完成/暂停时自动保护禁删）
          </label>
        </div>

        <div v-if="strmSyncResult" class="grid grid-cols-2 gap-2 sm:grid-cols-5">
          <div class="rounded-lg bg-[hsl(var(--muted)/0.45)] p-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">候选</div>
            <div class="font-bold">{{ strmSyncResult.candidates ?? 0 }}</div>
          </div>
          <div class="rounded-lg bg-emerald-500/10 p-2">
            <div class="text-[11px] text-emerald-500">新增</div>
            <div class="font-bold text-emerald-500">{{ strmSyncResult.added ?? 0 }}</div>
          </div>
          <div class="rounded-lg bg-sky-500/10 p-2">
            <div class="text-[11px] text-sky-500">更新</div>
            <div class="font-bold text-sky-500">{{ strmSyncResult.updated ?? 0 }}</div>
          </div>
          <div class="rounded-lg bg-[hsl(var(--muted)/0.45)] p-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">未变</div>
            <div class="font-bold">{{ strmSyncResult.unchanged ?? 0 }}</div>
          </div>
          <div class="rounded-lg bg-amber-500/10 p-2">
            <div class="text-[11px] text-amber-500">清理孤儿</div>
            <div class="font-bold text-amber-500">{{ strmSyncResult.pruned ?? 0 }}</div>
          </div>
        </div>
        <div v-if="strmSyncResult?.message" class="rounded-lg bg-[hsl(var(--muted)/0.35)] px-3 py-2 text-[hsl(var(--muted-foreground))]">
          {{ strmSyncResult.message }}
        </div>
      </div>
      <template #footer>
        <Button size="sm" :disabled="!canWrite || strmSyncing" @click="handleStrmSync('full')">
          <RefreshCw class="mr-1 h-4 w-4" :class="strmSyncing ? 'animate-spin' : ''" />
          全量同步（首次/重建）
        </Button>
        <Button size="sm" variant="outline" :disabled="!canWrite || strmSyncing" @click="handleStrmSync('incremental')">
          <Zap class="mr-1 h-4 w-4" />
          增量同步（日常新增）
        </Button>
        <Button size="sm" variant="ghost" @click="openAndScrollTo('preview')">
          <FolderOpen class="mr-1 h-4 w-4" />
          {{ previewCardOpen ? '定位到目录预览' : '展开目录预览与缓存' }}
        </Button>
      </template>
    </SettingCard>

    <!-- 子卡 3：STRM 生成与设置（与播放地址迁移合并在同一配置视图） -->
    <SettingCard v-show="activeStrmGroup === 'config_group'" title="STRM 生成与设置" description="自动生成媒体库可播放的 .strm 文件" :icon="FileCode2">
      <template #actions>
        <a
          href="/docs#strm-settings"
          target="_blank"
          rel="noopener noreferrer"
          title="查看 STRM 参数说明（新页面打开）"
          class="inline-flex items-center gap-0.5 text-xs text-[hsl(var(--primary))] hover:underline"
        >
          <BookOpen class="h-3 w-3" />
          参数说明
        </a>
      </template>
      <!-- toggles -->
      <div
        class="flex items-start justify-between gap-4 rounded-lg p-3 transition"
        :class="!form.strm_enabled ? 'border border-amber-500/40 bg-amber-500/10' : 'bg-[hsl(var(--muted))]/40'"
      >
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2 text-sm font-medium text-[hsl(var(--foreground))]">
            <span>开启生成 STRM</span>
            <span class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300">
              必选项
            </span>
          </div>
          <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">扫描/缓存巡检与整理入库完成时自动对账生成 .strm，默认复用各账号 STRM 扫描路径，为空回退到缓存路径。缺少源路径账号：{{ strmSummary.path_missing_account_count }}。</p>
        </div>
        <ToggleSwitch v-model="form.strm_enabled" :disabled="!canWrite" />
      </div>
      <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
        <div class="min-w-0">
          <div class="text-sm font-medium text-[hsl(var(--foreground))]">包含 CAS 文件目录</div>
          <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">仅对已配置 STRM 扫描路径的账号，额外扫描 CAS 文件生成目录，为 .cas 文件补充生成 STRM。</p>
        </div>
        <ToggleSwitch v-model="form.strm_include_cas_root_dir" :disabled="!canWrite" />
      </div>
      <div
        class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3"
        :class="form.strm_mode !== 'independent' ? 'opacity-65' : ''"
      >
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2 text-sm font-medium text-[hsl(var(--foreground))]">
            <span>直链内嵌签名文件 ID 锚点（?fid= / ?pc= / ?sig=）</span>
            <span class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] font-semibold text-sky-700 dark:text-sky-300">
              PB 级 O(1) 秒播 · 防篡改签名
            </span>
            <span
              v-if="form.strm_mode !== 'independent'"
              class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300"
            >
              仅独立模式生效
            </span>
          </div>
          <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            默认关闭。开启后独立模式生成的 .strm 将在 URL 尾部附带 HMAC-SHA256 签名的 ?fid=&amp;pc=&amp;aid=&amp;sz=&amp;sig= 锚点，播放器起播时校验签名后直接 0 查表取链；文件移动导致锚点失效时自动回退路径查找。（切换保存后会后台 0-API 重写存量 .strm；仅 ID 型网盘生效，百度网盘自动跳过）
          </p>
        </div>
        <ToggleSwitch
          v-model="form.strm_embed_fid_anchor"
          :disabled="!canWrite || form.strm_mode !== 'independent'"
          :title="form.strm_mode !== 'independent' ? '自动模式合并输出 /dl/auto，需切换为「独立」模式后方可开启锚点' : ''"
        />
      </div>
      <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2 text-sm font-medium text-[hsl(var(--foreground))]">
            <span>顺带镜像网盘外挂字幕与 NFO / 海报</span>
            <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-300">
              限速去重 · ≤20MB
            </span>
          </div>
          <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">默认关闭。开启后 STRM 同步完成时将在后台按限速队列自动把网盘同目录现成的 .ass/.srt/.vtt/.sup 字幕、.nfo 与 poster/fanart 海报镜像到本地 .strm 旁（已有同名同大小自动跳过，单批上限 200 项防风控，并自动串行衔接 Emby/Jellyfin 局部刷库）。</p>
        </div>
        <ToggleSwitch v-model="form.strm_mirror_sidecars" :disabled="!canWrite" />
      </div>
      <div class="space-y-2 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
        <div class="flex items-start justify-between gap-4">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2 text-sm font-medium text-[hsl(var(--foreground))]">
              <span>STRM 变动后自动精准局部刷新 Emby / Jellyfin</span>
              <span class="rounded-full bg-violet-500/15 px-2 py-0.5 text-[10px] font-semibold text-violet-700 dark:text-violet-300">
                目录级局部刷库
              </span>
            </div>
            <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">默认关闭。开启后仅针对本次新增/变更/删除的 .strm 所在目录自动折叠去重并通知已启用的 Emby / Jellyfin（/Library/Media/Updated），绝不触发 PB 级全库扫描。</p>
          </div>
          <ToggleSwitch v-model="form.strm_auto_refresh_media" :disabled="!canWrite" />
        </div>
        <div
          v-if="form.strm_auto_refresh_media && enabledEmbyTargetCount === 0"
          class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
        >
          <span>当前尚未启用任何 Emby / Jellyfin 媒体库目标，开启后不会有刷库目标生效。</span>
          <Button size="sm" variant="outline" class="h-6 px-2 text-[11px]" @click="router.push('/media-targets')">
            前往配置媒体库目标
          </Button>
        </div>
      </div>

      <!-- Apple Segmented options -->
      <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <div>
          <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">源优先级</label>
          <div class="mp-tabs flex w-full">
            <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.strm_source_priority === 'video_first' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.strm_source_priority = 'video_first'">视频优先</button>
            <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.strm_source_priority === 'cas_first' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.strm_source_priority = 'cas_first'">CAS 优先</button>
          </div>
        </div>
        <div>
          <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">生成模式</label>
          <div class="mp-tabs flex w-full">
            <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.strm_mode === 'auto' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.strm_mode = 'auto'">自动</button>
            <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.strm_mode === 'independent' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.strm_mode = 'independent'">独立</button>
          </div>
        </div>
        <div>
          <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">目录结构（独立模式）</label>
          <div class="mp-tabs flex w-full">
            <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.strm_layout === 'account' ? 'mp-tab--active' : ''" :disabled="!canWrite || form.strm_mode !== 'independent'" @click="form.strm_layout = 'account'">含账号目录</button>
            <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.strm_layout === 'flat' ? 'mp-tab--active' : ''" :disabled="!canWrite || form.strm_mode !== 'independent'" @click="form.strm_layout = 'flat'">扁平目录</button>
          </div>
        </div>
      </div>
      <p class="text-xs text-[hsl(var(--muted-foreground))]">
        自动：合并所有账号指向 /dl/auto；独立 + 含账号目录：落成 /strm/&lt;账号名&gt;/电影/…；独立 + 扁平目录：直接落成 /strm/电影/…（多账号同路径同名冲突时自动按优先级保留首个文件并记录告警，绝不私自创建账号子目录）。
      </p>

      <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <div>
          <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">STRM 生成目录</label>
          <Input v-model="form.strm_root_dir" placeholder="/strm" :disabled="!canWrite" />
          <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">生成目录状态：{{ strmSummary.root_exists ? '已存在' : '不存在' }}，已生成目录：{{ strmSummary.generated_dir_count }}。</p>
        </div>
        <div>
          <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">前缀 URL</label>
          <Input v-model="form.strm_prefix_url" placeholder="http://192.168.1.10:5115" :disabled="!canWrite" />
          <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">前缀 URL：{{ strmSummary.prefix_ready ? '已就绪' : '未就绪' }}，留空访问时自动回填。</p>
        </div>
      </div>

      <div
        v-if="lastSidecarMirrorResult"
        class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/35 p-3 text-xs space-y-2"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-2 font-medium text-[hsl(var(--foreground))]">
            <span>{{ lastSidecarMirrorResult.dry_run ? '伴随元数据预演结果（未落盘）' : '最近一次伴随元数据镜像结果' }}</span>
            <span class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">
              候选 {{ lastSidecarMirrorResult.candidates ?? 0 }}
            </span>
            <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] text-emerald-700 dark:text-emerald-300">
              {{ lastSidecarMirrorResult.dry_run ? '将镜像' : '已镜像' }} {{ lastSidecarMirrorResult.mirrored_files ?? 0 }}
            </span>
            <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
              已存在跳过 {{ lastSidecarMirrorResult.skipped_existing ?? 0 }}
            </span>
            <span
              v-if="(lastSidecarMirrorResult.failed_files ?? 0) > 0"
              class="rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] text-rose-700 dark:text-rose-300"
            >
              失败 {{ lastSidecarMirrorResult.failed_files }}
            </span>
            <span class="text-[10px] text-[hsl(var(--muted-foreground))]">
              {{ lastSidecarMirrorResult.duration_ms ?? 0 }}ms
            </span>
          </div>
          <button
            type="button"
            class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="clearSidecarMirrorResult"
          >
            收起
          </button>
        </div>
        <p class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ lastSidecarMirrorResult.message }}</p>
        <div v-if="(lastSidecarMirrorResult.samples || []).length" class="space-y-1 border-t border-[hsl(var(--border))]/60 pt-2">
          <div class="text-[10px] font-medium text-[hsl(var(--muted-foreground))]">命中示例（前 {{ Math.min(8, (lastSidecarMirrorResult.samples || []).length) }} 项）：</div>
          <div
            v-for="(item, idx) in (lastSidecarMirrorResult.samples || []).slice(0, 8)"
            :key="idx"
            class="flex items-center justify-between gap-2 font-mono text-[11px] text-[hsl(var(--foreground))]/85"
          >
            <span class="truncate">{{ item.rel_path }}</span>
            <span class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">{{ item.drive }}</span>
          </div>
        </div>
        <div v-if="(lastSidecarMirrorResult.errors || []).length" class="space-y-1 border-t border-rose-500/30 pt-2">
          <button
            type="button"
            class="inline-flex items-center gap-1 text-[11px] font-medium text-rose-600 dark:text-rose-300 hover:underline cursor-pointer"
            @click="sidecarErrorsOpen = !sidecarErrorsOpen"
          >
            <ChevronDown v-if="sidecarErrorsOpen" class="h-3 w-3" />
            <ChevronRight v-else class="h-3 w-3" />
            查看 {{ lastSidecarMirrorResult.errors?.length }} 条失败详情
          </button>
          <div v-if="sidecarErrorsOpen" class="max-h-36 overflow-auto rounded-lg bg-rose-500/8 p-2 font-mono text-[10px] text-rose-700 dark:text-rose-200 space-y-1">
            <div v-for="(errLine, eIdx) in lastSidecarMirrorResult.errors" :key="eIdx" class="break-all">{{ errLine }}</div>
          </div>
        </div>
      </div>

      <template #footer>
        <Button size="sm" :disabled="!canWrite || savingStrm" @click="saveStrm">
          <Save class="mr-1 h-4 w-4" />
          {{ savingStrm ? '保存中...' : '保存 STRM 设置' }}
        </Button>
        <Button variant="outline" size="sm" :disabled="!canWrite || generatingStrm" @click="handleGenerateStrm">
          <FolderOutput class="mr-1 h-4 w-4" />
          {{ generatingStrm ? '生成中...' : '立即生成 STRM' }}
        </Button>
        <Button variant="outline" size="sm" :disabled="!canWrite || mirroringSidecars" @click="handleMirrorSidecars(true)">
          <Eye class="mr-1 h-4 w-4" />
          {{ mirroringSidecars ? '预演中...' : '预演镜像' }}
        </Button>
        <Button variant="outline" size="sm" :disabled="!canWrite || mirroringSidecars" @click="handleMirrorSidecars(false)">
          <RefreshCw class="mr-1 h-4 w-4" :class="mirroringSidecars ? 'animate-spin' : ''" />
          {{ mirroringSidecars ? '镜像中...' : '立即镜像字幕/NFO' }}
        </Button>
        <Button variant="ghost" size="sm" @click="selectStrmSubTab('preview')">
          <FolderOpen class="mr-1 h-4 w-4" />
          预览生成目录与缓存
        </Button>
      </template>
    </SettingCard>

    <!-- 子卡 3b：播放地址迁移（直接合并在「STRM 开关与配置」下方） -->
    <SettingCard
      v-show="activeStrmGroup === 'config_group'"
      title="播放地址迁移（换 IP / 换机 / 切域名）"
      description="三步安全迁移：1 扫描现有前缀 → 2 预览差异（自动拦截错误格式）→ 3 原地替换并自动巡检，支持一键回滚"
      :icon="Globe"
    >
      <div class="space-y-3 text-xs">
        <div
          v-if="prefixAudit?.mismatch"
          class="rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-amber-700 dark:text-amber-300"
        >
          检测到磁盘上有 .strm 文件的播放地址前缀与当前配置的「{{ prefixAudit.configured_prefix }}」不一致，建议按下方步骤一键迁移。
        </div>
        <div v-if="prefixAudit" class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-3 space-y-1.5">
          <div class="font-medium">步骤 1 · 磁盘现有 .strm 分布（共 <strong>{{ prefixAudit.total_files }}</strong> 个，目录 <code>{{ prefixAudit.root_dir }}</code>）</div>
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
      </div>
      <template #footer>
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
      </template>
    </SettingCard>

    <!-- 第二层（紧贴主同步卡下方，零阻挡直达）：STRM 生成目录预览与各网盘缓存状态 -->
    <div
      v-show="activeStrmGroup === 'ops_group'"
      ref="previewSectionRef"
      class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-2xs overflow-hidden"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between gap-3 px-4 py-3.5 text-left transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="previewCardOpen = !previewCardOpen"
      >
        <div class="flex min-w-0 items-center gap-3">
          <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--muted)/0.65)] text-[hsl(var(--foreground))]">
            <FolderOpen class="h-4 w-4" />
          </span>
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2 text-sm font-semibold text-[hsl(var(--foreground))]">
              <span>目录预览与各网盘缓存状态</span>
              <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] font-medium text-[hsl(var(--muted-foreground))]">
                按需展开 · 同步前核对缓存
              </span>
            </div>
            <p class="mt-0.5 truncate text-xs text-[hsl(var(--muted-foreground))]">
              核对各网盘目录缓存是否就绪，并浏览本地已生成的 .strm 目录树与直链内容
            </p>
          </div>
        </div>
        <span class="inline-flex shrink-0 items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1 text-xs font-medium text-[hsl(var(--foreground))]">
          <span>{{ previewCardOpen ? '收起' : '展开查看' }}</span>
          <ChevronDown v-if="previewCardOpen" class="h-3.5 w-3.5" />
          <ChevronRight v-else class="h-3.5 w-3.5" />
        </span>
      </button>
      <div v-if="previewCardOpen" class="border-t border-[hsl(var(--border)/0.75)] p-3 sm:p-4">
        <StrmDirectoryPreviewCard
          @jump-sync="selectStrmSubTab('sync')"
          @jump-config="selectStrmSubTab('config')"
        />
      </div>
    </div>

    <!-- 第三层（底部维护区 · 左右双栏并排）：死链巡检与一键自愈 | 孤儿 STRM 安全回收 -->
    <div
      v-show="activeStrmGroup === 'ops_group'"
      ref="healthSectionRef"
      class="grid grid-cols-1 gap-4 xl:grid-cols-2"
    >
      <SettingCard
        title="STRM 死链巡检与一键自愈"
        description="快速校验本地 .strm 是否为空、URL 无效或缓存失效，并支持一键重建修复（耗时短）"
        :icon="ShieldAlert"
      >
        <div v-if="strmHealthResult" class="space-y-2 text-xs">
          <div class="rounded-xl bg-[hsl(var(--muted)/0.45)] p-3">
            {{ strmHealthResult.message }}（检查 {{ strmHealthResult.checked }} / 健康 {{ strmHealthResult.healthy }} / 异常 {{ strmHealthResult.broken }}）
          </div>
          <div v-if="strmHealthResult.broken_items.length" class="max-h-44 overflow-auto rounded-xl border border-rose-500/30 bg-rose-500/5 p-2.5 space-y-1">
            <div v-for="bi in strmHealthResult.broken_items" :key="bi.rel_path" class="flex justify-between gap-2">
              <span class="truncate font-mono">{{ bi.rel_path }}</span>
              <span class="shrink-0 text-rose-500">{{ bi.reason }}</span>
            </div>
          </div>
        </div>
        <template #footer>
          <Button size="sm" variant="outline" :disabled="!canWrite || healthChecking" @click="handleStrmHealthCheck(false)">
            <RefreshCw class="mr-1 h-4 w-4" :class="healthChecking ? 'animate-spin' : ''" />
            {{ healthChecking ? '巡检中...' : '扫描死链' }}
          </Button>
          <Button size="sm" :disabled="!canWrite || healthChecking" @click="handleStrmHealthCheck(true)">
            巡检并一键自愈重建
          </Button>
        </template>
      </SettingCard>

      <SettingCard
        title="孤儿 STRM 对账与安全回收"
        description="比对磁盘 .strm 与网盘缓存差集，将源端已删/移走文件安全移入 .trash/（绝不硬删，每日 04:17 自动执行）"
        :icon="Trash2"
      >
        <div v-if="strmReconcileResult" class="space-y-2.5 text-xs">
          <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-2.5">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">缓存应有</div>
              <div class="mt-0.5 text-sm font-bold tabular-nums">{{ strmReconcileResult.expected_count }}</div>
            </div>
            <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-2.5">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">磁盘实有</div>
              <div class="mt-0.5 text-sm font-bold tabular-nums">{{ strmReconcileResult.disk_count }}</div>
            </div>
            <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-2.5">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">发现孤儿</div>
              <div class="mt-0.5 text-sm font-bold tabular-nums text-amber-600 dark:text-amber-400">
                {{ strmReconcileResult.orphan_count }}
              </div>
            </div>
            <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-2.5">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">已移入 .trash/</div>
              <div class="mt-0.5 text-sm font-bold tabular-nums text-emerald-600 dark:text-emerald-400">
                {{ strmReconcileResult.trashed_count }}
              </div>
            </div>
          </div>

          <div class="rounded-xl bg-[hsl(var(--muted)/0.45)] p-3 text-[hsl(var(--foreground))]">
            {{ strmReconcileResult.message }}
            <span v-if="strmReconcileResult.trash_dir" class="ml-1 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
              （{{ strmReconcileResult.trash_dir }}）
            </span>
          </div>

          <div
            v-if="strmReconcileResult.orphans.length"
            class="max-h-40 overflow-auto rounded-xl border border-amber-500/30 bg-amber-500/5 p-2.5 space-y-1"
          >
            <div
              v-for="op in strmReconcileResult.orphans"
              :key="op"
              class="truncate font-mono text-[11px] text-amber-800 dark:text-amber-200"
            >
              {{ op }}
            </div>
          </div>
        </div>

        <template #footer>
          <Button size="sm" variant="outline" :disabled="!canWrite || reconcilingOrphans" @click="handleStrmReconcile(true)">
            <RefreshCw class="mr-1 h-4 w-4" :class="reconcilingOrphans ? 'animate-spin' : ''" />
            {{ reconcilingOrphans ? '对账中...' : '预览孤儿文件（Dry-Run）' }}
          </Button>
          <Button size="sm" variant="destructive" :disabled="!canWrite || reconcilingOrphans" @click="handleStrmReconcile(false)">
            <Trash2 class="mr-1 h-4 w-4" />
            移入 .trash/ 回收区
          </Button>
        </template>
      </SettingCard>
    </div>

    <!-- 第三层 B（默认折叠、点开懒加载）：三方差集对账（网盘缓存 ↔ STRM ↔ 外部媒体库） -->
    <div
      v-show="activeStrmGroup === 'ops_group'"
      ref="reconcileSectionRef"
      class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-2xs overflow-hidden"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between gap-3 px-4 py-3.5 text-left transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="reconcileCardOpen = !reconcileCardOpen"
      >
        <div class="flex min-w-0 items-center gap-3">
          <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--muted)/0.65)] text-[hsl(var(--foreground))]">
            <GitCompareArrows class="h-4 w-4" />
          </span>
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2 text-sm font-semibold text-[hsl(var(--foreground))]">
              <span>三方差集对账（网盘缓存 ↔ STRM ↔ Emby / Jellyfin）</span>
              <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] font-medium text-[hsl(var(--muted-foreground))]">
                按需展开 · 只读报告
              </span>
            </div>
            <p class="mt-0.5 truncate text-xs text-[hsl(var(--muted-foreground))]">
              核对网盘缓存、本地 .strm 与外部媒体库三方差集，支持含网盘实时扫描、导出 CSV 与一键补齐修复
            </p>
          </div>
        </div>
        <span class="inline-flex shrink-0 items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1 text-xs font-medium text-[hsl(var(--foreground))]">
          <span>{{ reconcileCardOpen ? '收起' : '展开对账' }}</span>
          <ChevronDown v-if="reconcileCardOpen" class="h-3.5 w-3.5" />
          <ChevronRight v-else class="h-3.5 w-3.5" />
        </span>
      </button>
      <div v-if="reconcileCardOpen" class="border-t border-[hsl(var(--border)/0.75)] p-3 sm:p-4">
        <ThreeWayReconcileCard />
      </div>
    </div>
      </div>
    </SettingsSubRail>
  </div>

  <!-- ================= 播放日志（会话化） ================= -->
  <div v-show="activeTab === 'sessions'" class="space-y-4">
    <SettingCard title="STRM 播放申请日志（按播放会话聚合）" description="同一客户端 10 分钟内对同一影片的多段 Range/探针请求自动折叠为 1 条会话" :icon="History">
      <div class="flex flex-wrap items-center gap-3">
        <label class="inline-flex items-center gap-2 text-xs cursor-pointer">
          <input v-model="sessionsOnlyErrors" type="checkbox" class="rounded" @change="loadPlaybackSessions" />
          仅看异常播放
        </label>
        <Button size="sm" variant="outline" :disabled="sessionsLoading" @click="loadPlaybackSessions">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="sessionsLoading ? 'animate-spin' : ''" />
          刷新会话
        </Button>
      </div>
      <div v-if="!playbackSessions.length && !sessionsLoading" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
        暂无播放会话记录（点击「刷新会话」拉取最新 7 天播放记录）
      </div>
      <div v-else class="overflow-x-auto">
        <table class="mp-table-lg w-full text-left text-xs">
          <thead class="border-b border-[hsl(var(--border)/0.7)] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="py-2 pr-3">最近播放</th>
              <th class="py-2 pr-3">影片</th>
              <th class="py-2 pr-3">客户端 / IP</th>
              <th class="py-2 pr-3">网盘 / 模式</th>
              <th class="py-2 pr-3 text-right">请求数 / 流量</th>
              <th class="py-2 pr-3 text-right">平均换链</th>
              <th class="py-2 text-right">结果</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.45)]">
            <tr v-for="s in playbackSessions" :key="s.session_id">
              <td class="whitespace-nowrap py-2 pr-3 text-[hsl(var(--muted-foreground))]">{{ formatTime(s.last_at) }}</td>
              <td class="max-w-xs truncate py-2 pr-3 font-medium" :title="s.file_path || s.media_title">{{ s.media_title }}</td>
              <td class="whitespace-nowrap py-2 pr-3">{{ s.client }} · {{ s.client_ip || '-' }}</td>
              <td class="whitespace-nowrap py-2 pr-3">{{ s.drive || '-' }} / {{ s.proxy_mode }}</td>
              <td class="whitespace-nowrap py-2 pr-3 text-right">{{ s.request_count }} 次 · {{ formatBytes(s.bytes_sent) }}</td>
              <td class="whitespace-nowrap py-2 pr-3 text-right">{{ s.avg_link_ms }} ms</td>
              <td class="whitespace-nowrap py-2 text-right">
                <span
                  class="inline-flex rounded-full px-2 py-0.5 text-[11px]"
                  :class="s.resolve_ok ? 'bg-emerald-500/15 text-emerald-500' : 'bg-rose-500/15 text-rose-500'"
                >
                  {{ s.resolve_ok ? '成功' : (s.resolve_reason || '失败') }}
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </SettingCard>
  </div>
</template>
