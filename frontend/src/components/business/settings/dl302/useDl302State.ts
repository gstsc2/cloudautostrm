import { ref, reactive, computed, onMounted, onBeforeUnmount, watch, inject, type InjectionKey } from 'vue'
import { copyToClipboard } from '@/lib/clipboard'
import { useRoute, useRouter } from 'vue-router'
import {
  Activity,
  BarChart3,
  Zap,
  Database,
  Server,
  Globe,
  FileCode2,
  History,
  Wrench,
  Sparkles,
} from 'lucide-vue-next'
import {
  cancelStrmPrefixAuditJob,
  clearStreamHeadCache,
  fetchActiveStrmSyncJob,
  fetchPlaybackFirstPlayConfig,
  fetchStreamCacheStats,
  fetchStrmPrefixAudit,
  fetchStrmPrefixAuditJob,
  fetchStrmSyncJob,
  fetchStrmSyncState,
  pauseStrmAccountScan,
  pauseStrmSyncJob,
  rewriteStrmPrefix,
  runStrmHealthCheck,
  startStrmPrefixAuditJob,
  submitStrmSyncJob,
  updatePlaybackAccelConfig,
  updatePlaybackFirstPlayConfig,
  type PlaybackAccelConfig,
  type PlaybackFirstPlayConfig,
  type StreamCacheStatsResult,
  type StrmFullSyncEstimate,
  type StrmHealthCheckResult,
  type StrmPrefixAuditJobSnap,
  type StrmPrefixAuditResult,
  type StrmRewriteResult,
  type StrmRunningBackgroundScanItem,
  type StrmScanCheckpointItem,
  type StrmSyncJobState,
  type StrmSyncResult,
  type StrmSyncStateResult,
} from '@/api/opsCenter'
import { formatTime } from '@/lib/monitorOrganize'
import {
  fetchDL302SupportedDrivers,
  fetchDL302Config,
  patchDL302Config,
  generateDL302Strm,
  runDL302SidecarMirror,
  fetchDL302SidecarMirrorStatus,
  stopDL302SidecarMirror,
  type DL302SidecarCategory,
  type DL302SidecarMirrorResult,
  type DL302SidecarMirrorStatus,
  submitDL302CasTask,
  fetchDL302CasTask,
  fetchDL302CasEngine,
  pauseDL302CasTask,
  resumeDL302CasTask,
  cancelDL302CasTask,
  type NativeCasEngineInfo,
  fetchDl2Stats,
  fetchDl2Health,
  fetchDl2ReverseProxyStatus,
  reloadDl2ReverseProxy,
  migrateLegacyCasx,
  type Dl2StatsResult,
  type Dl2HealthResult,
  type DL302CasLegacyMigrateResult,
} from '@/api/dl302'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { fetchMediaTargets } from '@/api/mediaTargets'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatBytes } from '@/lib/capacity'
import {
  casStatusText,
  casStatusClass,
  buildCasSummary,
  accountCasBasePath,
  canGenerateCas,
  canPauseTask,
  canResumeTask,
  canCancelTask,
  isTaskActive,
  taskPercent,
  taskProgressText,
} from '@/lib/dl302'
import { useLongJob } from '@/composables/useLongJob'
import {
  QUARK_PRESETS,
  QUARK_PLAY_MODE_GUIDES,
  QUARK_API_GUIDES,
  QUARK_TRANSPORT_GUIDES,
  parseCIDRText,
  type QuarkPresetKey,
} from './dl302Guides'
import { validateStrmOrigin } from './strmOrigin'
import { checkStrmPreSyncGuard } from './strmSyncGuard'
import type { DL302Config, DL302CASTask, DL302SkippedAccount, DL302SupportedAccount, DL302SupportedDriver, DL302StrmGenerateResult, ProxyTarget, ReverseProxyStatus } from '@/types/dl302'

export type Dl302Mode = 'full' | 'strm' | 'policy' | 'analytics'

export interface Dl302SectionProps {
  mode: Dl302Mode
}

export function useDl302State(props: Dl302SectionProps) {
  const router = useRouter()
  const { toast } = useToast()
  const { confirm: confirmDialog } = useConfirmDialog()
  const auth = useAuthStore()
  const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

  const showQuarkCompareTable = ref(false)

  type PolicySubTabKey = 'routes' | 'quark' | 'webdav' | 'cas' | 'proxy'
  const POLICY_SUB_KEYS: readonly string[] = ['routes', 'quark', 'webdav', 'cas', 'proxy']
  const policySubTab = ref<PolicySubTabKey>('routes')

  const POLICY_SUB_TABS: ReadonlyArray<{
    key: PolicySubTabKey
    label: string
    icon: any
    advanced?: boolean
  }> = [
    { key: 'routes', label: '302 路由与加速', icon: Zap },
    { key: 'quark', label: '网盘专属策略', icon: Sparkles },
    { key: 'webdav', label: '外网 WebDAV', icon: Globe },
    { key: 'cas', label: '跨盘秒传', icon: Database, advanced: true },
    { key: 'proxy', label: '播放器反代', icon: Server, advanced: true },
  ]

  async function selectPolicySubTab(sub: PolicySubTabKey) {
    if (sub === policySubTab.value) return
    if (hasUnsavedChanges.value) {
      const ok = await confirmDialog({
        title: '当前子分区有未保存的配置改动',
        description: '切换子分区将放弃未保存的修改，确认继续吗？',
        confirmText: '放弃改动并切换',
        cancelText: '留下继续编辑',
        variant: 'destructive',
      })
      if (!ok) return
      discardUnsavedChanges()
    }
    policySubTab.value = sub
    void router.replace({
      path: route.path,
      query: { ...route.query, sub: sub === 'routes' ? undefined : sub },
    })
  }

  type Dl302TabKey = 'strm' | 'dl302' | 'telemetry' | 'sessions' | 'quality' | 'cas' | 'proxy'
  type PrimaryTabKey = 'strm' | 'dl302' | 'analytics' | 'advanced'

  const PRIMARY_TABS: ReadonlyArray<{ key: PrimaryTabKey; label: string; icon: any }> = [
    { key: 'strm', label: 'STRM 运维', icon: FileCode2 },
    { key: 'dl302', label: '302 直链与加速', icon: Globe },
    { key: 'analytics', label: '播放分析', icon: BarChart3 },
    { key: 'advanced', label: '进阶工具（跨盘秒传 / 反代）', icon: Wrench },
  ]

  const ANALYTICS_SUB_TABS: ReadonlyArray<{ key: 'telemetry' | 'sessions' | 'quality'; label: string; icon: any }> = [
    { key: 'telemetry', label: '播放统计', icon: BarChart3 },
    { key: 'sessions', label: '播放日志', icon: History },
    { key: 'quality', label: '播放质量', icon: Activity },
  ]

  const ADVANCED_SUB_TABS: ReadonlyArray<{ key: 'cas' | 'proxy'; label: string; icon: any }> = [
    { key: 'cas', label: '跨盘秒传管理', icon: Database },
    { key: 'proxy', label: '播放器反代', icon: Server },
  ]

  type StrmSubTabKey = 'preview' | 'migrate' | 'sync' | 'config' | 'health' | 'reconcile' | 'sidecars'
  type StrmGroupKey = 'ops_group' | 'config_group'
  const STRM_SUB_KEYS: readonly string[] = ['sync', 'preview', 'health', 'reconcile', 'config', 'migrate', 'sidecars']

  const DL302_TAB_KEYS: readonly string[] = ['strm', 'dl302', 'telemetry', 'sessions', 'quality', 'cas', 'proxy']
  const route = useRoute()
  const activeTab = ref<Dl302TabKey>('strm')
  const lastAnalyticsSub = ref<'telemetry' | 'sessions' | 'quality'>('telemetry')
  const lastAdvancedSub = ref<'cas' | 'proxy'>('cas')
  const strmSubTab = ref<StrmSubTabKey>(
    STRM_SUB_KEYS.includes(String(route.query.sub || '')) ? (String(route.query.sub) as StrmSubTabKey) : 'sync',
  )
  const lastStrmOps = ref<'sync' | 'preview' | 'health' | 'reconcile'>('sync')

  const activeStrmGroup = computed<StrmGroupKey>(() => {
    if (strmSubTab.value === 'config' || strmSubTab.value === 'migrate') return 'config_group'
    return 'ops_group'
  })

  function selectStrmSubTab(sub: StrmSubTabKey) {
    strmSubTab.value = sub
    if (sub === 'sync' || sub === 'preview' || sub === 'health' || sub === 'reconcile') {
      lastStrmOps.value = sub
    }
  }

  function selectStrmGroup(group: StrmGroupKey) {
    if (group === 'ops_group') selectStrmSubTab(lastStrmOps.value)
    else selectStrmSubTab('config')
  }

  watch(
    () => route.query.sub,
    (val) => {
      const sub = String(val || '')
      if (STRM_SUB_KEYS.includes(sub)) {
        selectStrmSubTab(sub as StrmSubTabKey)
      }
    },
  )

  const activePrimaryTab = computed<PrimaryTabKey>(() => {
    if (activeTab.value === 'strm' || activeTab.value === 'dl302') return activeTab.value
    if (activeTab.value === 'telemetry' || activeTab.value === 'sessions' || activeTab.value === 'quality') return 'analytics'
    return 'advanced'
  })

  function handlePrimaryTabSelect(key: PrimaryTabKey) {
    if (key === 'strm' || key === 'dl302') {
      handleTabSelect(key)
    } else if (key === 'analytics') {
      handleTabSelect(lastAnalyticsSub.value)
    } else {
      handleTabSelect(lastAdvancedSub.value)
    }
  }

  // F-054 / v3.5.0-beta.4: 播放加速（片头首段缓存 + 多路并发分片 + 共享热块磁盘缓存）
  const accelStats = ref<StreamCacheStatsResult | null>(null)
  const accelLoaded = ref(false)
  const accelServerSnapshot = ref<PlaybackAccelConfig | null>(null)
  const accelForm = reactive({
    multichunk_enabled: true,
    multichunk_lanes: 0,
    multichunk_chunk_mb: 0,
    shared_block_cache_enabled: false,
    shared_block_cache_dir: '',
    shared_block_cache_max_gb: 20,
    head_cache_enabled: true,
    head_cache_mb_per_file: 16,
    head_cache_max_total_mb: 512,
    prefetch_chunks: 1,
  })
  const savingAccel = ref(false)
  let accelLoadInFlight = false

  function applyAccelConfigToForm(cfg: PlaybackAccelConfig) {
    accelForm.multichunk_enabled = cfg.multichunk_enabled !== false
    accelForm.multichunk_lanes = Number.isFinite(Number(cfg.multichunk_lanes)) ? Number(cfg.multichunk_lanes) : 0
    accelForm.multichunk_chunk_mb = Number.isFinite(Number(cfg.multichunk_chunk_mb)) ? Number(cfg.multichunk_chunk_mb) : 0
    accelForm.shared_block_cache_enabled = cfg.shared_block_cache_enabled === true
    accelForm.shared_block_cache_dir = typeof cfg.shared_block_cache_dir === 'string' ? cfg.shared_block_cache_dir : ''
    accelForm.shared_block_cache_max_gb = Number.isFinite(Number(cfg.shared_block_cache_max_gb))
      ? Number(cfg.shared_block_cache_max_gb)
      : 20
    accelForm.head_cache_enabled = cfg.head_cache_enabled
    accelForm.head_cache_mb_per_file = cfg.head_cache_mb_per_file
    accelForm.head_cache_max_total_mb = cfg.head_cache_max_total_mb
    accelForm.prefetch_chunks = cfg.prefetch_chunks
  }

  function buildAccelSubmitPayload(): Partial<PlaybackAccelConfig> | null {
    const lanes = Math.round(Number(accelForm.multichunk_lanes))
    const chunkMb = Math.round(Number(accelForm.multichunk_chunk_mb))
    const maxGb = Math.round(Number(accelForm.shared_block_cache_max_gb))
    const mbPerFile = Math.round(Number(accelForm.head_cache_mb_per_file))
    const maxTotalMb = Math.round(Number(accelForm.head_cache_max_total_mb))
    const prefetch = Math.round(Number(accelForm.prefetch_chunks))
    if (
      !Number.isFinite(lanes) ||
      !Number.isFinite(chunkMb) ||
      !Number.isFinite(maxGb) ||
      maxGb < 1 ||
      maxGb > 200 ||
      !Number.isFinite(mbPerFile) ||
      !Number.isFinite(maxTotalMb) ||
      !Number.isFinite(prefetch)
    ) {
      toast.error('请填写合法的播放加速数字参数（共享热块上限为 1–200 GB）')
      return null
    }
    const snap = accelServerSnapshot.value
    const preserved: Record<string, unknown> = snap ? { ...snap } : {}
    delete preserved.nginx_zero_buffering
    return {
      ...preserved,
      multichunk_enabled: Boolean(accelForm.multichunk_enabled),
      multichunk_lanes: lanes,
      multichunk_chunk_mb: chunkMb,
      shared_block_cache_enabled: Boolean(accelForm.shared_block_cache_enabled),
      shared_block_cache_dir: String(accelForm.shared_block_cache_dir || '').trim(),
      shared_block_cache_max_gb: maxGb,
      head_cache_enabled: Boolean(accelForm.head_cache_enabled),
      head_cache_mb_per_file: mbPerFile,
      head_cache_max_total_mb: maxTotalMb,
      prefetch_chunks: prefetch,
    }
  }

  function isAccelFormDirty(): boolean {
    const snap = accelServerSnapshot.value
    if (!snap) return false
    return (
      Boolean(accelForm.multichunk_enabled) !== (snap.multichunk_enabled !== false) ||
      Number(accelForm.multichunk_lanes) !== Number(snap.multichunk_lanes ?? 0) ||
      Number(accelForm.multichunk_chunk_mb) !== Number(snap.multichunk_chunk_mb ?? 0) ||
      Boolean(accelForm.shared_block_cache_enabled) !== (snap.shared_block_cache_enabled === true) ||
      String(accelForm.shared_block_cache_dir || '').trim() !== String(snap.shared_block_cache_dir || '').trim() ||
      Number(accelForm.shared_block_cache_max_gb) !== Number(snap.shared_block_cache_max_gb ?? 20) ||
      Boolean(accelForm.head_cache_enabled) !== Boolean(snap.head_cache_enabled) ||
      Number(accelForm.head_cache_mb_per_file) !== Number(snap.head_cache_mb_per_file) ||
      Number(accelForm.head_cache_max_total_mb) !== Number(snap.head_cache_max_total_mb) ||
      Number(accelForm.prefetch_chunks) !== Number(snap.prefetch_chunks)
    )
  }

  async function loadAccelStats(options?: { forceHydrate?: boolean }) {
    if (accelLoadInFlight) return
    accelLoadInFlight = true
    try {
      const res = await fetchStreamCacheStats()
      const shouldHydrate = !accelLoaded.value || Boolean(options?.forceHydrate) || !isAccelFormDirty()
      accelStats.value = res
      if (res.config) {
        accelServerSnapshot.value = { ...res.config }
        if (shouldHydrate) {
          applyAccelConfigToForm(res.config)
        }
        accelLoaded.value = true
      }
    } catch {
      // ignore optional panel load error
    } finally {
      accelLoadInFlight = false
    }
  }

  async function handleSaveAccel() {
    if (!canWrite.value || !accelLoaded.value) return
    const payload = buildAccelSubmitPayload()
    if (!payload) return
    savingAccel.value = true
    try {
      const saved = await updatePlaybackAccelConfig(payload)
      accelServerSnapshot.value = { ...saved }
      applyAccelConfigToForm(saved)
      toast.success('播放加速配置已保存')
      await loadAccelStats({ forceHydrate: true })
    } catch (err) {
      toast.error(extractErrorMessage(err, '保存失败'))
    } finally {
      savingAccel.value = false
    }
  }

  async function handleClearHeadCache() {
    try {
      const res = await clearStreamHeadCache()
      if (res.sync_warning) {
        toast.info(`已本地清理 ${res.removed_files} 个缓存分片（${formatBytes(res.freed_bytes)}）；${res.sync_warning}`)
      } else {
        toast.success(`已清理 ${res.removed_files} 个缓存分片，释放 ${formatBytes(res.freed_bytes)}`)
      }
      await loadAccelStats()
    } catch (err) {
      toast.error(extractErrorMessage(err, '清理缓存失败'))
    }
  }

  // v2.60.0: 首播秒开 · 新入库自动增量 MediaInfo 预探测配置（严格保留服务端未触碰字段）
  const firstPlayLoaded = ref(false)
  const firstPlayServerSnapshot = ref<PlaybackFirstPlayConfig | null>(null)
  const firstPlayForm = reactive<PlaybackFirstPlayConfig>({
    mediainfo_preprobe_enabled: false,
    dl2_prewarm_enabled: false,
    max_changed_strm_trigger: 50,
    max_batch_items: 15,
    delay_seconds: 10,
    interval_115_seconds: 3,
    interval_other_seconds: 2,
    write_sidecar_json: true,
  })
  const savingFirstPlay = ref(false)
  const savingAccelAndFirstPlay = computed(() => savingAccel.value || savingFirstPlay.value)

  function isFirstPlayFormDirty(): boolean {
    const snap = firstPlayServerSnapshot.value
    if (!snap) return false
    return (
      Boolean(firstPlayForm.mediainfo_preprobe_enabled) !== Boolean(snap.mediainfo_preprobe_enabled) ||
      Boolean(firstPlayForm.dl2_prewarm_enabled) !== Boolean(snap.dl2_prewarm_enabled) ||
      Boolean(firstPlayForm.write_sidecar_json) !== Boolean(snap.write_sidecar_json) ||
      Number(firstPlayForm.max_changed_strm_trigger) !== Number(snap.max_changed_strm_trigger) ||
      Number(firstPlayForm.max_batch_items) !== Number(snap.max_batch_items) ||
      Number(firstPlayForm.delay_seconds) !== Number(snap.delay_seconds) ||
      Number(firstPlayForm.interval_115_seconds) !== Number(snap.interval_115_seconds) ||
      Number(firstPlayForm.interval_other_seconds) !== Number(snap.interval_other_seconds)
    )
  }

  async function loadFirstPlayConfig(options?: { forceHydrate?: boolean }) {
    try {
      const res = await fetchPlaybackFirstPlayConfig()
      const shouldHydrate = !firstPlayLoaded.value || Boolean(options?.forceHydrate) || !isFirstPlayFormDirty()
      firstPlayServerSnapshot.value = { ...res }
      if (shouldHydrate) {
        firstPlayForm.mediainfo_preprobe_enabled = Boolean(res.mediainfo_preprobe_enabled)
        firstPlayForm.dl2_prewarm_enabled = Boolean(res.dl2_prewarm_enabled)
        firstPlayForm.max_changed_strm_trigger = Number(res.max_changed_strm_trigger)
        firstPlayForm.max_batch_items = Number(res.max_batch_items)
        firstPlayForm.delay_seconds = Number(res.delay_seconds)
        firstPlayForm.interval_115_seconds = Number(res.interval_115_seconds)
        firstPlayForm.interval_other_seconds = Number(res.interval_other_seconds)
        firstPlayForm.write_sidecar_json = Boolean(res.write_sidecar_json)
      }
      firstPlayLoaded.value = true
    } catch {
      // ignore optional panel load error
    }
  }

  async function handleSaveAccelAndFirstPlay() {
    if (!canWrite.value || savingAccelAndFirstPlay.value) return
    const tasks: Array<Promise<boolean>> = []
    if (accelLoaded.value) {
      const payload = buildAccelSubmitPayload()
      if (!payload) return
      tasks.push(
        (async () => {
          savingAccel.value = true
          try {
            const saved = await updatePlaybackAccelConfig(payload)
            accelServerSnapshot.value = { ...saved }
            applyAccelConfigToForm(saved)
            await loadAccelStats({ forceHydrate: true })
            return true
          } catch (err) {
            toast.error(extractErrorMessage(err, '保存播放加速配置失败'))
            return false
          } finally {
            savingAccel.value = false
          }
        })(),
      )
    }
    if (firstPlayServerSnapshot.value) {
      const triggerLimit = Math.round(Number(firstPlayForm.max_changed_strm_trigger))
      const batchItems = Math.round(Number(firstPlayForm.max_batch_items))
      const delaySec = Number(firstPlayForm.delay_seconds)
      const int115 = Number(firstPlayForm.interval_115_seconds)
      const intOther = Number(firstPlayForm.interval_other_seconds)
      if (
        !Number.isFinite(triggerLimit) ||
        !Number.isFinite(batchItems) ||
        !Number.isFinite(delaySec) ||
        !Number.isFinite(int115) ||
        !Number.isFinite(intOther)
      ) {
        toast.error('请填写合法的首播预探测数字参数')
        return
      }
      tasks.push(
        (async () => {
          savingFirstPlay.value = true
          try {
            const merged: PlaybackFirstPlayConfig = {
              ...firstPlayServerSnapshot.value!,
              mediainfo_preprobe_enabled: Boolean(firstPlayForm.mediainfo_preprobe_enabled),
              dl2_prewarm_enabled: Boolean(firstPlayForm.dl2_prewarm_enabled),
              write_sidecar_json: Boolean(firstPlayForm.write_sidecar_json),
              max_changed_strm_trigger: triggerLimit,
              max_batch_items: batchItems,
              delay_seconds: delaySec,
              interval_115_seconds: int115,
              interval_other_seconds: intOther,
            }
            const saved = await updatePlaybackFirstPlayConfig(merged)
            firstPlayServerSnapshot.value = { ...saved }
            Object.assign(firstPlayForm, saved)
            return true
          } catch (err) {
            toast.error(extractErrorMessage(err, '保存首播预探测配置失败'))
            return false
          } finally {
            savingFirstPlay.value = false
          }
        })(),
      )
    }
    if (!tasks.length) return
    const results = await Promise.all(tasks)
    if (results.every(Boolean)) {
      toast.success('播放加速与首播秒开配置已全部保存')
    }
  }

  async function handleSaveFirstPlay() {
    if (!canWrite.value || !firstPlayServerSnapshot.value) return
    const triggerLimit = Math.round(Number(firstPlayForm.max_changed_strm_trigger))
    const batchItems = Math.round(Number(firstPlayForm.max_batch_items))
    const delaySec = Number(firstPlayForm.delay_seconds)
    const int115 = Number(firstPlayForm.interval_115_seconds)
    const intOther = Number(firstPlayForm.interval_other_seconds)
    if (
      !Number.isFinite(triggerLimit) ||
      !Number.isFinite(batchItems) ||
      !Number.isFinite(delaySec) ||
      !Number.isFinite(int115) ||
      !Number.isFinite(intOther)
    ) {
      toast.error('请填写合法的数字参数')
      return
    }
    savingFirstPlay.value = true
    try {
      const merged: PlaybackFirstPlayConfig = {
        ...firstPlayServerSnapshot.value,
        mediainfo_preprobe_enabled: Boolean(firstPlayForm.mediainfo_preprobe_enabled),
        dl2_prewarm_enabled: Boolean(firstPlayForm.dl2_prewarm_enabled),
        write_sidecar_json: Boolean(firstPlayForm.write_sidecar_json),
        max_changed_strm_trigger: triggerLimit,
        max_batch_items: batchItems,
        delay_seconds: delaySec,
        interval_115_seconds: int115,
        interval_other_seconds: intOther,
      }
      const saved = await updatePlaybackFirstPlayConfig(merged)
      firstPlayServerSnapshot.value = { ...saved }
      Object.assign(firstPlayForm, saved)
      toast.success('首播 MediaInfo 预探测配置已保存')
    } catch (err) {
      toast.error(extractErrorMessage(err, '保存首播预探测配置失败'))
    } finally {
      savingFirstPlay.value = false
    }
  }

  // F-039: STRM 迁移后自动巡检结果展示（供 Dl302StrmOpsPanel 渲染）
  const strmHealthResult = ref<StrmHealthCheckResult | null>(null)

  // T11: STRM 同步长任务进度条（供 Dl302Section 顶部进度条展示）
  const strmLongJob = useLongJob<any>({
    storageKey: 'dl302-strm-long-job',
    label: 'STRM 同步 / 对账',
    module: 'strm_sync',
  })

  function handleTabSelect(key: Dl302TabKey) {
    activeTab.value = key
    if (key === 'telemetry' || key === 'sessions' || key === 'quality') {
      lastAnalyticsSub.value = key
    } else if (key === 'cas' || key === 'proxy') {
      lastAdvancedSub.value = key
    }
  }

  /** 支持 /dl302?tab=xxx 深链及 v2.39.12 三路归位模式（strm / policy / analytics） */
  function applyRouteTab(val: unknown) {
    const key = String(val || '')
    const sub = String(route.query.sub || '')
    if (props.mode === 'strm') {
      activeTab.value = 'strm'
      if (STRM_SUB_KEYS.includes(sub)) selectStrmSubTab(sub as StrmSubTabKey)
      return
    }
    if (props.mode === 'analytics') {
      const target = sub === 'sessions' || sub === 'quality' || sub === 'telemetry' ? sub : lastAnalyticsSub.value
      handleTabSelect(target)
      return
    }
    if (props.mode === 'policy') {
      handleTabSelect('dl302')
      if (sub === 'edge') {
        void router.replace({ path: '/settings', query: { section: 'plugins', builtin: 'edge_gateway' } })
        return
      }
      if (sub === 'accel') {
        policySubTab.value = 'routes'
      } else if (sub === 'drives' || sub === 'drive_policies') {
        policySubTab.value = 'quark'
      } else if (POLICY_SUB_KEYS.includes(sub)) {
        policySubTab.value = sub as PolicySubTabKey
      } else if (key === 'cas' || key === 'proxy') {
        policySubTab.value = key
      } else {
        policySubTab.value = 'routes'
      }
      return
    }
    if (key === 'analytics') {
      const target = sub === 'sessions' || sub === 'quality' || sub === 'telemetry' ? sub : lastAnalyticsSub.value
      handleTabSelect(target)
      return
    }
    if (key === 'advanced') {
      const target = sub === 'proxy' || sub === 'cas' ? sub : lastAdvancedSub.value
      handleTabSelect(target)
      return
    }
    if (DL302_TAB_KEYS.includes(key) && key !== activeTab.value) handleTabSelect(key as Dl302TabKey)
  }
  watch([() => route.query.tab, () => route.query.sub], ([t]) => applyRouteTab(t))

  // 点击和地址栏导航都只在实际切换分区时加载一次。
  watch(
    () => activeTab.value === 'dl302' && props.mode === 'policy' ? policySubTab.value : activeTab.value,
    (tab) => {
      if (tab === 'cas') void loadCasEngine()
      if (tab === 'routes' || tab === 'dl302') {
        void loadAccelStats()
        void loadFirstPlayConfig()
        void loadDl2Stats()
      }
    },
  )

  // ---------------- v2.39.12 / v3.0.0: 夸克/UC 播放策略（静态文案已拆至 dl302Guides.ts） ----------------
  function applyQuarkPreset(key: QuarkPresetKey) {
    if (!canWrite.value) return
    if (key === 'lan_remux') {
      form.quark_play_mode = 'wan_streaming'
      form.quark_wan_streaming_enabled = true
      form.quark_wan_default_quality = 'super'
      form.quark_streaming_fallback = 'fallback_raw'
      form.quark_download_api = 'auto'
      form.quark_intranet_transport = 'auto'
    } else if (key === 'anti_limit_302') {
      form.quark_play_mode = 'all_streaming'
      form.quark_wan_streaming_enabled = true
      form.quark_lan_default_quality = '4k'
      form.quark_wan_default_quality = 'super'
      form.quark_streaming_fallback = 'fallback_raw'
      form.quark_download_api = 'auto'
      form.quark_intranet_transport = 'auto'
    } else {
      form.quark_play_mode = 'all_streaming'
      form.quark_wan_streaming_enabled = true
      form.quark_lan_default_quality = 'super'
      form.quark_wan_default_quality = 'high'
      form.quark_streaming_fallback = 'fallback_raw'
      form.quark_download_api = 'web'
      form.quark_intranet_transport = 'proxy'
    }
    toast.success('已套用场景预设，点击底部「保存 302 策略」即可生效')
  }

  const quarkComboDiagnostics = computed<Array<{ level: 'warn' | 'info' | 'ok'; text: string }>>(() => {
    const tips: Array<{ level: 'warn' | 'info' | 'ok'; text: string }> = []
    if (form.quark_play_mode !== 'download' && form.quark_streaming_fallback === 'strict') {
      tips.push({
        level: 'warn',
        text: '当前开启「严格仅转码」：若遇 .iso 蓝光原盘或刚转存尚未完成云端转码的新片将直接拒绝播放（确保零下载额度消耗）；追求全格式可播建议选「自动降级原画」。',
      })
    }
    if (form.quark_download_api === 'web' && form.quark_intranet_transport === 'redirect') {
      tips.push({
        level: 'warn',
        text: '已选「仅网页端」，播放链接需要登录信息。选择「只直连网盘」可能无法播放，请改用「自动」或「本机中转」。',
      })
    }
    if (form.quark_download_api === 'tv') {
      tips.push({
        level: 'info',
        text: '多人异地同时使用同一个夸克电视端账号，可能被网盘限制播放。可在「分流与风控」分配播放子号，或将获取链接的方式改为「自动」或「仅网页端」。',
      })
    }
    if (tips.length === 0) {
      tips.push({
        level: 'ok',
        text: '当前组合健康无冲突：兼顾播放稳定性与防限速体验，别忘了点击下方保存按钮生效。',
      })
    }
    return tips
  })

  const loading = ref(false)
  const drivers = ref<DL302SupportedDriver[]>([])

  const form = reactive({
    intranet_cidrs_text: '',
    auto_balance: false,
    cas_root_dir: '',
    cas_workers: 4,
    copy_download_mode: '0' as '0' | '1',
    dl2_strm_drives: ['cloud189'] as string[],
    quark_download_api: 'auto' as 'auto' | 'tv' | 'web',
    quark_intranet_transport: 'auto' as 'auto' | 'redirect' | 'proxy',
    pan123_transport: 'redirect' as 'redirect' | 'proxy' | 'wan_proxy',
    pan123_ephemeral_play_mode: 'off' as 'auto_on_50006' | 'always' | 'off',
    guangya_transport: 'auto' as 'auto' | 'redirect' | 'proxy',
    quark_play_mode: 'download' as 'all_streaming' | 'wan_streaming' | 'download',
    quark_wan_streaming_enabled: false,
    quark_lan_default_quality: '4k' as '4k' | 'super' | 'high' | 'low',
    quark_wan_default_quality: 'super' as '4k' | 'super' | 'high' | 'low',
    quark_streaming_fallback: 'fallback_raw' as 'fallback_raw' | 'strict',
    quark_m3u8_policy: 'auto' as 'auto' | 'allow' | 'fallback_raw',
    dl2_url_token: '',
    strm_enabled: true,
    strm_mode: 'independent' as 'auto' | 'independent',
    strm_layout: 'account' as 'account' | 'flat',
    strm_root_dir: '/strm',
    strm_prefix_url: '',
    strm_include_cas_root_dir: false,
    strm_embed_fid_anchor: true,
    strm_sidecar_mode: 'incremental_subtitle' as 'off' | 'incremental_subtitle' | 'manual_full',
    strm_mirror_sidecars: false,
    strm_auto_refresh_media: true,
    strm_source_priority: 'video_first' as 'video_first' | 'cas_first',
  })

  const showDl2UrlToken = ref(false)
  function generateDl2UrlToken() {
    const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
    const bytes = new Uint8Array(24)
    if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
      crypto.getRandomValues(bytes)
    } else {
      for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256)
    }
    form.dl2_url_token = Array.from(bytes, (b) => alphabet[b % alphabet.length]).join('')
    showDl2UrlToken.value = true
    toast.info('已生成 24 位随机 Token，请点击下方「保存 302 路由设置」使其生效')
  }
  async function copyDl2UrlToken() {
    const tok = form.dl2_url_token.trim()
    if (!tok) return
    const ok = await copyToClipboard(tok)
    if (ok) {
      toast.success('已复制播放直链 Token')
    } else {
      toast.error('复制失败，请手动选中复制')
    }
  }

  const DL2_DRIVE_OPTIONS = [
    { driveType: 'cloud189', route: '/dl2/189', mode: '302 直连', label: '天翼云盘', note: '网页登录后可直连网盘，并提前准备下一集的播放链接' },
    { driveType: '115', route: '/dl2/115', mode: '302 直连', label: '115 网盘', note: '不同播放器分别保存播放链接，减少链接失效' },
    { driveType: 'cloud139', route: '/dl2/139', mode: '302 直连', label: '中国移动云盘', note: '播放器直接从移动云盘读取影片' },
    { driveType: '123pan', route: '/dl2/123', mode: '302 直连', label: '123 云盘', note: '播放器直接从 123 云盘读取影片' },
    { driveType: 'aliyun', route: '/dl2/aliyun', mode: '302 直连', label: '阿里云盘', note: '优先使用网盘提供的播放链接，失效时尝试其他链接' },
    { driveType: 'quark', route: '/dl2/quark', mode: '电视端直连或本机中转', label: '夸克网盘', note: '已登录电视端时优先直连，外网可选清晰度。中转原画时可同时读取多个片段来提速' },
    { driveType: 'uc', route: '/dl2/uc', mode: '本机中转', label: 'UC 网盘', note: '中转时会缓存片头和片尾，加快起播和跳转' },
    { driveType: 'guangya', route: '/dl2/guangya', mode: '302 直连', label: '光鸭云盘', note: '优先直连网盘，遇到限速时可切换到本机中转加速' },
    { driveType: 'xunlei', route: '/dl2/xunlei', mode: '服务器中转', label: '迅雷网盘', note: '需要开启「允许中转」并勾选此网盘，播放会占用本机带宽' },
    { driveType: 'baidu', route: '/dl2/baidu', mode: '服务器中转', label: '百度网盘', note: '需要开启「允许中转」并勾选此网盘，播放会占用本机带宽' },
  ] as const

  const dl2Stats = ref<Dl2StatsResult | null>(null)
  const dl2Health = ref<Dl2HealthResult | null>(null)
  const dl2Warming = ref(false)

  async function loadDl2Stats() {
    try {
      dl2Stats.value = await fetchDl2Stats()
    } catch {
      // ignore optional panel load error
    }
  }

  async function handleWarmupDl2() {
    dl2Warming.value = true
    try {
      dl2Health.value = await fetchDl2Health()
      await loadDl2Stats()
      const warmedCount = (dl2Health.value.warmed_drives || []).filter((d) => d.warmed).length
      toast.success(`自研 /dl2/ 预热完成：${warmedCount} 个已配置网盘就绪（${dl2Health.value.elapsed_ms} ms）`)
    } catch (e) {
      toast.error(extractErrorMessage(e, '预热自研 /dl2/ 适配器失败'))
    } finally {
      dl2Warming.value = false
    }
  }

  function toggleDl2StrmDrive(driveType: string) {
    if (!canWrite.value) return
    const list = [...form.dl2_strm_drives]
    const idx = list.indexOf(driveType)
    if (idx >= 0) list.splice(idx, 1)
    else list.push(driveType)
    form.dl2_strm_drives = list
  }

  const strmSummary = reactive({
    enabled: false,
    mode: 'auto' as 'auto' | 'independent',
    prefix_ready: false,
    root_exists: false,
    source_account_count: 0,
    path_ready_account_count: 0,
    path_missing_account_count: 0,
    unsupported_account_count: 0,
    cookie_missing_accounts: [] as DL302SkippedAccount[],
    generated_file_count: 0,
    generated_dir_count: 0,
  })

  const savingProxy = ref(false)
  const savingDl302 = ref(false)
  const savingCas = ref(false)
  const casEngine = ref<NativeCasEngineInfo | null>(null)
  async function loadCasEngine() {
    try {
      casEngine.value = await fetchDL302CasEngine()
    } catch {
      // 忽略引擎状态查询失败，不阻断页面
    }
  }
  const savingStrm = ref(false)
  const generatingStrm = ref(false)
  const strmControlCardExpanded = ref(false)
  const strmFocusTarget = ref<{ field: 'root' | 'prefix'; seq: number } | null>(null)
  let strmFocusSeq = 0

  function expandAndFocusStrmConfig(field: 'root' | 'prefix') {
    strmControlCardExpanded.value = true
    strmFocusTarget.value = { field, seq: ++strmFocusSeq }
  }

  function guardStrmBeforeSync(): boolean {
    if (!configLoaded.value) return true
    const windowHostname = typeof window !== 'undefined' ? window.location.hostname : ''
    const check = checkStrmPreSyncGuard({
      rootDir: form.strm_root_dir,
      prefixUrl: form.strm_prefix_url,
      savedRootDir: savedStrmSnapshot.strm_root_dir,
      savedPrefixUrl: savedStrmSnapshot.strm_prefix_url,
      windowHostname,
    })
    if (!check.ok) {
      expandAndFocusStrmConfig(check.focusField)
      toast.error(check.errorMessage)
      return false
    }
    if (check.localhostWarning) {
      toast.info(check.localhostWarning)
    }
    return true
  }
  const savingSidecarPrefs = ref(false)
  const mirroringSidecars = ref(false)
  const stoppingSidecars = ref(false)
  const sidecarMirrorAccountId = ref<number | ''>('')
  const sidecarMirrorMaxFiles = ref(200)
  const sidecarMirrorCategories = ref<DL302SidecarCategory[]>(['subtitle', 'nfo', 'artwork'])
  const sidecarMirrorOverwriteExisting = ref(false)
  const sidecarMirrorStatus = ref<DL302SidecarMirrorStatus | null>(null)
  const lastSidecarMirrorResult = ref<DL302SidecarMirrorResult | null>(null)
  const enabledEmbyTargetCount = ref<number | null>(null)
  const savedStrmSnapshot = reactive({
    strm_enabled: true,
    strm_mode: 'independent' as 'auto' | 'independent',
    strm_layout: 'account' as 'account' | 'flat',
    strm_root_dir: '/strm',
    strm_prefix_url: '',
    strm_include_cas_root_dir: false,
    strm_embed_fid_anchor: true,
    strm_sidecar_mode: 'incremental_subtitle' as 'off' | 'incremental_subtitle' | 'manual_full',
    strm_auto_refresh_media: true,
    strm_source_priority: 'video_first' as 'video_first' | 'cas_first',
  })
  const lastStrmSaveTriggeredRebuild = ref(false)
  let sidecarPollTimer: ReturnType<typeof setTimeout> | null = null
  let sidecarPollAbortController: AbortController | null = null
  let sidecarPollInFlight = false

  function toggleSidecarCategory(category: DL302SidecarCategory) {
    if (!canWrite.value || mirroringSidecars.value || savingSidecarPrefs.value) return
    const next = [...sidecarMirrorCategories.value]
    const idx = next.indexOf(category)
    if (idx >= 0) {
      if (next.length <= 1) {
        toast.info('至少需保留一种伴随文件类型')
        return
      }
      next.splice(idx, 1)
    } else {
      next.push(category)
    }
    const ordered: DL302SidecarCategory[] = (['subtitle', 'nfo', 'artwork'] as const).filter((c) => next.includes(c))
    sidecarMirrorCategories.value = ordered
    void saveSidecarPrefs({ strm_sidecar_categories: ordered })
  }

  async function saveSidecarPrefs(patch: {
    strm_sidecar_mode?: 'off' | 'incremental_subtitle' | 'manual_full'
    strm_mirror_sidecars?: boolean
    strm_sidecar_categories?: DL302SidecarCategory[]
    strm_sidecar_max_files?: number
    strm_sidecar_overwrite_existing?: boolean
  }) {
    if (!canWrite.value) return false
    const prevMode = form.strm_sidecar_mode
    const prevMirror = Boolean(form.strm_mirror_sidecars)
    const prevCategories = [...sidecarMirrorCategories.value]
    const prevMaxFiles = Number(sidecarMirrorMaxFiles.value) || 200
    const prevOverwrite = Boolean(sidecarMirrorOverwriteExisting.value)

    const nextMode: 'off' | 'incremental_subtitle' | 'manual_full' =
      patch.strm_sidecar_mode !== undefined
        ? patch.strm_sidecar_mode
        : patch.strm_mirror_sidecars !== undefined
          ? (patch.strm_mirror_sidecars ? 'incremental_subtitle' : 'off')
          : prevMode
    const nextMirror = nextMode !== 'off'
    const nextCategories =
      patch.strm_sidecar_categories && patch.strm_sidecar_categories.length > 0
        ? [...patch.strm_sidecar_categories]
        : prevCategories
    const nextMaxFiles = Math.max(
      10,
      Math.min(2000, Math.round(Number(patch.strm_sidecar_max_files ?? prevMaxFiles) || 200)),
    )
    const nextOverwrite =
      patch.strm_sidecar_overwrite_existing !== undefined
        ? Boolean(patch.strm_sidecar_overwrite_existing)
        : prevOverwrite

    form.strm_sidecar_mode = nextMode
    form.strm_mirror_sidecars = nextMirror
    sidecarMirrorCategories.value = nextCategories
    sidecarMirrorMaxFiles.value = nextMaxFiles
    sidecarMirrorOverwriteExisting.value = nextOverwrite

    savingSidecarPrefs.value = true
    try {
      const data = await patchDL302Config({
        strm_sidecar_mode: nextMode,
        strm_mirror_sidecars: nextMirror,
        strm_sidecar_categories: nextCategories,
        strm_sidecar_max_files: nextMaxFiles,
        strm_sidecar_overwrite_existing: nextOverwrite,
      })
      applyConfig(data)
      if (patch.strm_sidecar_mode !== undefined || patch.strm_mirror_sidecars !== undefined) {
        if (nextMode === 'incremental_subtitle') {
          toast.success('已设为「仅新入库增量拉外挂字幕」（不扫老库、不拉海报）')
        } else if (nextMode === 'manual_full') {
          toast.success('已设为「手动全量补扫」模式')
        } else {
          toast.success('已关闭外挂字幕与伴随文件镜像')
        }
      }
      return true
    } catch (e) {
      form.strm_sidecar_mode = prevMode
      form.strm_mirror_sidecars = prevMirror
      sidecarMirrorCategories.value = prevCategories
      sidecarMirrorMaxFiles.value = prevMaxFiles
      sidecarMirrorOverwriteExisting.value = prevOverwrite
      toast.error(extractErrorMessage(e, '保存外挂字幕与伴随模式失败'))
      return false
    } finally {
      savingSidecarPrefs.value = false
    }
  }

  function clearSidecarMirrorResult() {
    lastSidecarMirrorResult.value = null
  }

  function stopSidecarPoll() {
    if (sidecarPollTimer) {
      clearTimeout(sidecarPollTimer)
      sidecarPollTimer = null
    }
    if (sidecarPollAbortController) {
      sidecarPollAbortController.abort()
      sidecarPollAbortController = null
    }
  }

  async function loadEnabledEmbyTargetCount() {
    try {
      const list = await fetchMediaTargets()
      enabledEmbyTargetCount.value = list.filter((t) => t.enabled && t.kind === 'emby').length
    } catch {
      // ignore optional check failure
    }
  }

  async function pollSidecarMirrorStatus(notifyOnFinish = false) {
    if (sidecarPollInFlight || strmJobDisposed) return
    sidecarPollInFlight = true
    const ctrl = new AbortController()
    sidecarPollAbortController = ctrl
    try {
      const st = await fetchDL302SidecarMirrorStatus(ctrl.signal)
      if (strmJobDisposed) return
      sidecarMirrorStatus.value = st
      if (st.last_result) {
        lastSidecarMirrorResult.value = st.last_result
      }
      if (st.running) {
        mirroringSidecars.value = true
        if (sidecarPollTimer) {
          clearTimeout(sidecarPollTimer)
          sidecarPollTimer = null
        }
        sidecarPollTimer = setTimeout(() => {
          void pollSidecarMirrorStatus(true)
        }, 1200)
      } else {
        if (sidecarPollTimer) {
          clearTimeout(sidecarPollTimer)
          sidecarPollTimer = null
        }
        mirroringSidecars.value = false
        stoppingSidecars.value = false
        if (notifyOnFinish && st.last_result) {
          const r = st.last_result
          if (r.stopped) {
            toast.info('伴随元数据镜像已安全停止', { description: r.message })
          } else if (!r.ok || (r.failed_files ?? 0) > 0 || (r.skipped_circuit_break ?? 0) > 0) {
            toast.info('伴随元数据镜像已结束（存在部分失败或熔断跳过）', { description: r.message })
          } else {
            toast.success('伴随元数据镜像完成', { description: r.message })
          }
        }
      }
    } catch {
      if (strmJobDisposed) return
      if (sidecarPollTimer) {
        clearTimeout(sidecarPollTimer)
        sidecarPollTimer = null
      }
      mirroringSidecars.value = false
      stoppingSidecars.value = false
    } finally {
      if (sidecarPollAbortController === ctrl) {
        sidecarPollAbortController = null
      }
      sidecarPollInFlight = false
    }
  }

  // --- Proxy Targets ---
  const PROXY_TYPE_OPTIONS = [
    { value: 'fnos', label: '飞牛影视' },
    { value: 'emby', label: 'Emby' },
    { value: 'jellyfin', label: 'Jellyfin' },
    { value: 'generic', label: '通用透传' },
  ] as const
  const proxyTargets = ref<(ProxyTarget & { _key: number; _bypass_cidrs_text: string })[]>([])
  const reverseProxyStatus = ref<ReverseProxyStatus | null>(null)
  const reloadingReverseProxy = ref(false)
  let proxyTargetKeySeq = 0

  async function loadReverseProxyStatus() {
    try {
      reverseProxyStatus.value = await fetchDl2ReverseProxyStatus()
    } catch {
      // ignore silent status fetch failure
    }
  }

  async function reloadReverseProxyNow() {
    if (!canWrite.value) return
    reloadingReverseProxy.value = true
    try {
      reverseProxyStatus.value = await reloadDl2ReverseProxy()
      if (reverseProxyStatus.value?.running) {
        toast.success('反代监听器已热重载并运行中')
      } else {
        toast.success(reverseProxyStatus.value?.note || '已触发反代热重载')
      }
    } catch (e) {
      toast.error(extractErrorMessage(e, '热重载反代失败'))
    } finally {
      reloadingReverseProxy.value = false
    }
  }

  function addProxyTarget(preset?: { name?: string; type?: string; target_url?: string }) {
    const usedPorts = new Set(proxyTargets.value.map((t) => String(t.listen_addr || '').trim()))
    let port = 8097
    while (usedPorts.has(`:${port}`) && port < 8120) port += 1
    const rawType = String(preset?.type || 'emby').toLowerCase()
    const mappedType = rawType === 'fnv' ? 'fnv' : rawType === 'jellyfin' ? 'jellyfin' : 'emby'
    proxyTargets.value.push({
      id: '',
      name: preset?.name ? `${preset.name} 302 反代` : 'Emby 302 反代',
      type: mappedType as ProxyTarget['type'],
      target_url: preset?.target_url || '',
      listen_addr: `:${port}`,
      path_offset: 0,
      strm_path_map: '',
      rewrite_playback_info: true,
      bypass_intranet: false,
      bypass_cidrs: [],
      _bypass_cidrs_text: '',
      block_download_endpoints: false,
      enabled: true,
      _key: ++proxyTargetKeySeq,
    })
  }

  function removeProxyTarget(index: number) {
    proxyTargets.value.splice(index, 1)
  }

  const savedProxySnapshot = ref('')
  const savedRoutesSnapshot = ref('')
  const savedStrmMirrorSidecars = ref(false)

  function buildProxySnapshot(): string {
    return JSON.stringify({
      intranet_cidrs_text: form.intranet_cidrs_text,
      targets: proxyTargets.value.map((t) => ({
        name: t.name,
        type: t.type,
        target_url: t.target_url,
        listen_addr: t.listen_addr,
        path_offset: Number(t.path_offset || 0),
        strm_path_map: String(t.strm_path_map || ''),
        rewrite_playback_info: Boolean(t.rewrite_playback_info),
        bypass_intranet: Boolean(t.bypass_intranet),
        _bypass_cidrs_text: String(t._bypass_cidrs_text || ''),
        block_download_endpoints: Boolean(t.block_download_endpoints),
        enabled: Boolean(t.enabled),
      })),
    })
  }

  function buildRoutesSnapshot(): string {
    return JSON.stringify({
      auto_balance: Boolean(form.auto_balance),
      cas_root_dir: String(form.cas_root_dir || ''),
      cas_workers: Number(form.cas_workers || 4),
      copy_download_mode: form.copy_download_mode,
      dl2_strm_drives: [...form.dl2_strm_drives].sort(),
      pan123_transport: form.pan123_transport,
      pan123_ephemeral_play_mode: form.pan123_ephemeral_play_mode,
      guangya_transport: form.guangya_transport,
      quark_download_api: form.quark_download_api,
      quark_intranet_transport: form.quark_intranet_transport,
      quark_play_mode: form.quark_play_mode,
      quark_wan_streaming_enabled: Boolean(form.quark_wan_streaming_enabled),
      quark_lan_default_quality: form.quark_lan_default_quality,
      quark_wan_default_quality: form.quark_wan_default_quality,
      quark_streaming_fallback: form.quark_streaming_fallback,
      quark_m3u8_policy: form.quark_m3u8_policy,
      dl2_url_token: form.dl2_url_token,
    })
  }

  function isStrmFormDirty(): boolean {
    if (!configLoaded.value) return false
    return (
      Boolean(form.strm_enabled) !== Boolean(savedStrmSnapshot.strm_enabled) ||
      form.strm_mode !== savedStrmSnapshot.strm_mode ||
      form.strm_layout !== savedStrmSnapshot.strm_layout ||
      (form.strm_root_dir.trim() || '/strm') !== (savedStrmSnapshot.strm_root_dir.trim() || '/strm') ||
      form.strm_prefix_url.trim() !== savedStrmSnapshot.strm_prefix_url.trim() ||
      Boolean(form.strm_include_cas_root_dir) !== Boolean(savedStrmSnapshot.strm_include_cas_root_dir) ||
      Boolean(form.strm_embed_fid_anchor) !== Boolean(savedStrmSnapshot.strm_embed_fid_anchor) ||
      form.strm_sidecar_mode !== savedStrmSnapshot.strm_sidecar_mode ||
      Boolean(form.strm_mirror_sidecars) !== Boolean(savedStrmMirrorSidecars.value) ||
      Boolean(form.strm_auto_refresh_media) !== Boolean(savedStrmSnapshot.strm_auto_refresh_media) ||
      form.strm_source_priority !== savedStrmSnapshot.strm_source_priority
    )
  }

  type SubPanelDirtyEntry = {
    isDirty: () => boolean
    discard?: () => void
  }
  const subPanelDirtyEntries = ref<Map<symbol, SubPanelDirtyEntry>>(new Map())

  function registerSubPanelDirty(entry: SubPanelDirtyEntry): () => void {
    const token = Symbol('dl302-sub-dirty')
    const next = new Map(subPanelDirtyEntries.value)
    next.set(token, entry)
    subPanelDirtyEntries.value = next
    return () => {
      const cur = new Map(subPanelDirtyEntries.value)
      cur.delete(token)
      subPanelDirtyEntries.value = cur
    }
  }

  const lastLoadedConfig = ref<DL302Config | null>(null)

  function discardUnsavedChanges(): void {
    for (const entry of subPanelDirtyEntries.value.values()) {
      try {
        if (entry.isDirty()) {
          entry.discard?.()
        }
      } catch {
        // ignore child discard error
      }
    }
    if (accelServerSnapshot.value) {
      applyAccelConfigToForm(accelServerSnapshot.value)
    }
    if (firstPlayServerSnapshot.value) {
      Object.assign(firstPlayForm, firstPlayServerSnapshot.value)
    }
    if (lastLoadedConfig.value) {
      applyConfig(JSON.parse(JSON.stringify(lastLoadedConfig.value)))
    }
  }

  const hasUnsavedChanges = computed(() => {
    for (const entry of subPanelDirtyEntries.value.values()) {
      if (entry.isDirty()) return true
    }
    if (!configLoaded.value) return false
    if (isAccelFormDirty() || isFirstPlayFormDirty()) return true
    if (savedRoutesSnapshot.value && buildRoutesSnapshot() !== savedRoutesSnapshot.value) return true
    if (savedProxySnapshot.value && buildProxySnapshot() !== savedProxySnapshot.value) return true
    if (isStrmFormDirty()) return true
    return false
  })

  const casSubmitting = reactive<Record<number, boolean>>({})
  const casActionLoading = reactive<Record<string, boolean>>({})

  const taskDialog = reactive({ open: false, accountId: 0, accountName: '' })
  const fastComputeDialog = reactive({
    open: false,
    account: null as DL302SupportedAccount | null,
    forceRehash: false,
  })

  let pollTimer: number | null = null
  let pollInFlight = false
  let pollDelayMs = 3000
  let pollSession = 0

  // 第十区 D-9/D-10：追踪已落库 302 路由网盘集合与播放 Token，变更保存后提示一键零风控后台更新存量 .strm
  const savedDl2StrmDrives = ref<string[]>([])
  const configLoaded = ref(false)
  const savedDl2UrlToken = ref<string>('')
  const pendingStrmRewriteHint = ref<{
    reason: string
    changedDrives: boolean
    changedToken: boolean
  } | null>(null)

  function dismissStrmRewriteHint() {
    pendingStrmRewriteHint.value = null
  }

  function applyConfig(data: DL302Config) {
    lastLoadedConfig.value = JSON.parse(JSON.stringify(data))
    configLoaded.value = true
    form.intranet_cidrs_text = Array.isArray(data.intranet_cidrs) ? data.intranet_cidrs.filter(Boolean).join('\n') : ''
    form.auto_balance = Boolean(data.auto_balance)
    form.cas_root_dir = String(data.cas_root_dir || '')
    form.cas_workers = Number(data.cas_workers) > 0 ? Number(data.cas_workers) : 4
    form.copy_download_mode = data.copy_download_mode === '1' ? '1' : '0'
    form.dl2_strm_drives = Array.isArray(data.dl2_strm_drives)
      ? [...data.dl2_strm_drives]
      : ['cloud189', '115', 'cloud139', '123pan', 'aliyun', 'quark', 'uc', 'guangya']
    savedDl2StrmDrives.value = [...form.dl2_strm_drives].sort()
    form.quark_download_api =
      data.quark_download_api === 'tv' || data.quark_download_api === 'web'
        ? data.quark_download_api
        : 'auto'
    form.quark_intranet_transport =
      data.quark_intranet_transport === 'redirect' || data.quark_intranet_transport === 'proxy'
        ? data.quark_intranet_transport
        : 'auto'
    form.pan123_transport =
      data.pan123_transport === 'redirect' || data.pan123_transport === 'proxy' || data.pan123_transport === 'wan_proxy'
        ? data.pan123_transport
        : 'redirect'
    form.pan123_ephemeral_play_mode =
      data.pan123_ephemeral_play_mode === 'always' || data.pan123_ephemeral_play_mode === 'auto_on_50006'
        ? data.pan123_ephemeral_play_mode
        : 'off'
    form.guangya_transport =
      data.guangya_transport === 'redirect' || data.guangya_transport === 'proxy' || data.guangya_transport === 'auto'
        ? data.guangya_transport
        : 'auto'
    form.quark_wan_streaming_enabled = Boolean(data.quark_wan_streaming_enabled)
    form.quark_play_mode =
      data.quark_play_mode === 'all_streaming' || data.quark_play_mode === 'wan_streaming' || data.quark_play_mode === 'download'
        ? data.quark_play_mode
        : form.quark_wan_streaming_enabled
          ? 'wan_streaming'
          : 'download'
    form.quark_lan_default_quality =
      data.quark_lan_default_quality === 'super'
      || data.quark_lan_default_quality === 'high'
      || data.quark_lan_default_quality === 'low'
        ? data.quark_lan_default_quality
        : '4k'
    form.quark_wan_default_quality =
      data.quark_wan_default_quality === '4k'
      || data.quark_wan_default_quality === 'high'
      || data.quark_wan_default_quality === 'low'
        ? data.quark_wan_default_quality
        : 'super'
    form.quark_streaming_fallback = data.quark_streaming_fallback === 'strict' ? 'strict' : 'fallback_raw'
    form.quark_m3u8_policy =
      data.quark_m3u8_policy === 'allow' || data.quark_m3u8_policy === 'fallback_raw'
        ? data.quark_m3u8_policy
        : 'auto'
    form.dl2_url_token = String(data.dl2_url_token || '')
    savedDl2UrlToken.value = form.dl2_url_token.trim()
    form.strm_enabled = Boolean(data.strm_enabled)
    form.strm_mode = data.strm_mode === 'auto' ? 'auto' : 'independent'
    form.strm_layout = data.strm_layout === 'flat' ? 'flat' : 'account'
    form.strm_root_dir = String(data.strm_root_dir || '/strm')
    form.strm_prefix_url = String(data.strm_prefix_url || '')
    form.strm_include_cas_root_dir = Boolean(data.strm_include_cas_root_dir)
    form.strm_embed_fid_anchor = Boolean(data.strm_embed_fid_anchor)
    form.strm_sidecar_mode =
      data.strm_sidecar_mode === 'off' ||
      data.strm_sidecar_mode === 'incremental_subtitle' ||
      data.strm_sidecar_mode === 'manual_full'
        ? data.strm_sidecar_mode
        : data.strm_mirror_sidecars
          ? 'incremental_subtitle'
          : 'off'
    form.strm_mirror_sidecars = form.strm_sidecar_mode !== 'off'
    if (Array.isArray(data.strm_sidecar_categories) && data.strm_sidecar_categories.length > 0) {
      const valid = (['subtitle', 'nfo', 'artwork'] as const).filter((c) =>
        data.strm_sidecar_categories?.includes(c),
      )
      sidecarMirrorCategories.value = valid.length > 0 ? valid : ['subtitle', 'nfo', 'artwork']
    }
    if (data.strm_sidecar_max_files != null && Number.isFinite(Number(data.strm_sidecar_max_files))) {
      sidecarMirrorMaxFiles.value = Math.max(10, Math.min(2000, Math.round(Number(data.strm_sidecar_max_files))))
    }
    if (data.strm_sidecar_overwrite_existing !== undefined) {
      sidecarMirrorOverwriteExisting.value = Boolean(data.strm_sidecar_overwrite_existing)
    }
    form.strm_auto_refresh_media = Boolean(data.strm_auto_refresh_media)
    form.strm_source_priority = data.strm_source_priority === 'cas_first' ? 'cas_first' : 'video_first'
    savedStrmSnapshot.strm_enabled = form.strm_enabled
    savedStrmSnapshot.strm_mode = form.strm_mode
    savedStrmSnapshot.strm_layout = form.strm_layout
    savedStrmSnapshot.strm_root_dir = form.strm_root_dir
    savedStrmSnapshot.strm_prefix_url = form.strm_prefix_url
    savedStrmSnapshot.strm_include_cas_root_dir = form.strm_include_cas_root_dir
    savedStrmSnapshot.strm_embed_fid_anchor = form.strm_embed_fid_anchor
    savedStrmSnapshot.strm_sidecar_mode = form.strm_sidecar_mode
    savedStrmSnapshot.strm_auto_refresh_media = form.strm_auto_refresh_media
    savedStrmSnapshot.strm_source_priority = form.strm_source_priority
    const s = data.strm_summary
    strmSummary.enabled = Boolean(s?.enabled)
    strmSummary.mode = s?.mode === 'independent' ? 'independent' : 'auto'
    strmSummary.prefix_ready = Boolean(s?.prefix_ready)
    strmSummary.root_exists = Boolean(s?.root_exists)
    strmSummary.source_account_count = Number(s?.source_account_count || 0)
    strmSummary.path_ready_account_count = Number(s?.path_ready_account_count || 0)
    strmSummary.path_missing_account_count = Number(s?.path_missing_account_count || 0)
    strmSummary.unsupported_account_count = Number(s?.unsupported_account_count || 0)
    strmSummary.cookie_missing_accounts = Array.isArray(s?.cookie_missing_accounts) ? s.cookie_missing_accounts : []
    strmSummary.generated_file_count = Number(s?.generated_file_count || 0)
    strmSummary.generated_dir_count = Number(s?.generated_dir_count || 0)
    // proxy targets
    if (Array.isArray(data.proxy_targets)) {
      proxyTargets.value = data.proxy_targets.map((t) => {
        const bypassCidrs = Array.isArray(t.bypass_cidrs) ? t.bypass_cidrs.map((c) => String(c || '').trim()).filter(Boolean) : []
        return {
          ...t,
          strm_path_map: String(t.strm_path_map || ''),
          rewrite_playback_info: t.rewrite_playback_info !== false,
          bypass_intranet: Boolean(t.bypass_intranet),
          bypass_cidrs: bypassCidrs,
          _bypass_cidrs_text: bypassCidrs.join('\n'),
          block_download_endpoints: Boolean(t.block_download_endpoints),
          _key: ++proxyTargetKeySeq,
        }
      })
    }
    savedRoutesSnapshot.value = buildRoutesSnapshot()
    savedProxySnapshot.value = buildProxySnapshot()
    savedStrmMirrorSidecars.value = Boolean(form.strm_mirror_sidecars)
  }

  async function loadPage() {
    if (props.mode === 'analytics') {
      stopPoller()
      loading.value = false
      return
    }
    stopPoller()
    loading.value = true
    try {
      // v2.46.2: allSettled 防单个子接口慢/超时连坐整个配置页空白
      const [driverRes, configRes] = await Promise.allSettled([
        fetchDL302SupportedDrivers(),
        fetchDL302Config(),
      ])
      if (driverRes.status === 'fulfilled') {
        drivers.value = driverRes.value
      } else {
        toast.error(extractErrorMessage(driverRes.reason, '加载网盘驱动列表失败'))
      }
      if (configRes.status === 'fulfilled') {
        applyConfig(configRes.value)
      } else {
        toast.error(extractErrorMessage(configRes.reason, '加载 302 配置失败'))
      }
      if (props.mode === 'policy' || props.mode === 'full') {
        void loadReverseProxyStatus()
      }
      startPoller()
    } finally {
      loading.value = false
    }
  }

  async function refreshConfig() {
    try {
      applyConfig(await fetchDL302Config())
    } catch {
      // ignore
    }
  }

  // --- CAS driver helpers ---
  function flattenAccounts(): DL302SupportedAccount[] {
    return drivers.value.flatMap((d) => d.accounts || [])
  }
  function currentTask(account: DL302SupportedAccount): DL302CASTask | null {
    return account.cas_task || null
  }
  function updateAccountTask(accountId: number, task: DL302CASTask | null) {
    for (const driver of drivers.value) {
      const account = (driver.accounts || []).find((a) => a.account_id === accountId)
      if (account) {
        account.cas_task = task
        return
      }
    }
  }

  // --- polling running tasks (account cards) ---
  function nextPollDelay(elapsedMs: number, failed: boolean) {
    if (failed) return 8000
    if (elapsedMs > 2500) return 8000
    if (elapsedMs > 1500) return 5000
    if (elapsedMs > 800) return 5000
    return 3000
  }

  function clearPollerTimer() {
    if (pollTimer !== null) {
      window.clearTimeout(pollTimer)
      pollTimer = null
    }
  }

  function startPoller() {
    if (!flattenAccounts().some((a) => isTaskActive(currentTask(a)?.status))) {
      stopPoller()
      return
    }
    pollSession += 1
    pollDelayMs = 3000
    scheduleNextPoll(0, pollSession)
  }

  function stopPoller() {
    pollSession += 1
    clearPollerTimer()
    pollInFlight = false
    pollDelayMs = 3000
  }

  function scheduleNextPoll(delayMs: number, session = pollSession) {
    clearPollerTimer()
    if (session !== pollSession) return
    pollTimer = window.setTimeout(async () => {
      if (session !== pollSession) return
      if (pollInFlight) {
        scheduleNextPoll(Math.max(pollDelayMs, 5000), session)
        return
      }

      pollInFlight = true
      const startedAt = Date.now()
      let failed = false
      let shouldContinue = false

      try {
        shouldContinue = await pollRunningOnce(session)
      } catch {
        failed = true
        shouldContinue = true
      } finally {
        pollInFlight = false
        if (session !== pollSession) return
        if (!shouldContinue) {
          stopPoller()
          return
        }
        pollDelayMs = nextPollDelay(Date.now() - startedAt, failed)
        scheduleNextPoll(pollDelayMs, session)
      }
    }, delayMs)
  }

  async function pollRunningOnce(session: number) {
    const targets = flattenAccounts().filter((a) => isTaskActive(currentTask(a)?.status))
    if (!targets.length) {
      return false
    }
    await Promise.all(
      targets.map(async (a) => {
        const task = currentTask(a)
        if (!task?.task_id) return
        try {
          const latest = await fetchDL302CasTask(task.task_id)
          if (session !== pollSession) return
          updateAccountTask(a.account_id, latest)
        } catch {
          // ignore during polling
        }
      }),
    )
    if (session !== pollSession) return false
    return flattenAccounts().some((a) => isTaskActive(currentTask(a)?.status))
  }

  // --- CAS actions ---
  function handleGenerateCas(account: DL302SupportedAccount) {
    if (!canWrite.value || !canGenerateCas(account)) return
    fastComputeDialog.account = account
    fastComputeDialog.forceRehash = false
    fastComputeDialog.open = true
  }
  async function doGenerate(
    account: DL302SupportedAccount,
    fastCompute: boolean,
    scope?: { base_path?: string; dir_paths?: string[]; file_paths?: string[] },
  ) {
    casSubmitting[account.account_id] = true
    try {
      const payload: {
        fast_compute: boolean
        base_path?: string
        dir_paths?: string[]
        file_paths?: string[]
      } = { fast_compute: fastCompute }
      if (scope?.base_path) payload.base_path = scope.base_path
      if (scope?.dir_paths?.length) payload.dir_paths = scope.dir_paths
      if (scope?.file_paths?.length) payload.file_paths = scope.file_paths
      const result = await submitDL302CasTask(account.account_id, payload)
      updateAccountTask(account.account_id, result.task)
      toast.success(result.message || '秒传任务已提交')
      startPoller()
    } catch (e) {
      toast.error(extractErrorMessage(e, '提交秒传任务失败'))
    } finally {
      casSubmitting[account.account_id] = false
    }
  }

  // v2.35.0: 单作品/指定路径范围 CAS 提交弹窗
  const scopedCasDialog = reactive({
    open: false,
    account: null as DL302SupportedAccount | null,
    dirPathsText: '',
    filePathsText: '',
    fastCompute: true,
    forceRehash: false,
  })

  function openScopedCasDialog(account: DL302SupportedAccount) {
    if (!canWrite.value || !canGenerateCas(account)) return
    scopedCasDialog.account = account
    scopedCasDialog.dirPathsText = ''
    scopedCasDialog.filePathsText = ''
    scopedCasDialog.fastCompute = true
    scopedCasDialog.forceRehash = false
    scopedCasDialog.open = true
  }

  function submitScopedCas() {
    const account = scopedCasDialog.account
    if (!account) return
    const dirPaths = scopedCasDialog.dirPathsText
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean)
    const filePaths = scopedCasDialog.filePathsText
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean)
    if (!dirPaths.length && !filePaths.length) {
      toast.error('请至少填写一个作品目录路径或单个文件路径')
      return
    }
    const fastCompute = !scopedCasDialog.forceRehash
    scopedCasDialog.open = false
    scopedCasDialog.account = null
    scopedCasDialog.forceRehash = false
    void doGenerate(account, fastCompute, {
      dir_paths: dirPaths,
      file_paths: filePaths,
    })
  }
  function confirmFastCompute(fastCompute?: boolean) {
    const account = fastComputeDialog.account
    const resolvedFastCompute =
      typeof fastCompute === 'boolean' ? fastCompute : !fastComputeDialog.forceRehash
    fastComputeDialog.open = false
    fastComputeDialog.account = null
    fastComputeDialog.forceRehash = false
    if (account) void doGenerate(account, resolvedFastCompute)
  }

  async function runTaskAction(
    account: DL302SupportedAccount,
    action: 'pause' | 'resume' | 'cancel',
  ) {
    const task = currentTask(account)
    if (!task?.task_id || !canWrite.value) return
    casActionLoading[task.task_id] = true
    try {
      let latest: DL302CASTask
      if (action === 'pause') latest = await pauseDL302CasTask(task.task_id)
      else if (action === 'resume') latest = await resumeDL302CasTask(task.task_id)
      else latest = await cancelDL302CasTask(task.task_id)
      updateAccountTask(account.account_id, latest)
      toast.success(action === 'pause' ? '已请求暂停' : action === 'resume' ? '任务已继续' : '任务已停止')
      startPoller()
    } catch (e) {
      toast.error(extractErrorMessage(e, '操作失败'))
    } finally {
      casActionLoading[task.task_id] = false
    }
  }

  function openTaskDialog(account: DL302SupportedAccount) {
    taskDialog.accountId = account.account_id
    taskDialog.accountName = account.account_name
    taskDialog.open = true
  }

  // --- section saves ---
  async function saveProxy() {
    if (!canWrite.value || !configLoaded.value) return
    savingProxy.value = true
    try {
      const targets = proxyTargets.value.map(({ _key, _bypass_cidrs_text, ...rest }) => {
        const rawOff = (rest.path_offset as unknown) === '' || rest.path_offset === null || rest.path_offset === undefined
          ? 0
          : Number(rest.path_offset)
        return {
          ...rest,
          path_offset: Number.isFinite(rawOff) ? Math.trunc(rawOff) : 0,
          bypass_intranet: Boolean(rest.bypass_intranet),
          bypass_cidrs: parseCIDRText(_bypass_cidrs_text) || [],
          block_download_endpoints: Boolean(rest.block_download_endpoints),
        }
      })
      const data = await patchDL302Config({
        intranet_cidrs: parseCIDRText(form.intranet_cidrs_text),
        proxy_targets: targets.length > 0 ? targets as any : null,
      })
      applyConfig(data)
      await loadReverseProxyStatus()
      toast.success('反代设置已保存并触发监听器热重载')
    } catch (e) {
      toast.error(extractErrorMessage(e, '保存失败'))
    } finally {
      savingProxy.value = false
    }
  }
  async function saveDl302() {
    if (!canWrite.value || !configLoaded.value) return
    const prevDrivesKey = [...savedDl2StrmDrives.value].sort().join(',')
    const nextDrivesKey = [...form.dl2_strm_drives].sort().join(',')
    const prevToken = savedDl2UrlToken.value
    const nextToken = form.dl2_url_token.trim()
    const changedDrives = prevDrivesKey !== nextDrivesKey
    const changedToken = prevToken !== nextToken
    savingDl302.value = true
    try {
      const data = await patchDL302Config({
        auto_balance: Boolean(form.auto_balance),
        dl2_strm_drives: [...form.dl2_strm_drives],
        quark_download_api: form.quark_download_api,
        quark_intranet_transport: form.quark_intranet_transport,
        pan123_transport: form.pan123_transport,
        pan123_ephemeral_play_mode: form.pan123_ephemeral_play_mode,
        guangya_transport: form.guangya_transport,
        quark_play_mode: form.quark_play_mode,
        quark_wan_streaming_enabled: form.quark_play_mode !== 'download',
        quark_lan_default_quality: form.quark_lan_default_quality,
        quark_wan_default_quality: form.quark_wan_default_quality,
        quark_streaming_fallback: form.quark_streaming_fallback,
        quark_m3u8_policy: form.quark_m3u8_policy,
        dl2_url_token: nextToken,
      })
      applyConfig(data)
      await loadDl2Stats()
      if (changedDrives || changedToken) {
        const parts: string[] = []
        if (changedDrives) parts.push('302 路由网盘集合')
        if (changedToken) parts.push('播放直链访问 Token')
        pendingStrmRewriteHint.value = {
          reason: `已变更「${parts.join(' + ')}」，建议立即原地更新存量 .strm 链接（0 风控后台执行，不扫网盘、不丢 NFO/海报与 Emby 播放记录）。`,
          changedDrives,
          changedToken,
        }
        toast.success('302 与播放 Token 设置已保存', {
          description: '可点击下方「立即更新存量 .strm」在后台零风控刷新存量播放链接',
        })
      } else {
        toast.success('302 与多账号选路设置已保存（选路策略即时生效）')
      }
    } catch (e) {
      toast.error(extractErrorMessage(e, '保存失败'))
    } finally {
      savingDl302.value = false
    }
  }

  async function handleQuickRewriteExistingStrm() {
    if (!canWrite.value || strmSyncing.value) return
    strmSyncing.value = true
    strmPausing.value = false
    try {
      const job = await submitStrmSyncJob({
        mode: 'full',
        prune_orphans: false,
        refresh_first: false,
      })
      if (!job.ok) {
        strmSyncing.value = false
        toast.error(job.message || '提交存量 .strm 更新任务失败')
        return
      }
      strmSyncJob.value = job
      pendingStrmRewriteHint.value = null
      toast.info(
        job.reused
          ? '已有运行中的 STRM 同步任务，已自动接入实时进度'
          : '已启动后台存量 .strm 更新（基于本地缓存零风控覆写 URL，可切页或关闭浏览器）',
      )
      scheduleStrmJobPoll(job.job_id)
    } catch (e) {
      strmSyncing.value = false
      toast.error(extractErrorMessage(e, '启动存量 .strm 更新失败'))
    }
  }
  const legacyCasMigrating = ref(false)
  const legacyCasResult = ref<DL302CasLegacyMigrateResult | null>(null)

  async function handleLegacyCasMigrate(dryRun: boolean) {
    if (!canWrite.value) return
    legacyCasMigrating.value = true
    try {
      const res = await migrateLegacyCasx({ dry_run: dryRun, limit: 100 })
      legacyCasResult.value = res
      toast.success(dryRun ? '旧版 CASX 扫描完成' : '旧版 CASX 迁移完成', { description: res.message })
      if (!dryRun) await loadCasEngine()
    } catch (e) {
      toast.error(extractErrorMessage(e, dryRun ? '扫描旧版 CASX 失败' : '迁移旧版 CASX 失败'))
    } finally {
      legacyCasMigrating.value = false
    }
  }

  async function saveCas() {
    if (!canWrite.value || !configLoaded.value) return
    savingCas.value = true
    try {
      const data = await patchDL302Config({
        cas_root_dir: form.cas_root_dir ? form.cas_root_dir.trim() : null,
        cas_workers: Number(form.cas_workers) > 0 ? Number(form.cas_workers) : 4,
        copy_download_mode: form.copy_download_mode,
      })
      applyConfig(data)
      toast.success('秒传设置已保存')
    } catch (e) {
      toast.error(extractErrorMessage(e, '保存失败'))
    } finally {
      savingCas.value = false
    }
  }
  async function saveStrm(options?: { silent?: boolean }): Promise<boolean> {
    if (!canWrite.value || !configLoaded.value) return false
    savingStrm.value = true
    lastStrmSaveTriggeredRebuild.value = false
    try {
      const data = await patchDL302Config({
        strm_enabled: Boolean(form.strm_enabled),
        strm_mode: form.strm_mode,
        strm_layout: form.strm_layout,
        strm_root_dir: form.strm_root_dir.trim() || '/strm',
        strm_prefix_url: form.strm_prefix_url ? form.strm_prefix_url.trim() : null,
        strm_include_cas_root_dir: Boolean(form.strm_include_cas_root_dir),
        strm_sidecar_mode: form.strm_sidecar_mode,
        strm_mirror_sidecars: form.strm_sidecar_mode !== 'off',
        strm_sidecar_categories: [...sidecarMirrorCategories.value],
        strm_sidecar_max_files: Math.max(10, Math.min(2000, Math.round(Number(sidecarMirrorMaxFiles.value) || 200))),
        strm_sidecar_overwrite_existing: Boolean(sidecarMirrorOverwriteExisting.value),
        strm_auto_refresh_media: Boolean(form.strm_auto_refresh_media),
        strm_source_priority: form.strm_source_priority,
      })
      applyConfig(data)
      if (data.strm_rebuild_job_id) {
        lastStrmSaveTriggeredRebuild.value = true
        attachStrmRebuildJob(data.strm_rebuild_job_id)
        if (!options?.silent) {
          toast.info('STRM 设置已保存，正在后台 0-API 重写存量 .strm', {
            description: '无需重新请求网盘接口，可在当前页直接查看实时进度，写完后自动弹窗提醒。',
          })
        }
      } else if (!options?.silent) {
        toast.success('STRM 设置已保存')
      }
      return true
    } catch (e) {
      toast.error(extractErrorMessage(e, '保存失败'))
      return false
    } finally {
      savingStrm.value = false
    }
  }

  async function toggleStrmEnabled(nextEnabled: boolean): Promise<boolean> {
    if (!canWrite.value || !configLoaded.value || savingStrm.value) return false
    if (!nextEnabled) {
      const confirmed = await confirmDialog({
        title: '关闭全局 STRM 生成总开关？',
        description: '关闭后扫盘与整理入库将不再自动生成或维护 .strm 文件；本地已生成的 .strm 文件不会被删除。',
        confirmText: '确认关闭',
        variant: 'destructive',
      })
      if (!confirmed) return false
    }
    savingStrm.value = true
    try {
      const needAutoPrefix =
        nextEnabled
        && !savedStrmSnapshot.strm_prefix_url.trim()
        && !form.strm_prefix_url.trim()
      const autoPrefix = needAutoPrefix && typeof window !== 'undefined' ? window.location.origin : ''
      const patchPayload: Record<string, unknown> = {
        strm_enabled: nextEnabled,
      }
      if (autoPrefix) {
        patchPayload.strm_prefix_url = autoPrefix
      }
      const data = await patchDL302Config(patchPayload as any)
      // 仅更新总开关、摘要与自动补齐的前缀，避免覆盖用户在展开卡中尚未点击保存的其他草稿编辑
      form.strm_enabled = Boolean(data.strm_enabled)
      savedStrmSnapshot.strm_enabled = form.strm_enabled
      if (autoPrefix && data.strm_prefix_url) {
        form.strm_prefix_url = String(data.strm_prefix_url)
        savedStrmSnapshot.strm_prefix_url = form.strm_prefix_url
      }
      const s = data.strm_summary
      if (s) {
        strmSummary.enabled = Boolean(s.enabled)
        strmSummary.mode = s.mode === 'independent' ? 'independent' : 'auto'
        strmSummary.prefix_ready = Boolean(s.prefix_ready)
        strmSummary.root_exists = Boolean(s.root_exists)
        strmSummary.source_account_count = Number(s.source_account_count || 0)
        strmSummary.path_ready_account_count = Number(s.path_ready_account_count || 0)
        strmSummary.path_missing_account_count = Number(s.path_missing_account_count || 0)
        strmSummary.unsupported_account_count = Number(s.unsupported_account_count || 0)
        strmSummary.cookie_missing_accounts = Array.isArray(s.cookie_missing_accounts) ? s.cookie_missing_accounts : []
        strmSummary.generated_file_count = Number(s.generated_file_count || 0)
        strmSummary.generated_dir_count = Number(s.generated_dir_count || 0)
      }
      if (data.strm_rebuild_job_id) {
        attachStrmRebuildJob(data.strm_rebuild_job_id)
        toast.info('已开启全局 STRM 生成，正在后台 0-API 生成 .strm', {
          description: '可在当前页查看实时进度，完成后将自动弹窗提醒。',
        })
      } else if (nextEnabled) {
        toast.success('已开启全局 STRM 生成', {
          description: '后续扫描/整理入库时将自动生成 .strm 文件，也可直接点击「全量同步」或「按本地缓存快速重写」。',
        })
      } else {
        toast.info('已关闭全局 STRM 生成总开关')
      }
      return true
    } catch (e) {
      toast.error(extractErrorMessage(e, nextEnabled ? '开启 STRM 失败' : '关闭 STRM 失败'))
      return false
    } finally {
      savingStrm.value = false
    }
  }
  async function quickEnableStrm() {
    if (!canWrite.value || !configLoaded.value || savingStrm.value) return
    savingStrm.value = true
    try {
      const autoPrefix = form.strm_prefix_url.trim() || (typeof window !== 'undefined' ? window.location.origin : '')
      const data = await patchDL302Config({
        strm_enabled: true,
        strm_mode: form.strm_mode,
        strm_layout: form.strm_layout,
        strm_root_dir: form.strm_root_dir.trim() || '/strm',
        strm_prefix_url: autoPrefix || null,
        strm_include_cas_root_dir: Boolean(form.strm_include_cas_root_dir),
        strm_sidecar_mode: form.strm_sidecar_mode,
        strm_mirror_sidecars: form.strm_sidecar_mode !== 'off',
        strm_sidecar_categories: [...sidecarMirrorCategories.value],
        strm_sidecar_max_files: Math.max(10, Math.min(2000, Math.round(Number(sidecarMirrorMaxFiles.value) || 200))),
        strm_sidecar_overwrite_existing: Boolean(sidecarMirrorOverwriteExisting.value),
        strm_auto_refresh_media: Boolean(form.strm_auto_refresh_media),
        strm_source_priority: form.strm_source_priority,
      })
      applyConfig(data)
      if (data.strm_rebuild_job_id) {
        attachStrmRebuildJob(data.strm_rebuild_job_id)
        toast.info('已开启全局 STRM 生成，正在后台 0-API 生成 .strm', {
          description: '可在当前页查看实时进度，完成后将自动弹窗提醒。',
        })
      } else {
        toast.success('已开启全局 STRM 生成', {
          description: '后续扫描/整理入库时将自动生成 .strm 文件，也可直接点击「立即生成 STRM」。',
        })
      }
    } catch (e) {
      toast.error(extractErrorMessage(e, '开启 STRM 失败'))
    } finally {
      savingStrm.value = false
    }
  }
  async function handleMirrorSidecars(dryRun = false) {
    if (!canWrite.value || mirroringSidecars.value) return
    if (sidecarMirrorCategories.value.length === 0) {
      toast.error('请至少勾选一种伴随文件类型（外挂字幕 / NFO / 海报封面）')
      return
    }
    mirroringSidecars.value = true
    stoppingSidecars.value = false
    const effMax = Math.max(10, Math.min(2000, Number(sidecarMirrorMaxFiles.value) || 200))
    const accId = strmSyncAccountId.value ? Number(strmSyncAccountId.value) : null
    try {
      const res = await runDL302SidecarMirror({
        account_id: accId,
        dry_run: dryRun,
        max_files: effMax,
        categories: [...sidecarMirrorCategories.value],
        overwrite_existing: Boolean(sidecarMirrorOverwriteExisting.value),
      })
      if (res.queued) {
        toast.info('伴随元数据镜像已转入后台异步执行', {
          description: res.message || '正在后台直连限速镜像，可通过下方进度条查看实时进度。',
        })
        void pollSidecarMirrorStatus(true)
        return
      }
      lastSidecarMirrorResult.value = res
      if (!res.ok) {
        toast.error(dryRun ? '伴随元数据镜像预演存在异常' : '伴随元数据镜像存在异常', {
          description: res.message,
        })
      } else if ((res.failed_files ?? 0) > 0) {
        toast.info('伴随元数据镜像完成（存在部分失败）', {
          description: res.message,
        })
      } else {
        toast.success(dryRun ? '伴随元数据镜像预演完成' : '伴随元数据镜像完成', {
          description: res.message,
        })
      }
      mirroringSidecars.value = false
    } catch (e) {
      toast.error(extractErrorMessage(e, '伴随元数据镜像失败'))
      mirroringSidecars.value = false
    }
  }

  async function handleStopMirrorSidecars() {
    if (!canWrite.value || stoppingSidecars.value) return
    stoppingSidecars.value = true
    try {
      const res = await stopDL302SidecarMirror()
      toast.info(res.message || '已发送安全停止信号，等待当前文件落盘后结束')
      void pollSidecarMirrorStatus(true)
    } catch (e) {
      stoppingSidecars.value = false
      toast.error(extractErrorMessage(e, '停止伴随元数据镜像失败'))
    }
  }
  async function handleGenerateStrm() {
    if (!canWrite.value) return
    if (!guardStrmBeforeSync()) return
    generatingStrm.value = true
    try {
      const result: DL302StrmGenerateResult = await generateDL302Strm({ mode: form.strm_mode, persist_prefix_if_empty: true })
      await refreshConfig()
      if (!result.ok) {
        toast.error(result.message || 'STRM 未启用或生成失败')
        return
      }
      if (result.reason === 'tv_only_no_cookie') {
        toast.info('已跳过缺少网页 Cookie 的 TV 扫码账号，未生成 STRM', {
          description: '请前往「网盘账号」重新扫码获取网页 Cookie 后再生成。',
        })
        return
      }
      const detail = `模式：${result.mode === 'independent' ? '独立' : '自动'}，文件：${result.generated_files}，目录：${result.generated_dirs}，跳过账号：${result.skipped_accounts}`
      toast.success(result.message ? `${result.message}，${detail}` : detail)
    } catch (e) {
      toast.error(extractErrorMessage(e, '生成 STRM 失败'))
    } finally {
      generatingStrm.value = false
    }
  }

  // --- F-057b: .strm 播放地址迁移向导（3步校验 + 自动巡检 + 一键回滚） ---
  const prefixAudit = ref<StrmPrefixAuditResult | null>(null)
  const rewriteLoading = ref(false)
  const rewriteForm = reactive({
    old_prefix: '',
    new_prefix: '',
    backup: true,
    apply_to_config: true,
  })
  const rewriteResult = ref<StrmRewriteResult | null>(null)
  const lastMigrationSnapshot = ref<{ from: string; to: string } | null>(null)

  const oldPrefixValidation = computed(() => validateStrmOrigin(rewriteForm.old_prefix))
  const newPrefixValidation = computed(() => validateStrmOrigin(rewriteForm.new_prefix))

  let prefixAuditInFlight = false
  async function runPrefixAudit(force: boolean) {
    if (prefixAuditInFlight) return
    prefixAuditInFlight = true
    try {
      prefixAudit.value = await fetchStrmPrefixAudit(force)
      if (!rewriteForm.old_prefix && prefixAudit.value?.entries?.length) {
        rewriteForm.old_prefix = prefixAudit.value.entries[0].base
      }
      if (!rewriteForm.new_prefix && form.strm_prefix_url) {
        rewriteForm.new_prefix = form.strm_prefix_url
      }
    } catch {
      // 忽略目录尚未创建场景
    } finally {
      prefixAuditInFlight = false
    }
  }

  function loadPrefixAudit() {
    return runPrefixAudit(true)
  }

  // --- PB 级后台全量不抽样 STRM 前缀审计 ---
  const fullPrefixAuditJob = ref<StrmPrefixAuditJobSnap | null>(null)
  const fullPrefixAuditRunning = computed(() =>
    Boolean(fullPrefixAuditJob.value && !fullPrefixAuditJob.value.finished),
  )
  const fullPrefixAuditCancelling = ref(false)
  let fullAuditTimer: number | null = null
  let fullAuditInFlight = false
  let fullAuditAbort: AbortController | null = null
  let fullAuditPollAttempts = 0

  function stopFullPrefixAuditPoll() {
    if (fullAuditTimer !== null) {
      window.clearTimeout(fullAuditTimer)
      fullAuditTimer = null
    }
    if (fullAuditAbort) {
      fullAuditAbort.abort()
      fullAuditAbort = null
    }
    fullAuditInFlight = false
  }

  function scheduleFullPrefixAuditPoll(jobId: string) {
    if (strmJobDisposed) return
    if (fullAuditTimer !== null) {
      window.clearTimeout(fullAuditTimer)
    }
    fullAuditTimer = window.setTimeout(async () => {
      fullAuditTimer = null
      if (strmJobDisposed || fullAuditInFlight) return
      if (fullAuditPollAttempts >= 1800) {
        stopFullPrefixAuditPoll()
        toast.info('全量审计耗时较长，已停止前端自动轮询，稍后可点击「重新扫描分布」查看缓存结果')
        return
      }
      fullAuditPollAttempts += 1
      fullAuditInFlight = true
      const controller = new AbortController()
      fullAuditAbort = controller
      try {
        const snap = await fetchStrmPrefixAuditJob(jobId, controller.signal)
        if (strmJobDisposed) return
        fullPrefixAuditJob.value = snap
        if (snap.finished) {
          fullPrefixAuditCancelling.value = false
          if (snap.result) {
            prefixAudit.value = snap.result
            if (!rewriteForm.old_prefix && snap.result.entries?.length) {
              rewriteForm.old_prefix = snap.result.entries[0].base
            }
          }
          if (snap.status === 'failed' || snap.error) {
            toast.error(snap.error || snap.message || '后台全量前缀审计失败')
          } else if (snap.stage === 'cancelled' || snap.result?.cancelled) {
            toast.info(snap.message || '已取消后台全量前缀审计')
          } else {
            toast.success(snap.message || '后台全量 STRM 前缀审计完成')
          }
          stopFullPrefixAuditPoll()
          return
        }
      } catch (e: any) {
        if (strmJobDisposed || controller.signal.aborted || e?.code === 'ERR_CANCELED') return
        stopFullPrefixAuditPoll()
        toast.error(extractErrorMessage(e, '轮询后台全量前缀审计进度失败'))
        return
      } finally {
        if (fullAuditAbort === controller) fullAuditAbort = null
        fullAuditInFlight = false
      }
      if (!strmJobDisposed && fullPrefixAuditJob.value && !fullPrefixAuditJob.value.finished) {
        scheduleFullPrefixAuditPoll(jobId)
      }
    }, 1500)
  }

  async function handleStartFullPrefixAudit() {
    if (fullPrefixAuditRunning.value) return
    try {
      stopFullPrefixAuditPoll()
      fullAuditPollAttempts = 0
      fullPrefixAuditCancelling.value = false
      const snap = await startStrmPrefixAuditJob()
      fullPrefixAuditJob.value = snap
      if (snap.finished && snap.result) {
        prefixAudit.value = snap.result
        toast.success(snap.message || '全量前缀审计完成')
        return
      }
      toast.info('已启动后台全量不抽样前缀审计（不阻塞接口，可随时取消）')
      scheduleFullPrefixAuditPoll(snap.job_id)
    } catch (e) {
      toast.error(extractErrorMessage(e, '启动后台全量前缀审计失败'))
    }
  }

  async function handleCancelFullPrefixAudit() {
    const jobId = fullPrefixAuditJob.value?.job_id
    if (!jobId || fullPrefixAuditJob.value?.finished || fullPrefixAuditCancelling.value) return
    fullPrefixAuditCancelling.value = true
    try {
      const snap = await cancelStrmPrefixAuditJob(jobId)
      fullPrefixAuditJob.value = snap
      if (snap.finished) {
        fullPrefixAuditCancelling.value = false
        stopFullPrefixAuditPoll()
      }
      toast.info('已发送取消信号')
    } catch (e) {
      fullPrefixAuditCancelling.value = false
      toast.error(extractErrorMessage(e, '取消后台全量前缀审计失败'))
    }
  }

  async function handleRewritePrefix(dryRun: boolean) {
    const targetNew = rewriteForm.new_prefix.trim().replace(/\/+$/, '')
    if (!targetNew) {
      toast.error('请输入新的播放地址前缀（如 http://192.168.1.100:5116）')
      return
    }
    const prefixError = oldPrefixValidation.value.error || newPrefixValidation.value.error
    if (prefixError) {
      toast.error(prefixError)
      return
    }
    const sourceOld = rewriteForm.old_prefix.trim().replace(/\/+$/, '')
    rewriteLoading.value = true
    try {
      const res = await rewriteStrmPrefix({
        new_prefix: targetNew,
        old_prefix: sourceOld || null,
        dry_run: dryRun,
        backup: rewriteForm.backup,
        apply_to_config: rewriteForm.apply_to_config,
      })
      rewriteResult.value = res
      if (res.ok) {
        toast.success(res.message)
        if (!dryRun) {
          if (sourceOld && sourceOld !== targetNew) {
            lastMigrationSnapshot.value = { from: sourceOld, to: targetNew }
          }
          await Promise.all([loadPrefixAudit(), refreshConfig()])
          // 迁移后自动执行一次轻量 STRM 健康巡检
          try {
            strmHealthResult.value = await runStrmHealthCheck({ probe_http: false, auto_heal: false, limit: 200 })
          } catch {
            // ignore auto health-check failure
          }
        }
      } else {
        toast.error(res.message)
      }
    } catch (e) {
      toast.error(extractErrorMessage(e, '替换播放地址失败'))
    } finally {
      rewriteLoading.value = false
    }
  }

  async function handleRollbackMigration() {
    const snap = lastMigrationSnapshot.value
    if (!snap) return
    const ok = await confirmDialog({
      title: '确认一键回滚 .strm 播放地址？',
      description: `将把 .strm 播放地址从 ${snap.to} 还原回 ${snap.from}。`,
      confirmText: '确认回滚',
      variant: 'destructive',
    })
    if (!ok) return
    rewriteForm.old_prefix = snap.to
    rewriteForm.new_prefix = snap.from
    await handleRewritePrefix(false)
    lastMigrationSnapshot.value = null
  }

  // --- F-060: STRM 显式全量/增量同步 ---
  const strmSyncState = ref<StrmSyncStateResult | null>(null)
  const strmSyncing = ref(false)
  const strmFullPruneOrphans = ref(false)
  const strmSkipStaticIfCached = ref(true)
  const strmSyncAccountId = ref<string>('')
  const strmScanIntervalSec = ref<string>('')
  const strmScanConcurrency = ref<number>(2)
  const strmSyncResult = ref<StrmSyncResult | null>(null)
  const strmSyncJob = ref<StrmSyncJobState | null>(null)
  const rebuildBannerDismissed = ref(true)
  const strmCheckpoints = ref<StrmScanCheckpointItem[]>([])
  const strmRunningScans = ref<StrmRunningBackgroundScanItem[]>([])
  const pausingAccountIds = reactive<Record<number, boolean>>({})
  const strmSyncAccounts = ref<Array<{ id: number; name: string; drive_type: string }>>([])
  const strmFullSyncEstimate = ref<StrmFullSyncEstimate | null>(null)
  const strmPausing = ref(false)
  let strmJobPollTimer: number | null = null
  let strmJobDisposed = false
  let strmJobAbortController: AbortController | null = null
  let strmJobPollFailures = 0
  let bgScanPollTimer: number | null = null
  let bgScanPollInFlight = false
  let bgScanAbortController: AbortController | null = null

  function stopBgScanPoll() {
    if (bgScanPollTimer !== null) {
      window.clearTimeout(bgScanPollTimer)
      bgScanPollTimer = null
    }
    if (bgScanAbortController !== null) {
      bgScanAbortController.abort()
      bgScanAbortController = null
    }
    bgScanPollInFlight = false
  }

  function scheduleBgScanPoll(delayMs = 3000) {
    stopBgScanPoll()
    if (strmJobDisposed || strmSyncing.value || strmRunningScans.value.length === 0) return
    bgScanPollTimer = window.setTimeout(async () => {
      if (strmJobDisposed || strmSyncing.value || bgScanPollInFlight) return
      bgScanPollInFlight = true
      const ctrl = new AbortController()
      bgScanAbortController = ctrl
      try {
        const res = await fetchActiveStrmSyncJob(ctrl.signal)
        if (strmJobDisposed) return
        strmCheckpoints.value = res.checkpoints || []
        strmRunningScans.value = res.running_scans || []
        strmSyncAccounts.value = res.accounts || []
        if (res.full_sync_estimate !== undefined) {
          strmFullSyncEstimate.value = res.full_sync_estimate || null
        }
        if (res.active_job && !res.active_job.finished) {
          strmSyncJob.value = res.active_job
          if (res.active_job.mode === 'rebuild') {
            rebuildBannerDismissed.value = false
          }
          strmSyncing.value = true
          scheduleStrmJobPoll(res.active_job.job_id, res.active_job.mode === 'rebuild' ? 600 : 1500)
          return
        }
      } catch {
        // 忽略轮询瞬时错误，下周期重试
      } finally {
        bgScanPollInFlight = false
        if (bgScanAbortController === ctrl) {
          bgScanAbortController = null
        }
      }
      if (!strmJobDisposed && !strmSyncing.value && strmRunningScans.value.length > 0) {
        scheduleBgScanPoll(3000)
      }
    }, delayMs)
  }

  const globalSyncState = computed(() => {
    const list = strmSyncState.value?.states || []
    return list.find((s) => s.account_id === 0) || list[0] || null
  })

  function stopStrmJobPoll() {
    if (strmJobPollTimer !== null) {
      window.clearTimeout(strmJobPollTimer)
      strmJobPollTimer = null
    }
    if (strmJobAbortController !== null) {
      strmJobAbortController.abort()
      strmJobAbortController = null
    }
  }

  function attachStrmRebuildJob(jobId: string) {
    const jid = String(jobId || '').trim()
    if (!jid) return
    stopBgScanPoll()
    rebuildBannerDismissed.value = false
    strmSyncing.value = true
    strmPausing.value = false
    const estTotal = Math.max(0, Number(strmSummary.generated_file_count || 0))
    if (!strmSyncJob.value || strmSyncJob.value.job_id !== jid || strmSyncJob.value.finished) {
      strmSyncJob.value = {
        ok: true,
        found: true,
        job_id: jid,
        status: 'running',
        finished: false,
        paused: false,
        mode: 'rebuild',
        stage: 'write_files',
        percent: 5,
        accounts_total: strmSummary.path_ready_account_count || 0,
        accounts_done: strmSummary.path_ready_account_count || 0,
        current_account: '',
        current_path: '',
        scanned_dirs: 0,
        pending_dirs: 0,
        cached_items: estTotal,
        current_rps: 0,
        rate_limited_events: 0,
        resumed_from_checkpoint: false,
        write_done: 0,
        write_total: estTotal,
        eta_seconds: null,
        eta_basis: '',
        elapsed_sec: 0,
        message: estTotal > 0 ? `正在基于本地缓存 0-API 重写 .strm（预计 ${estTotal} 个文件）...` : '正在基于本地缓存 0-API 重写 .strm...',
      }
    }
    scheduleStrmJobPoll(jid, 500)
  }

  function scheduleStrmJobPoll(jobId: string, delayMs = 1500) {
    stopStrmJobPoll()
    if (strmJobDisposed) return
    strmJobPollTimer = window.setTimeout(async () => {
      if (strmJobDisposed) return
      const ctrl = new AbortController()
      strmJobAbortController = ctrl
      try {
        const latest = await fetchStrmSyncJob(jobId, ctrl.signal)
        if (strmJobDisposed) return
        strmJobPollFailures = 0
        if (!latest?.found) {
          strmSyncing.value = false
          return
        }
        strmSyncJob.value = latest
        const isRebuild = latest.mode === 'rebuild'
        if (latest.finished) {
          strmSyncing.value = false
          strmPausing.value = false
          if (latest.result && !isRebuild) strmSyncResult.value = latest.result
          if (isRebuild) {
            rebuildBannerDismissed.value = false
            if (latest.status === 'success') {
              toast.success('存量 .strm 已按新设置重写完成', {
                description: latest.message || '所有 .strm 文件已按新设置更新，可前往「文件管理 → 本地 · STRM 媒体库」查看结果。',
              })
            } else {
              toast.error('存量 .strm 重写失败', {
                description: latest.error || latest.message || '请稍后重试或查看任务日志。',
              })
            }
          } else if (latest.paused) {
            toast.info(latest.message || '已安全暂停并保存扫盘断点')
          } else if (latest.status === 'partial') {
            toast.info(latest.message || 'STRM 同步已完成，但部分目录触发归零断崖保护已冻结')
          } else if (latest.status === 'success') {
            toast.success(latest.message || 'STRM 同步完成')
            if (latest.result?.sidecar_mirror_triggered || form.strm_mirror_sidecars) {
              window.setTimeout(() => {
                if (!strmJobDisposed) void pollSidecarMirrorStatus(true)
              }, 1500)
            }
          } else {
            toast.error(latest.error || latest.message || 'STRM 同步失败')
          }
          await Promise.all([loadStrmSyncState(), loadActiveStrmSyncJob(), loadPrefixAudit(), refreshConfig()])
          return
        }
        scheduleStrmJobPoll(jobId, isRebuild ? 600 : 1500)
      } catch {
        if (strmJobDisposed) return
        strmJobPollFailures += 1
        if (strmJobPollFailures >= 10) {
          strmSyncing.value = false
          return
        }
        const nextDelay = Math.min(15000, 1500 * Math.pow(2, strmJobPollFailures))
        scheduleStrmJobPoll(jobId, nextDelay)
      } finally {
        if (strmJobAbortController === ctrl) {
          strmJobAbortController = null
        }
      }
    }, delayMs)
  }

  async function loadStrmSyncState() {
    try {
      strmSyncState.value = await fetchStrmSyncState()
    } catch {
      // 忽略初始化前
    }
  }

  async function loadActiveStrmSyncJob() {
    try {
      const res = await fetchActiveStrmSyncJob()
      strmCheckpoints.value = res.checkpoints || []
      strmRunningScans.value = res.running_scans || []
      strmSyncAccounts.value = res.accounts || []
      if (res.full_sync_estimate !== undefined) {
        strmFullSyncEstimate.value = res.full_sync_estimate || null
      }
      if (res.active_job && !res.active_job.finished) {
        stopBgScanPoll()
        strmSyncJob.value = res.active_job
        if (res.active_job.mode === 'rebuild') {
          rebuildBannerDismissed.value = false
        }
        strmSyncing.value = true
        scheduleStrmJobPoll(res.active_job.job_id, res.active_job.mode === 'rebuild' ? 600 : 1500)
      } else {
        if (res.latest_job) {
          strmSyncJob.value = res.latest_job
          if (res.latest_job.result && res.latest_job.mode !== 'rebuild') {
            strmSyncResult.value = res.latest_job.result
          }
        }
        strmSyncing.value = false
        if (strmRunningScans.value.length > 0) {
          scheduleBgScanPoll(3000)
        } else {
          stopBgScanPoll()
        }
      }
    } catch {
      // 忽略初始化前
    }
  }

  async function handlePauseAccountScan(accountId: number) {
    if (!canWrite.value || pausingAccountIds[accountId]) return
    pausingAccountIds[accountId] = true
    try {
      const res = await pauseStrmAccountScan(accountId)
      toast.info(res.message || '已发送安全暂停信号，正在落盘断点...')
      window.setTimeout(() => {
        if (!strmJobDisposed) void loadActiveStrmSyncJob()
      }, 1500)
    } catch (e) {
      toast.error(extractErrorMessage(e, '暂停后台扫盘失败'))
    } finally {
      pausingAccountIds[accountId] = false
    }
  }

  async function handleStrmSync(
    mode: 'full' | 'incremental',
    overrideAccountId?: number,
    opts?: { forceEmptyOverwrite?: boolean },
  ) {
    if (!canWrite.value) return
    if (!guardStrmBeforeSync()) return
    const parsedInterval = Number(strmScanIntervalSec.value.trim())
    const validInterval =
      strmScanIntervalSec.value.trim() !== '' && Number.isFinite(parsedInterval) && parsedInterval > 0
        ? Math.max(0.2, Math.min(30, parsedInterval))
        : undefined
    const selectedId = overrideAccountId ?? (strmSyncAccountId.value ? Number(strmSyncAccountId.value) : undefined)
    const accountIds = selectedId && Number.isFinite(selectedId) ? [selectedId] : undefined

    strmSyncing.value = true
    strmPausing.value = false
    try {
      const job = await submitStrmSyncJob({
        mode,
        account_ids: accountIds,
        prune_orphans: mode === 'full' ? strmFullPruneOrphans.value : false,
        refresh_first: true,
        request_interval_sec: validInterval,
        max_concurrency: Math.max(1, Math.min(4, Number(strmScanConcurrency.value) || 2)),
        skip_static_if_cached: mode === 'incremental' ? strmSkipStaticIfCached.value : false,
        force_empty_overwrite: opts?.forceEmptyOverwrite ? true : undefined,
      })
      if (!job.ok) {
        strmSyncing.value = false
        toast.error(job.message || '提交 STRM 同步任务失败')
        return
      }
      strmSyncJob.value = job
      toast.info(job.reused ? '已有运行中的 STRM 同步任务，已自动接入实时进度' : `已启动后台 STRM ${mode === 'full' ? '全量' : '增量'}同步任务`)
      scheduleStrmJobPoll(job.job_id)
    } catch (e) {
      strmSyncing.value = false
      toast.error(extractErrorMessage(e, 'STRM 同步启动失败'))
    }
  }

  async function handlePauseStrmSync() {
    if (!strmSyncJob.value?.job_id || strmSyncJob.value.finished) return
    strmPausing.value = true
    try {
      const res = await pauseStrmSyncJob(strmSyncJob.value.job_id)
      if (res.ok) {
        strmSyncJob.value = res
        toast.info('已发送安全暂停信号，正在落盘断点...')
      }
    } catch (e) {
      strmPausing.value = false
      toast.error(extractErrorMessage(e, '暂停任务失败'))
    }
  }

  onMounted(() => {
    applyRouteTab(route.query.tab)
    void loadPage()
    // v2.46.2: 按页面模式精准加载，严禁在「系统设置 → 播放与 302」(mode=policy) 触发重型 STRM 扫盘/前缀审计请求
    if (props.mode === 'strm' || props.mode === 'full') {
      void loadStrmSyncState()
      void loadActiveStrmSyncJob()
      void runPrefixAudit(false)
      void loadEnabledEmbyTargetCount()
      void pollSidecarMirrorStatus(false)
      strmLongJob.restoreIfActive()
    }
  })
  onBeforeUnmount(() => {
    strmJobDisposed = true
    stopPoller()
    stopStrmJobPoll()
    stopBgScanPoll()
    stopSidecarPoll()
    stopFullPrefixAuditPoll()
  })

  return {
    props,
    router,
    canWrite,
    showQuarkCompareTable,
    policySubTab,
    POLICY_SUB_TABS,
    selectPolicySubTab,
    PRIMARY_TABS,
    ANALYTICS_SUB_TABS,
    ADVANCED_SUB_TABS,
    route,
    activeTab,
    strmSubTab,
    activeStrmGroup,
    selectStrmSubTab,
    selectStrmGroup,
    activePrimaryTab,
    handlePrimaryTabSelect,
    accelStats,
    accelLoaded,
    accelForm,
    savingAccel,
    loadAccelStats,
    handleSaveAccel,
    handleClearHeadCache,
    firstPlayLoaded,
    firstPlayServerSnapshot,
    firstPlayForm,
    savingFirstPlay,
    savingAccelAndFirstPlay,
    loadFirstPlayConfig,
    handleSaveFirstPlay,
    handleSaveAccelAndFirstPlay,
    hasUnsavedChanges,
    registerSubPanelDirty,
    discardUnsavedChanges,
    strmHealthResult,
    strmLongJob,
    handleTabSelect,
    QUARK_PRESETS,
    QUARK_PLAY_MODE_GUIDES,
    QUARK_API_GUIDES,
    QUARK_TRANSPORT_GUIDES,
    applyQuarkPreset,
    quarkComboDiagnostics,
    loading,
    configLoaded,
    drivers,
    form,
    showDl2UrlToken,
    generateDl2UrlToken,
    copyDl2UrlToken,
    DL2_DRIVE_OPTIONS,
    dl2Stats,
    dl2Warming,
    loadDl2Stats,
    handleWarmupDl2,
    toggleDl2StrmDrive,
    strmSummary,
    savingProxy,
    savingDl302,
    savingCas,
    casEngine,
    savingStrm,
    generatingStrm,
    strmControlCardExpanded,
    strmFocusTarget,
    expandAndFocusStrmConfig,
    PROXY_TYPE_OPTIONS,
    proxyTargets,
    reverseProxyStatus,
    reloadingReverseProxy,
    loadReverseProxyStatus,
    reloadReverseProxyNow,
    addProxyTarget,
    removeProxyTarget,
    casSubmitting,
    taskDialog,
    fastComputeDialog,
    loadPage,
    currentTask,
    handleGenerateCas,
    scopedCasDialog,
    openScopedCasDialog,
    submitScopedCas,
    confirmFastCompute,
    runTaskAction,
    openTaskDialog,
    saveProxy,
    saveDl302,
    pendingStrmRewriteHint,
    dismissStrmRewriteHint,
    handleQuickRewriteExistingStrm,
    legacyCasMigrating,
    legacyCasResult,
    handleLegacyCasMigrate,
    saveCas,
    saveStrm,
    toggleStrmEnabled,
    savedStrmSnapshot,
    lastStrmSaveTriggeredRebuild,
    quickEnableStrm,
    savingSidecarPrefs,
    saveSidecarPrefs,
    mirroringSidecars,
    stoppingSidecars,
    sidecarMirrorAccountId,
    sidecarMirrorMaxFiles,
    sidecarMirrorCategories,
    sidecarMirrorOverwriteExisting,
    toggleSidecarCategory,
    sidecarMirrorStatus,
    lastSidecarMirrorResult,
    clearSidecarMirrorResult,
    handleMirrorSidecars,
    handleStopMirrorSidecars,
    enabledEmbyTargetCount,
    handleGenerateStrm,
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
    oldPrefixValidation,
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
    formatBytes,
    casStatusText,
    casStatusClass,
    buildCasSummary,
    accountCasBasePath,
    canGenerateCas,
    canPauseTask,
    canResumeTask,
    canCancelTask,
    isTaskActive,
    taskPercent,
    taskProgressText,
  }
}

export type Dl302Context = ReturnType<typeof useDl302State>

export const DL302_CTX_KEY: InjectionKey<Dl302Context> = Symbol('Dl302Context')

export function useDl302Context(): Dl302Context {
  const ctx = inject(DL302_CTX_KEY)
  if (!ctx) {
    throw new Error('useDl302Context must be used inside Dl302Section')
  }
  return ctx
}
