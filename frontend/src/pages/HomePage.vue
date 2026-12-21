<script setup lang="ts">
import { ref, computed, watch, onMounted, onBeforeUnmount, nextTick } from 'vue'
import { moduleLabelFor } from '@/lib/operationLogLabels'
import { copyToClipboard } from '@/lib/clipboard'
import { useRouter } from 'vue-router'
import {
  Search,
  Film,
  ArrowRight,
  Star,
  Plus,
  Pencil,
  Check,
  Loader2,
  SlidersHorizontal,
  GripVertical,
  ArrowUp,
  ArrowDown,
  RotateCcw,
  X,
  AlertTriangle,
  Activity,
  ChevronDown,
  ChevronRight,
  Copy,
  Rocket,
  Play,
} from 'lucide-vue-next'
import DramaCalendar from '@/components/business/drama/DramaCalendar.vue'
import DramaDashboard from '@/components/business/drama/DramaDashboard.vue'
import DramaTaskLauncher from '@/components/business/drama/DramaTaskLauncher.vue'
import FirstPlayWizardModal from '@/components/business/home/FirstPlayWizardModal.vue'
import { useMediaDiscoverQuery, useDoubanListQuery } from '@/hooks/queries/media'
import { ackOperationLogs } from '@/api/opsCenter'
import { fetchDl2DiagnosticHints, type Dl2DiagnosticHint } from '@/api/dl2Probe'
import { useToast } from '@/composables/useToast'
import { useUiPreferences } from '@/composables/useUiPreferences'
import { useDramaTaskLauncher } from '@/composables/useDramaTaskLauncher'
import { useHomeDashboardData } from '@/composables/useHomeDashboardData'
import {
  HOME_WIDGET_META,
  useHomeLayout,
  type HomeWidgetId,
  type HomeWidgetSize,
} from '@/composables/useHomeLayout'
import { TASK_READ, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { resolveDoubanDramaPreset } from '@/utils/dramaTmdbMatcher'
import type { ActiveWriteLease } from '@/types/dashboard'
import type { DoubanCategory, DoubanListItem } from '@/types/media'

const router = useRouter()
const auth = useAuthStore()
const { toast } = useToast()
const { prefs: uiPrefs, patchPrefs: patchUiPrefs } = useUiPreferences()
const launcher = useDramaTaskLauncher()
const dash = useHomeDashboardData()
const canReadTask = computed(() => auth.permissions.includes(TASK_READ))
const canAckOplogs = computed(() => auth.permissions.includes(TASK_WRITE))
const ackingOplogs = ref(false)
const firstPlayWizardOpen = ref(false)
const playbackHints = ref<Dl2DiagnosticHint[]>([])
let playbackHintsDisposed = false

async function loadPlaybackHintsQuietly() {
  if (!canReadTask.value) return
  try {
    const res = await fetchDl2DiagnosticHints()
    if (playbackHintsDisposed) return
    const items = Array.isArray(res?.hints) ? res.hints : []
    playbackHints.value = items
      .filter((h: Dl2DiagnosticHint) => Boolean(h) && (h.severity === 'error' || h.severity === 'warn'))
      .slice(0, 3)
  } catch {
    // 首页非关键诊断提示静默忽略，不阻塞主看板
  }
}
const {
  layout,
  editMode,
  isOpsPaired,
  maxWidthClass,
  toggleVisible,
  setSize,
  setSplitRatio,
  setCanvasWidth,
  moveItem,
  reorderToIndex,
  resetLayout,
} = useHomeLayout()

function handleOplogsAckedEvent() {
  void dash.loadSystemOverview(true)
}

onMounted(() => {
  dash.ensureLoaded()
  void loadPlaybackHintsQuietly()
  document.addEventListener('click', handleOutsideClick)
  window.addEventListener('cloudautostrm:oplogs-acked', handleOplogsAckedEvent)
})

onBeforeUnmount(() => {
  playbackHintsDisposed = true
  document.removeEventListener('click', handleOutsideClick)
  window.removeEventListener('cloudautostrm:oplogs-acked', handleOplogsAckedEvent)
})

// ── Discover / Hot Shows ──
function itemTracked(item: DoubanListItem): boolean {
  const id = Number(item.tmdb?.id) || 0
  if (!id) return false
  const mt = String(item.tmdb?.media_type || 'tv').toLowerCase()
  return launcher.trackedKeys.value.has(`${mt}:${id}`)
}

const searchInput = ref('')
const { data: categoriesData } = useMediaDiscoverQuery(() => canReadTask.value)
const categories = computed<DoubanCategory[]>(() => categoriesData.value?.categories || [])

const hotCategory = ref('')
const hotSub = ref('')
const hotStart = ref(0)
watch(
  categories,
  (cats) => {
    if (cats.length > 0 && !hotCategory.value) hotCategory.value = cats[0].key
  },
  { immediate: true },
)

const currentHotCategory = computed(() => categories.value.find((c) => c.key === hotCategory.value) || null)
const { data: hotData, isLoading: hotLoading, isError: hotError, refetch: refetchHot } = useDoubanListQuery(
  hotCategory,
  hotSub,
  hotStart,
  14,
  () => canReadTask.value,
)
const hotItems = computed<DoubanListItem[]>(() => hotData.value?.items || [])
const hotFailed = computed(() => Boolean(hotError.value) || hotData.value?.success === false)
const hotFailMessage = computed(() => {
  const msg = hotData.value?.success === false ? String(hotData.value?.message || '').trim().slice(0, 140) : ''
  if (msg) return msg
  return hotError.value ? '豆瓣榜单拉取超时或受限' : '豆瓣榜单拉取受限或失败'
})
const hotTmdbConfigured = computed(() => Boolean(hotData.value?.tmdb_configured))
const resolvingHotId = ref('')

const visibleHotItems = computed(() => {
  const sz = layout.sizes.hot
  const limit = sz === 'S' ? 8 : sz === 'L' ? 5 : 7
  return hotItems.value.slice(0, limit)
})

const hotGridClass = computed(() => {
  const sz = layout.sizes.hot
  if (sz === 'S') return 'grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-3'
  if (sz === 'L') return 'grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-5'
  return 'grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-4'
})

function bestPoster(item: DoubanListItem) {
  const url = String(item.pic?.normal || '').trim()
  if (!url) return ''
  if (!/^https?:\/\//i.test(url)) return url
  return `/api/media/proxy-image?url=${encodeURIComponent(url)}`
}

function goDiscover() {
  const q = searchInput.value.trim()
  router.push({ path: '/discover', query: q ? { q } : {} })
}

async function handleAddFromDouban(item: DoubanListItem) {
  if (item.tmdb?.id) {
    const mt = String(item.tmdb.media_type || 'tv').toLowerCase()
    launcher.openFromPreset({
      tmdb_id: Number(item.tmdb.id),
      tmdb_media_type: mt === 'movie' ? 'movie' : 'tv',
      taskname: item.title || '',
      open_tmdb_search: false,
      tmdb_search_query: '',
      tmdb_search_reason: null,
    })
    return
  }
  const mediaType = String(currentHotCategory.value?.media_type || 'tv').toLowerCase() === 'movie' ? 'movie' : 'tv'
  const itemId = String(item.id || '')
  resolvingHotId.value = itemId
  try {
    const result = await resolveDoubanDramaPreset({ item, mediaType })
    if (result.resolved) {
      launcher.openFromPreset(result.resolved)
      return
    }
    if (result.manualSearch) {
      if (!result.configured) {
        toast.info('TMDB 未配置', { description: '已打开追剧任务弹窗，你仍可先保存任务，后续再补 TMDB 关联。' })
      }
      launcher.openFromPreset(result.manualSearch)
      return
    }
    launcher.openFromPreset({
      taskname: item.title || '',
      tmdb_id: null,
      tmdb_media_type: mediaType,
      open_tmdb_search: hotTmdbConfigured.value,
      tmdb_search_query: item.title || '',
      tmdb_search_reason: 'no-match',
    })
  } catch (e: any) {
    toast.error(e?.message || 'TMDB 自动识别失败')
    launcher.openFromPreset({
      taskname: item.title || '',
      tmdb_id: null,
      tmdb_media_type: mediaType,
      open_tmdb_search: hotTmdbConfigured.value,
      tmdb_search_query: item.title || '',
      tmdb_search_reason: hotTmdbConfigured.value ? 'ambiguous' : 'not-configured',
    })
  } finally {
    if (resolvingHotId.value === itemId) resolvingHotId.value = ''
  }
}

// ── Dynamic Layout Blocks (Smart Adjacent Pairing for Activity + Storage) ──
type RenderSlot =
  | { type: 'single'; id: HomeWidgetId }
  | { type: 'pair'; left: HomeWidgetId; right: HomeWidgetId }

const renderSlots = computed<RenderSlot[]>(() => {
  const slots: RenderSlot[] = []
  const order = layout.order
  const paired = isOpsPaired.value
  for (let i = 0; i < order.length; i++) {
    const id = order[i]
    if (!layout.visible[id]) continue
    const nextId = order[i + 1]
    if (
      paired &&
      nextId &&
      ((id === 'activity' && nextId === 'storage') || (id === 'storage' && nextId === 'activity'))
    ) {
      slots.push({ type: 'pair', left: id, right: nextId })
      i++
    } else {
      slots.push({ type: 'single', id })
    }
  }
  return slots
})

// ── F-068 Conditional System Health Ribbon (zero footprint when all healthy) ──
type HealthPill = {
  key: string
  tone: 'rose' | 'amber' | 'emerald'
  label: string
  detail: string
  to: string
}

const HOME_HEALTH_DISMISS_STORAGE_KEY = 'cloudautostrm:home_health_dismissed_sig'
const dismissedHealthSig = ref<string>(
  typeof window !== 'undefined' ? window.sessionStorage.getItem(HOME_HEALTH_DISMISS_STORAGE_KEY) || '' : '',
)

const healthAlerts = computed<HealthPill[]>(() => {
  const ov = dash.systemOverview.value
  if (!ov) return []
  const list: HealthPill[] = []

  const running = Number(ov?.queue?.running_tasks || 0)
  if (running > 0) {
    list.push({
      key: 'running',
      tone: 'emerald',
      label: `后台执行中 ${running} 项`,
      detail: '查看实时运行日志',
      to: '/logs',
    })
  }

  const bgJobs = ov?.queue?.background_jobs as
    | {
        running_total?: number
        queued_total?: number
        active_total?: number
        namespaces?: Record<string, { label?: string; running?: number; queued?: number }>
      }
    | undefined
  const bgRunning = Number(bgJobs?.running_total || 0)
  const bgQueued = Number(bgJobs?.queued_total || 0)
  const bgActive = Number(bgJobs?.active_total ?? bgRunning + bgQueued)
  if (bgActive > 0) {
    const nsSummary = Object.entries(bgJobs?.namespaces || {})
      .map(([nsKey, nsVal]) => ({
        name: String(nsVal?.label || nsKey),
        count: Number(nsVal?.running || 0) + Number(nsVal?.queued || 0),
      }))
      .filter((x) => x.count > 0)
      .sort((a, b) => b.count - a.count)
      .slice(0, 3)
      .map((x) => `${x.name} ${x.count}`)
      .join(' · ')
    list.push({
      key: 'background_jobs',
      tone: bgQueued > 0 ? 'amber' : 'emerald',
      label: bgQueued > 0 ? `后台队列 运行 ${bgRunning} · 排队 ${bgQueued}` : `后台作业运行 ${bgRunning} 项`,
      detail: nsSummary || '点击查看队列详情',
      to: '/logs?tab=diagnostics',
    })
  }

  const activeWrites: ActiveWriteLease[] = Array.isArray(ov?.queue?.active_writes)
    ? (ov.queue.active_writes as ActiveWriteLease[])
    : []
  if (activeWrites.length > 0) {
    const dirCount = activeWrites.reduce(
      (sum, item) => sum + Math.max(1, Array.isArray(item?.paths) ? item.paths.length : 0),
      0,
    )
    const first = activeWrites[0]
    const heldSec = Math.max(0, Math.round(Number(first?.held_seconds || 0)))
    list.push({
      key: 'active_writes',
      tone: heldSec >= 120 ? 'amber' : 'emerald',
      label: `正在写入 ${dirCount} 处目录`,
      detail: `${first?.owner || '后台任务'} · ${first?.account_key || '-'} · ${heldSec}s`,
      to: '/logs?tab=diagnostics',
    })
  }

  const accItems = Array.isArray(ov?.accounts?.items) ? ov.accounts.items : []
  const badAccounts = accItems.filter((a: any) => {
    if (!a?.enabled) return false
    const rt = String(a?.runtime_status || '').trim().toLowerCase()
    // 剥离未探测态（空/unknown），仅真实异常或离线亮红灯
    return Boolean(rt) && rt !== 'active' && rt !== 'unknown'
  })
  if (badAccounts.length > 0) {
    const names = badAccounts.slice(0, 2).map((a: any) => a.name).join('、')
    list.push({
      key: 'accounts',
      tone: 'rose',
      label: `${badAccounts.length} 个启用网盘异常`,
      detail: names + (badAccounts.length > 2 ? ' 等' : ''),
      to: '/drives?filter=abnormal',
    })
  }

  const bannedTasksCount = Number(ov?.tasks_banned_count || 0)
  if (bannedTasksCount > 0) {
    list.push({
      key: 'tasks_banned',
      tone: 'rose',
      label: `${bannedTasksCount} 个追剧链接失效`,
      detail: '点击筛出失效任务一键换链',
      to: '/tasks?filter=broken',
    })
  }

  const needsConfirmCount = Number(ov?.organize_needs_confirm_count ?? ov?.organize?.needs_confirm_count ?? 0)
  if (needsConfirmCount > 0) {
    list.push({
      key: 'organize_needs_confirm',
      tone: 'amber',
      label: `${needsConfirmCount} 条整理待人工确认`,
      detail: '点击进入整理记录一键校对',
      to: '/organize/records?status=needs_confirm',
    })
  }

  if (ov?.strm?.mismatch) {
    list.push({
      key: 'strm',
      tone: 'amber',
      label: 'STRM 播放前缀不匹配',
      detail: '点击进入 3 步安全迁移向导',
      to: '/drives/strm?sub=migrate',
    })
  }

  // F-074: 仅当存在未读新增失败日志（failed_new > 0）时才渲染异常日志提醒 pill
  const failed24h = Number(ov?.oplogs?.failed || 0)
  const failedNew = ov?.oplogs?.failed_new != null ? Number(ov.oplogs.failed_new) : failed24h
  if (failedNew > 0) {
    list.push({
      key: 'oplogs',
      tone: 'amber',
      label: `24h 异常日志 ${failed24h} 条 · 新增 ${failedNew}`,
      detail: '点击排查失败明细',
      to: '/logs?status=failed&ack=1',
    })
  }

  // 0 配置开箱即用：把后台播放降级 / 凭据 / 映射诊断转为人话气泡（全部健康时零占位）
  for (const hint of playbackHints.value) {
    if (hint.code === 'STRM_PREFIX_LOOPBACK' && ov?.strm?.mismatch) continue
    list.push({
      key: `dl2_hint:${hint.code}`,
      tone: hint.severity === 'error' ? 'rose' : 'amber',
      label: hint.title,
      detail: hint.fix_label || hint.detail,
      to: hint.fix_route || '/settings?section=dl302',
    })
  }

  return list
})

const hasOplogsAlert = computed(() => healthAlerts.value.some((p) => p.key === 'oplogs'))

// R2-123: 「24h 异常」悬浮提示里带「按模块」分组（数据来自 overview.oplogs.by_module）
const failedModulesTitle = computed(() => {
  const head = '点击下钻查看最近 24 小时失败日志明细'
  const mods = (dash.systemOverview.value?.oplogs?.by_module || []) as { module?: string; count?: number }[]
  if (!mods.length) return head
  const text = mods
    .slice(0, 4)
    .map((m) => `${m.module ? moduleLabelFor(m.module) : '未分类'} ${m.count ?? 0}`)
    .join(' / ')
  return `${head}（按模块：${text}）`
})
const healthAlertsSig = computed(() =>
  healthAlerts.value.map((p) => `${p.key}:${p.label}`).join('|'),
)
const healthBannerDismissed = computed(
  () => Boolean(dismissedHealthSig.value) && dismissedHealthSig.value === healthAlertsSig.value,
)

// T19.1 / v3.3.2 UX-INV-4: 未配置通知渠道横幅（持久化同步至 user_ui_preferences）
const notifyBannerDismissed = computed({
  get: () => Boolean(uiPrefs.notify_banner_dismissed),
  set: (v: boolean) => {
    void patchUiPrefs({ notify_banner_dismissed: v })
  },
})
const showNotifyUnconfiguredBanner = computed(() => {
  if (notifyBannerDismissed.value) return false
  const ov = dash.systemOverview.value as any
  if (!ov || !ov.notifications) return false
  // 新手尚未绑定任何网盘前不打扰通知提醒，先专注跑通开播主链路
  const enabledDrives = Number(ov?.onboarding?.drives_enabled ?? ov?.accounts?.total ?? 0)
  if (enabledDrives <= 0) return false
  return !ov.notifications.configured || Number(ov.notifications.enabled_count || 0) <= 0
})

function dismissNotifyBanner() {
  notifyBannerDismissed.value = true
}

// ── Batch UX-2 / v3.3.2: 5 步开播引导卡（同步至后端 user_ui_preferences + localStorage 0ms 乐观态） ──
const GUIDE_MANUAL_EXPANDED_KEY = 'cloudautostrm:home_guide_manual_expanded'
const guidePlayerCopied = computed({
  get: () => Boolean(uiPrefs.guide_player_copied),
  set: (v: boolean) => {
    void patchUiPrefs({ guide_player_copied: v })
  },
})
const guideDismissed = computed({
  get: () => Boolean(uiPrefs.guide_dismissed),
  set: (v: boolean) => {
    void patchUiPrefs({ guide_dismissed: v })
  },
})
const guideManualExpanded = ref<boolean | null>(
  typeof window !== 'undefined'
    ? window.localStorage.getItem(GUIDE_MANUAL_EXPANDED_KEY) === '1'
      ? true
      : window.localStorage.getItem(GUIDE_MANUAL_EXPANDED_KEY) === '0'
        ? false
        : null
    : null,
)

const quickStartSteps = computed(() => {
  const ov = dash.systemOverview.value as any
  const ob = ov?.onboarding || {}
  const accItems = Array.isArray(ov?.accounts?.items) ? ov.accounts.items : []
  const step1Done =
    Number(ob.drives_enabled ?? 0) > 0 ||
    Number(ov?.accounts?.active || 0) > 0 ||
    accItems.some((a: any) => Boolean(a?.enabled))
  const step2Done = ob.tmdb_configured !== undefined ? Boolean(ob.tmdb_configured) : Boolean(hotTmdbConfigured.value)
  const strmFiles = Number(ob.strm_files ?? ov?.strm?.total_files ?? 0)
  const step3Done = strmFiles > 0
  const mediaTargetsCount = Number(ob.media_targets_count ?? 0)
  const webdavReady = Boolean(ob.webdav_ready)
  const step4Done = Boolean(guidePlayerCopied.value || mediaTargetsCount > 0 || webdavReady)
  const dl2Played = Number(ov?.dl2?.hits || 0) + Number(ov?.dl2?.misses || 0) > 0
  const step5Done = Boolean(step3Done && (dl2Played || Boolean(uiPrefs.onboarding_probe_passed)))
  const loopbackWarn = Boolean(ob.strm_prefix_loopback)
  return [
    {
      num: 1,
      title: '扫码绑第 1 个网盘',
      desc: step1Done
        ? `已绑定 ${Number(ob.drives_active ?? ov?.accounts?.active ?? 1)} 个在线网盘账号`
        : '支持 115 / 天翼 / 夸克 / UC / 阿里等一键扫码',
      done: step1Done,
      to: '/drives',
      actionLabel: step1Done ? '管理网盘' : '去绑网盘',
    },
    {
      num: 2,
      title: '填 TMDB API Key',
      desc: step2Done ? 'TMDB 识别与海报源已就绪' : '用于自动识别剧名、季集号与海报刮削',
      done: step2Done,
      to: '/settings?section=engines&sub=tmdb',
      actionLabel: step2Done ? '查看配置' : '去填 Key',
    },
    {
      num: 3,
      title: '生成 STRM 媒体库',
      desc: step3Done
        ? loopbackWarn
          ? `已生成 ${strmFiles} 个（⚠️ 前缀仍为 127.0.0.1，建议改为局域网 IP）`
          : `已生成 ${strmFiles} 个 .strm 文件`
        : '为媒体库生成 302 秒播 .strm 文件',
      done: step3Done,
      to: '/drives/strm',
      actionLabel: step3Done ? 'STRM 运维' : '去开 STRM',
    },
    {
      num: 4,
      title: '连接播放器 / 媒体库',
      desc: step4Done
        ? mediaTargetsCount > 0
          ? `已关联 ${mediaTargetsCount} 个外部媒体库，或随时复制入口`
          : webdavReady
            ? 'WebDAV (/dav/) 已启用并就绪，可直接连 Infuse / VidHub'
            : '已复制播放入口，可随时在 Emby / Infuse 使用'
        : '按播放器分流：Emby / 飞牛挂 /strm，Infuse / VidHub 连 /dav/',
      done: step4Done,
      to: '/settings?section=dl302&sub=webdav',
      actionLabel: 'WebDAV 设置',
    },
    {
      num: 5,
      title: '首次播通检测',
      desc: step5Done
        ? '播放链路已验证畅通，可随时一键复测'
        : '4 步实测网盘、STRM、媒体库与直链播通状态',
      done: step5Done,
      to: '',
      openWizard: true,
      actionLabel: '首次播通检测',
    },
  ]
})

const quickStartDoneCount = computed(() => quickStartSteps.value.filter((s) => s.done).length)
const quickStartAllDone = computed(() => quickStartDoneCount.value === quickStartSteps.value.length)
const quickStartExpanded = computed(() => {
  if (guideManualExpanded.value !== null) return guideManualExpanded.value
  return !quickStartAllDone.value
})

function toggleQuickStartExpanded() {
  const next = !quickStartExpanded.value
  guideManualExpanded.value = next
  try {
    window.localStorage.setItem(GUIDE_MANUAL_EXPANDED_KEY, next ? '1' : '0')
  } catch {
    // ignore
  }
}

function dismissQuickStartGuide() {
  guideDismissed.value = true
  toast.success('已关闭首页开播引导（可在页头或右下角「自定义首页」随时恢复）')
}

function restoreQuickStartGuide() {
  guideDismissed.value = false
  guideManualExpanded.value = true
  try {
    window.localStorage.setItem(GUIDE_MANUAL_EXPANDED_KEY, '1')
  } catch {
    // ignore
  }
}

async function copyQuickStartPlayerEndpoint(kind: 'dav' | 'strm') {
  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  const text = kind === 'dav' ? `${origin}/dav/` : '/strm'
  const ok = await copyToClipboard(text)
  guidePlayerCopied.value = true
  if (ok) {
    toast.success(kind === 'dav' ? `已复制 WebDAV 地址：${text}` : '已复制容器媒体库挂载路径：/strm')
  } else {
    toast.info(`请手动复制：${text}`)
  }
}

function dismissHealthBannerForSession() {
  const sig = healthAlertsSig.value
  dismissedHealthSig.value = sig
  try {
    window.sessionStorage.setItem(HOME_HEALTH_DISMISS_STORAGE_KEY, sig)
  } catch {
    // ignore storage quota errors
  }
}

async function handleAckOplogs() {
  if (ackingOplogs.value) return
  ackingOplogs.value = true
  try {
    await ackOperationLogs()
    toast.success('已标记为已读')
    await dash.loadSystemOverview(true)
  } catch {
    // http interceptor already displays error toast
  } finally {
    ackingOplogs.value = false
  }
}

// ── Bottom-Right Floating Customizer Popover ──
const customizerOpen = ref(false)
const fabAnchorRef = ref<HTMLElement | null>(null)
const cpListRef = ref<HTMLElement | null>(null)

function handleOutsideClick(e: MouseEvent) {
  if (!customizerOpen.value) return
  if (fabAnchorRef.value && !fabAnchorRef.value.contains(e.target as Node)) {
    customizerOpen.value = false
  }
}

function toggleEditMode(force?: boolean) {
  editMode.active = typeof force === 'boolean' ? force : !editMode.active
  if (editMode.active) {
    toast.info('已开启自由排版拉伸模式', {
      description: '可长按板块上下调序、点 S/M/L 或拖拽底边/分割条调节比例。',
    })
  }
}

function handleHideWidget(id: HomeWidgetId) {
  toggleVisible(id, false)
  toast.info(`已隐藏「${HOME_WIDGET_META[id].name}」`, {
    description: '点击右下角「自定义首页」可随时重新勾选显示。',
  })
}

function handleResetLayout() {
  resetLayout()
  toast.success('已恢复默认首页排版')
}

// ── 120fps GPU Silky Long-Press Drag inside Customizer Popover List ──
const draggingRowId = ref<HomeWidgetId | null>(null)
const pressingRowId = ref<HomeWidgetId | null>(null)

function onRowPointerDown(e: PointerEvent, id: HomeWidgetId, startIdx: number) {
  const target = e.target as HTMLElement | null
  if (target?.closest('input, button')) return
  e.preventDefault()

  const listEl = cpListRef.value
  if (!listEl) return
  const rows = Array.from(listEl.querySelectorAll<HTMLElement>('[data-cp-row]'))
  const row = rows[startIdx]
  if (!row) return

  const isGrip = Boolean(target?.closest('[data-cp-grip]'))
  const startY = e.clientY
  const slotStep = row.getBoundingClientRect().height + 6
  const maxUp = -startIdx * slotStep
  const maxDown = (rows.length - 1 - startIdx) * slotStep

  let active = false
  let targetIdx = startIdx
  let latestY = startY
  let rafId: number | null = null
  let holdTimer: number | null = null

  const activate = () => {
    active = true
    pressingRowId.value = null
    draggingRowId.value = id
    row.style.transform = 'translate3d(0, 0, 0) scale(1.025)'
  }

  if (isGrip) {
    activate()
  } else {
    pressingRowId.value = id
    holdTimer = window.setTimeout(activate, 190)
  }

  const updateFrame = () => {
    rafId = null
    if (!active) return
    const dy = Math.max(maxUp - 10, Math.min(maxDown + 10, latestY - startY))
    row.style.transform = `translate3d(0, ${dy}px, 0) scale(1.025)`
    const nextTarget = Math.max(0, Math.min(rows.length - 1, startIdx + Math.round(dy / slotStep)))
    if (nextTarget !== targetIdx) {
      targetIdx = nextTarget
      rows.forEach((other, i) => {
        if (i === startIdx) return
        let shift = 0
        if (targetIdx > startIdx && i > startIdx && i <= targetIdx) shift = -slotStep
        else if (targetIdx < startIdx && i >= targetIdx && i < startIdx) shift = slotStep
        other.style.transform = shift ? `translate3d(0, ${shift}px, 0)` : 'translate3d(0, 0, 0)'
      })
    }
  }

  const onMove = (ev: PointerEvent) => {
    latestY = ev.clientY
    if (!active) {
      if (Math.abs(latestY - startY) > 10) {
        if (holdTimer !== null) window.clearTimeout(holdTimer)
        pressingRowId.value = null
      }
      return
    }
    if (rafId === null) rafId = window.requestAnimationFrame(updateFrame)
  }

  const onUp = () => {
    if (holdTimer !== null) window.clearTimeout(holdTimer)
    if (rafId !== null) window.cancelAnimationFrame(rafId)
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
    pressingRowId.value = null

    if (!active) return

    const finalDy = (targetIdx - startIdx) * slotStep
    row.style.transition = 'transform 0.18s cubic-bezier(0.22, 1, 0.36, 1)'
    row.style.transform = `translate3d(0, ${finalDy}px, 0) scale(1)`

    window.setTimeout(() => {
      rows.forEach((r) => {
        r.style.transform = ''
        r.style.transition = ''
      })
      draggingRowId.value = null
      if (targetIdx !== startIdx) {
        reorderToIndex(startIdx, targetIdx)
      }
    }, 185)
  }

  window.addEventListener('pointermove', onMove)
  window.addEventListener('pointerup', onUp)
}

// ── 120fps Direct Card Long-Press Drag-to-Reorder on Homepage Canvas ──
const canvasRef = ref<HTMLElement | null>(null)
const draggingCardId = ref<HomeWidgetId | null>(null)
const pressingCardId = ref<HomeWidgetId | null>(null)

function onCardPointerDown(e: PointerEvent, id: HomeWidgetId) {
  const target = e.target as HTMLElement | null
  if (target?.closest('input, button, a, [data-resize-y]')) return
  const isHandle = Boolean(target?.closest('[data-card-drag]'))
  if (!editMode.active && !isHandle) return

  const canvas = canvasRef.value
  if (!canvas) return
  const el = canvas.querySelector<HTMLElement>(`[data-widget-id="${id}"]`)
  if (!el) return

  const startX = e.clientX
  const startY = e.clientY
  let dragging = false
  let holdTimer: number | null = null
  let rafId: number | null = null
  let latestClientY = startY
  let startScrollY = window.scrollY
  let visibleIds: HomeWidgetId[] = []
  let startVisIdx = -1
  let targetVisIdx = -1
  let rects: Array<{ id: HomeWidgetId; mid: number; height: number; el: HTMLElement }> = []
  let dragHeight = 0

  const startLift = () => {
    dragging = true
    pressingCardId.value = null
    draggingCardId.value = id
    startScrollY = window.scrollY
    visibleIds = layout.order.filter((k) => layout.visible[k])
    startVisIdx = visibleIds.indexOf(id)
    targetVisIdx = startVisIdx
    rects = visibleIds
      .map((k) => {
        const node = canvas.querySelector<HTMLElement>(`[data-widget-id="${k}"]`)
        if (!node) return null
        const r = node.getBoundingClientRect()
        return { id: k, mid: r.top + window.scrollY + r.height / 2, height: r.height, el: node }
      })
      .filter((x): x is NonNullable<typeof x> => x !== null)
    const curRect = rects.find((r) => r.id === id)
    dragHeight = (curRect?.height || 180) + 20
    for (const r of rects) {
      if (r.id !== id) r.el.style.transition = 'transform 0.24s cubic-bezier(0.22, 1, 0.36, 1)'
    }
  }

  if (isHandle) {
    e.preventDefault()
    startLift()
  } else {
    pressingCardId.value = id
    holdTimer = window.setTimeout(startLift, 230)
  }

  const tick = () => {
    rafId = null
    if (!dragging) return
    const edge = 90
    if (latestClientY < edge) window.scrollBy(0, -10)
    else if (latestClientY > window.innerHeight - edge) window.scrollBy(0, 10)

    const dy = latestClientY - startY + (window.scrollY - startScrollY)
    el.style.transform = `translate3d(0, ${dy}px, 0) scale(1.012)`

    const curRect = rects[startVisIdx]
    if (!curRect) return
    const liveCenterY = curRect.mid + dy
    let nextIdx = startVisIdx
    for (let i = 0; i < rects.length; i++) {
      if (i < startVisIdx && liveCenterY < rects[i].mid) {
        nextIdx = i
        break
      }
      if (i > startVisIdx && liveCenterY > rects[i].mid) {
        nextIdx = i
      }
    }
    if (nextIdx !== targetVisIdx) {
      targetVisIdx = nextIdx
      rects.forEach((item, i) => {
        if (i === startVisIdx) return
        let shift = 0
        if (targetVisIdx > startVisIdx && i > startVisIdx && i <= targetVisIdx) shift = -dragHeight
        else if (targetVisIdx < startVisIdx && i >= targetVisIdx && i < startVisIdx) shift = dragHeight
        item.el.style.transform = shift ? `translate3d(0, ${shift}px, 0)` : 'translate3d(0, 0, 0)'
      })
    }
    if (latestClientY < edge || latestClientY > window.innerHeight - edge) {
      rafId = window.requestAnimationFrame(tick)
    }
  }

  const onMove = (ev: PointerEvent) => {
    latestClientY = ev.clientY
    if (!dragging) {
      if (Math.hypot(ev.clientX - startX, ev.clientY - startY) > 10) {
        if (holdTimer !== null) window.clearTimeout(holdTimer)
        pressingCardId.value = null
      }
      return
    }
    ev.preventDefault()
    if (rafId === null) rafId = window.requestAnimationFrame(tick)
  }

  const onUp = () => {
    if (holdTimer !== null) window.clearTimeout(holdTimer)
    if (rafId !== null) window.cancelAnimationFrame(rafId)
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
    pressingCardId.value = null
    draggingCardId.value = null
    for (const r of rects) {
      r.el.style.transform = ''
      r.el.style.transition = ''
    }
    if (!dragging || targetVisIdx === startVisIdx) return
    const targetId = visibleIds[targetVisIdx]
    const fromOrder = layout.order.indexOf(id)
    const toOrder = layout.order.indexOf(targetId)
    if (fromOrder >= 0 && toOrder >= 0) {
      reorderToIndex(fromOrder, toOrder)
      nextTick(() => toast.success(`已调整「${HOME_WIDGET_META[id].name}」位置`))
    }
  }

  window.addEventListener('pointermove', onMove)
  window.addEventListener('pointerup', onUp)
}

// ── Bottom Drag-to-Scale Handle (S <-> M <-> L) ──
function onVerticalResizeStart(e: MouseEvent, id: HomeWidgetId) {
  e.preventDefault()
  e.stopPropagation()
  const startY = e.clientY
  const levels: HomeWidgetSize[] = ['S', 'M', 'L']
  const startIdx = levels.indexOf(layout.sizes[id])
  const onMove = (ev: MouseEvent) => {
    const dy = ev.clientY - startY
    let nextIdx = startIdx
    if (dy > 36) nextIdx = Math.min(2, startIdx + 1)
    else if (dy < -36) nextIdx = Math.max(0, startIdx - 1)
    if (levels[nextIdx] !== layout.sizes[id]) {
      setSize(id, levels[nextIdx])
    }
  }
  const onUp = () => {
    window.removeEventListener('mousemove', onMove)
    window.removeEventListener('mouseup', onUp)
  }
  window.addEventListener('mousemove', onMove)
  window.addEventListener('mouseup', onUp)
}

// ── Center Vertical Split Drag between Activity & Storage ──
const splitterDragging = ref(false)
function onSplitDragStart(e: MouseEvent) {
  e.preventDefault()
  const shell = (e.currentTarget as HTMLElement | null)?.parentElement
  if (!shell) return
  const rect = shell.getBoundingClientRect()
  splitterDragging.value = true
  const onMove = (ev: MouseEvent) => {
    const pct = ((ev.clientX - rect.left) / rect.width) * 100
    setSplitRatio(pct)
  }
  const onUp = () => {
    splitterDragging.value = false
    window.removeEventListener('mousemove', onMove)
    window.removeEventListener('mouseup', onUp)
  }
  window.addEventListener('mousemove', onMove)
  window.addEventListener('mouseup', onUp)
}

const SIZE_KEYS: HomeWidgetSize[] = ['S', 'M', 'L']
const allWidgetIds = computed(() => layout.order)
</script>

<template>
  <div class="w-full pb-20">
    <!-- Fluid Responsive Canvas synced with Topbar (1360 / 1520 / 1680) -->
    <div
      ref="canvasRef"
      class="mx-auto flex w-full flex-col gap-5 px-4 pt-2 sm:px-6 lg:px-7 transition-[max-width] duration-200"
      :class="maxWidthClass"
    >
      <!-- F-068 Zero-Footprint Conditional Health Alert Ribbon (hidden when all healthy) -->
      <div
        v-if="healthAlerts.length > 0 && !healthBannerDismissed"
        class="flex flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-4 py-2.5 shadow-[var(--apple-shadow-card)]"
      >
        <div class="flex flex-wrap items-center gap-2 min-w-0">
          <span class="inline-flex items-center gap-1.5 text-[11.5px] font-semibold text-[hsl(var(--muted-foreground))]">
            <Activity class="h-3.5 w-3.5 text-[var(--apple-gold)]" />
            系统状态提醒
          </span>
          <button
            v-for="pill in healthAlerts"
            :key="pill.key"
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11.5px] font-medium transition hover:opacity-85 cursor-pointer"
            :class="pill.tone === 'rose'
              ? 'border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300'
              : pill.tone === 'emerald'
                ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                : 'border-amber-500/35 bg-amber-500/10 text-amber-800 dark:text-amber-300'"
            :title="pill.detail"
            @click="router.push(pill.to)"
          >
            <AlertTriangle v-if="pill.tone !== 'emerald'" class="h-3 w-3 shrink-0" />
            <span
              v-else
              class="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse shrink-0"
            />
            <span class="font-semibold">{{ pill.label }}</span>
            <span class="hidden sm:inline opacity-75">· {{ pill.detail }}</span>
          </button>
        </div>

        <div class="flex items-center gap-1 shrink-0">
          <button
            v-if="hasOplogsAlert && canAckOplogs"
            type="button"
            class="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-emerald-600 dark:text-emerald-400 hover:bg-emerald-500/15 transition cursor-pointer disabled:opacity-50"
            title="标记已读（不再提醒这些日志）"
            :disabled="ackingOplogs"
            @click="handleAckOplogs"
          >
            <Loader2 v-if="ackingOplogs" class="h-3.5 w-3.5 animate-spin" />
            <Check v-else class="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            class="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:bg-[var(--apple-recessed)] hover:text-[hsl(var(--foreground))] cursor-pointer"
            title="本次会话暂隐提醒条"
            @click="dismissHealthBannerForSession"
          >
            <X class="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      <!-- T19.1: 未配置通知渠道显性提醒横幅 -->
      <div
        v-if="showNotifyUnconfiguredBanner"
        class="flex flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-amber-500/35 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-800 dark:text-amber-300"
      >
        <div class="flex items-center gap-2 min-w-0">
          <AlertTriangle class="h-3.5 w-3.5 shrink-0" />
          <span class="font-medium">未配置通知渠道 —— 任务失败、磁盘异常不会通知你</span>
        </div>
        <div class="flex items-center gap-2 shrink-0">
          <button
            type="button"
            class="rounded-full border border-amber-500/40 bg-amber-500/15 px-3 py-1 text-[11.5px] font-semibold hover:bg-amber-500/25 transition cursor-pointer"
            @click="router.push('/settings?section=notifications')"
          >
            去配置
          </button>
          <button
            type="button"
            class="inline-flex h-6 w-6 items-center justify-center rounded-full hover:bg-amber-500/20 cursor-pointer"
            title="关闭提醒"
            @click="dismissNotifyBanner"
          >
            <X class="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      <!-- Batch UX-2: 可折叠 4 步开播引导卡（4 步全绿自动收起，支持 × 关闭） -->
      <div
        v-if="dash.systemOverview.value && !guideDismissed"
        class="rounded-2xl border border-[var(--apple-hairline)] bg-[var(--apple-surface)] shadow-[var(--apple-shadow-card)] overflow-hidden transition-all"
      >
        <div
          role="button"
          tabindex="0"
          class="flex w-full flex-wrap items-center justify-between gap-2 px-4 py-3 text-left transition-colors hover:bg-[var(--apple-recessed)]/50 cursor-pointer"
          @click="toggleQuickStartExpanded"
          @keydown.enter.prevent="toggleQuickStartExpanded"
        >
          <div class="flex items-center gap-2.5 min-w-0">
            <span
              class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl"
              :class="quickStartAllDone
                ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-300'
                : 'bg-[var(--apple-gold-soft)] text-[var(--apple-gold)]'"
            >
              <Check v-if="quickStartAllDone" class="h-4 w-4" />
              <Rocket v-else class="h-4 w-4" />
            </span>
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-xs sm:text-sm font-semibold text-[hsl(var(--foreground))]">
                  {{ quickStartAllDone ? '5 步开播引导已全部就绪' : '新手 5 步开播引导' }}
                </span>
                <span
                  class="rounded-full px-2 py-0.5 text-[11px] font-semibold"
                  :class="quickStartAllDone
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                    : 'bg-[var(--apple-gold-soft)] text-[var(--apple-gold)]'"
                >
                  {{ quickStartDoneCount }} / {{ quickStartSteps.length }} 已完成
                </span>
              </div>
              <p v-if="!quickStartExpanded" class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                点击展开查看开播清单与一键复制 /dav/ 或 /strm 地址
              </p>
            </div>
          </div>
          <div class="inline-flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              data-testid="home-open-first-play-wizard"
              class="inline-flex items-center gap-1 rounded-full border border-[var(--apple-gold-ring)] bg-[var(--apple-gold-soft)] px-2.5 py-1 text-[11px] font-semibold text-[var(--apple-gold)] transition hover:opacity-90 cursor-pointer"
              @click.stop="firstPlayWizardOpen = true"
            >
              <Play class="h-3 w-3" />
              <span>首次播通检测</span>
            </button>
            <span class="inline-flex items-center gap-1 text-[11.5px] font-medium text-[hsl(var(--muted-foreground))]">
              {{ quickStartExpanded ? '收起' : '展开' }}
              <ChevronDown v-if="quickStartExpanded" class="h-4 w-4" />
              <ChevronRight v-else class="h-4 w-4" />
            </span>
            <button
              type="button"
              title="不再显示开播引导"
              aria-label="关闭开播引导"
              class="inline-flex h-6 w-6 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition-colors hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click.stop="dismissQuickStartGuide"
            >
              <X class="h-3.5 w-3.5" />
            </button>
          </div>
        </div>

        <div
          v-if="quickStartExpanded"
          class="grid gap-2.5 border-t border-[var(--apple-hairline)] p-3.5 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5"
        >
          <div
            v-for="step in quickStartSteps"
            :key="step.num"
            class="flex flex-col justify-between gap-2.5 rounded-xl border p-3 transition-colors"
            :class="step.done
              ? 'border-emerald-500/30 bg-emerald-500/[0.06]'
              : 'border-[var(--apple-hairline)] bg-[var(--apple-recessed)]/45'"
          >
            <div class="flex items-start gap-2.5">
              <span
                class="mt-0.5 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[11px] font-bold"
                :class="step.done
                  ? 'bg-emerald-500 text-white'
                  : 'bg-[var(--apple-gold)] text-white dark:text-[#12100d]'"
              >
                <Check v-if="step.done" class="h-3 w-3" />
                <span v-else>{{ step.num }}</span>
              </span>
              <div class="min-w-0">
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ step.title }}</div>
                <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ step.desc }}</p>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-1.5 pt-0.5">
              <template v-if="step.num === 4">
                <div class="w-full space-y-1.5">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2 py-1 text-[10.5px] font-medium text-[hsl(var(--foreground))] hover:border-[var(--apple-gold-ring)] cursor-pointer"
                      @click="router.push('/settings?section=media_library&sub=targets')"
                    >
                      关联 Emby / 飞牛
                    </button>
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2 py-1 text-[10.5px] font-medium text-[hsl(var(--foreground))] hover:border-[var(--apple-gold-ring)] cursor-pointer"
                      @click="copyQuickStartPlayerEndpoint('strm')"
                    >
                      <Copy class="h-3 w-3" />
                      复制 /strm 路径
                    </button>
                  </div>
                  <div class="flex flex-wrap items-center gap-1.5">
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2 py-1 text-[10.5px] font-medium text-[hsl(var(--foreground))] hover:border-[var(--apple-gold-ring)] cursor-pointer"
                      @click="router.push('/settings?section=dl302&sub=webdav')"
                    >
                      配置 WebDAV (/dav/)
                    </button>
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 rounded-lg border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-2 py-1 text-[10.5px] font-medium text-[hsl(var(--foreground))] hover:border-[var(--apple-gold-ring)] cursor-pointer"
                      @click="copyQuickStartPlayerEndpoint('dav')"
                    >
                      <Copy class="h-3 w-3" />
                      复制 /dav/ 地址
                    </button>
                  </div>
                  <button
                    type="button"
                    class="inline-flex items-center gap-0.5 pt-0.5 text-[10px] font-medium text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--primary))] cursor-pointer"
                    @click="router.push('/settings?section=dl302&sub=proxy')"
                  >
                    外网直连 Emby 免吃家庭上行带宽？开启 8097 透明反代 →
                  </button>
                </div>
              </template>
              <button
                v-else
                type="button"
                class="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition cursor-pointer"
                :class="step.done
                  ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 hover:bg-emerald-500/20'
                  : 'border-[var(--apple-gold-ring)] bg-[var(--apple-gold-soft)] text-[var(--apple-gold)] hover:opacity-90'"
                @click="(step as any).openWizard ? (firstPlayWizardOpen = true) : router.push(step.to)"
              >
                {{ step.actionLabel }}
                <ArrowRight class="h-3 w-3" />
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- Edit Mode Helper Banner -->
      <div
        v-if="editMode.active"
        class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[var(--apple-gold-ring)] bg-[var(--apple-gold-soft)] px-4 py-2.5 text-xs sm:text-sm"
      >
        <div>
          <strong class="text-[var(--apple-gold)]">✦ 仪表板自由排版模式</strong>
          <span class="ml-2 text-[hsl(var(--muted-foreground))]">
            长按板块卡片或拖动右上角 <b>⋮⋮</b> 丝滑调序 · 点 <b>S / M / L</b> 或拖底边/分割条调节比例
          </span>
        </div>
        <button
          type="button"
          class="rounded-full bg-[hsl(var(--foreground))] px-4 py-1.5 text-xs font-semibold text-[hsl(var(--background))] transition hover:opacity-90 cursor-pointer"
          @click="toggleEditMode(false)"
        >
          完成排版
        </button>
      </div>

      <!-- Render Dynamic Ordered Slots -->
      <template v-for="slot in renderSlots" :key="slot.type === 'single' ? slot.id : `pair-${slot.left}-${slot.right}`">
        <!-- ═══ SINGLE SLOT ═══ -->
        <section
          v-if="slot.type === 'single'"
          :data-widget-id="slot.id"
          class="home-widget relative"
          :class="{
            'home-widget--edit': editMode.active,
            'home-widget--pressing': pressingCardId === slot.id,
            'home-widget--dragging': draggingCardId === slot.id,
          }"
          @pointerdown="onCardPointerDown($event, slot.id)"
        >
          <!-- Floating Edit Toolbar -->
          <div v-if="editMode.active" class="widget-ctrl-bar">
            <span data-card-drag class="widget-ctrl-drag" title="按住上下拖动调序">
              <GripVertical class="h-3 w-3" />
              {{ HOME_WIDGET_META[slot.id].name }}
            </span>
            <div class="inline-flex gap-0.5 rounded-full bg-[var(--apple-recessed)] p-0.5">
              <button
                v-for="sz in SIZE_KEYS"
                :key="sz"
                type="button"
                class="rounded-full px-2 py-0.5 text-[11px] font-semibold transition cursor-pointer"
                :class="layout.sizes[slot.id] === sz ? 'bg-[var(--apple-gold)] text-white dark:text-[#12100d]' : 'text-[hsl(var(--muted-foreground))]'"
                @click.stop="setSize(slot.id, sz)"
              >
                {{ HOME_WIDGET_META[slot.id].sizeLabels[sz] }}
              </button>
            </div>
            <button
              type="button"
              class="inline-flex h-5 w-5 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:bg-rose-500/15 hover:text-rose-500 cursor-pointer"
              title="隐藏此板块"
              @click.stop="handleHideWidget(slot.id)"
            >
              <X class="h-3 w-3" />
            </button>
          </div>

          <!-- 1. Compact Flagship 3-Card Cinema Hero + Live 5-KPI Ribbon -->
          <div
            v-if="slot.id === 'hero'"
            class="relative overflow-hidden rounded-[26px] border border-[var(--apple-hairline)] bg-[var(--apple-surface)] shadow-[var(--apple-shadow-card)] transition-all"
            :class="layout.sizes.hero === 'S' ? 'px-5 py-3.5' : layout.sizes.hero === 'L' ? 'px-8 py-7' : 'px-6 py-5'"
          >
            <div class="pointer-events-none absolute -top-24 -right-12 h-80 w-80 rounded-full bg-[var(--apple-gold-soft)] blur-3xl" />

            <div class="relative z-[2] grid items-center gap-6 lg:grid-cols-[minmax(0,1.28fr)_auto]">
              <div class="min-w-0">
                <div class="flex items-center justify-between gap-2">
                  <div class="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] font-bold tracking-[0.11em] text-[var(--apple-gold)]">
                    <span class="h-2 w-2 shrink-0 rounded-full bg-emerald-500 shadow-[0_0_0_4px_rgba(16,185,129,0.16)]" />
                    <span class="hidden min-[390px]:inline">CLOUDAUTOSTRM · MEDIA STUDIO ·</span>
                    <span class="whitespace-nowrap">自动化引擎运行中</span>
                  </div>
                  <button
                    type="button"
                    data-testid="home-header-customize-btn"
                    aria-label="自定义首页排版"
                    title="自定义首页排版"
                    class="inline-flex shrink-0 items-center gap-1 rounded-full border border-[var(--apple-hairline)] bg-[var(--apple-recessed)] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--muted-foreground))] transition hover:border-[var(--apple-gold-ring)] hover:text-[hsl(var(--foreground))] cursor-pointer"
                    @click.stop="customizerOpen = !customizerOpen"
                  >
                    <SlidersHorizontal class="h-3 w-3" />
                    <span class="hidden sm:inline">自定义排版</span>
                  </button>
                </div>

                <div class="mt-2 flex flex-wrap items-center gap-4">
                  <h1
                    class="font-bold tracking-[-0.035em] text-[hsl(var(--foreground))] whitespace-nowrap"
                    :class="layout.sizes.hero === 'S' ? 'text-[22px]' : layout.sizes.hero === 'L' ? 'text-[34px]' : 'text-[28px] sm:text-[30px]'"
                  >
                    私人影院，静默运转
                  </h1>

                  <form
                    class="flex min-w-[240px] max-w-[500px] flex-1 items-center gap-2 rounded-full border border-[var(--apple-hairline)] bg-[var(--apple-recessed)] py-1 pr-1 pl-4"
                    @submit.prevent="goDiscover"
                  >
                    <Search class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <input
                      v-model="searchInput"
                      type="text"
                      placeholder="搜索片名、剧集或 TMDB，立刻加入追更…"
                      class="min-w-0 flex-1 bg-transparent text-sm text-[hsl(var(--foreground))] outline-none placeholder:text-[hsl(var(--muted-foreground)/0.65)]"
                    />
                    <button
                      type="submit"
                      class="h-9 shrink-0 rounded-full bg-[hsl(var(--foreground))] px-5 text-[13px] font-semibold text-[hsl(var(--background))] transition hover:opacity-90 cursor-pointer"
                    >
                      搜索
                    </button>
                  </form>
                </div>

                <!-- Live KPI Ribbon: 手机端 2 列整齐网格（5 项时空间使用横跨 2 列避免落单），桌面端紧凑横向胶囊 -->
                <div class="mt-3.5 grid grid-cols-2 gap-2 sm:flex sm:flex-wrap sm:items-center">
                  <button
                    type="button"
                    class="hero-kpi-pill"
                    @click="router.push('/tasks')"
                  >
                    <span class="hero-kpi-label">追剧任务</span>
                    <span class="hero-kpi-val">
                      <b>{{ dash.activeTaskCount.value }}</b>
                      <span v-if="dash.todayUpdateCount.value > 0" class="rounded-full bg-[var(--apple-gold-soft)] px-1.5 py-0.5 text-[10px] font-semibold text-[var(--apple-gold)]">
                        今日 {{ dash.todayUpdateCount.value }}
                      </span>
                    </span>
                  </button>
                  <button type="button" class="hero-kpi-pill" @click="router.push('/tasks')">
                    <span class="hero-kpi-label">本月转存</span>
                    <span class="hero-kpi-val"><b>{{ dash.monthSuccessCount.value }}</b></span>
                  </button>
                  <button
                    type="button"
                    class="hero-kpi-pill"
                    :class="(dash.systemOverview.value?.oplogs?.failed || 0) <= 0 ? 'col-span-2 sm:col-span-1' : ''"
                    @click="router.push('/drives')"
                  >
                    <span class="hero-kpi-label">空间使用</span>
                    <span class="hero-kpi-val">
                      <b>{{ dash.capacityUsageText.value }}</b>
                      <span class="text-[11px] opacity-75">{{ dash.capacityUsedShort.value }}</span>
                    </span>
                  </button>
                  <button type="button" class="hero-kpi-pill" @click="router.push('/logs')">
                    <span class="hero-kpi-label">成功率</span>
                    <span class="hero-kpi-val"><b class="text-emerald-600 dark:text-emerald-400">{{ dash.successRateText.value }}</b></span>
                  </button>
                  <button type="button" class="hero-kpi-pill" @click="router.push('/tasks')">
                    <span class="hero-kpi-label">追更最新</span>
                    <span class="hero-kpi-val"><b class="text-[var(--apple-gold)]">{{ dash.updateProgressStats.value.rateText }}</b></span>
                  </button>
                  <button
                    v-if="(dash.systemOverview.value?.oplogs?.failed || 0) > 0"
                    type="button"
                    class="hero-kpi-pill border-rose-500/35 bg-rose-500/10"
                    :title="failedModulesTitle"
                    @click="router.push('/logs?status=failed&hours=24')"
                  >
                    <span class="hero-kpi-label text-rose-600 dark:text-rose-400">24h 异常</span>
                    <span class="hero-kpi-val"><b class="text-rose-600 dark:text-rose-400">{{ dash.systemOverview.value?.oplogs?.failed }}</b></span>
                  </button>
                </div>
              </div>

              <!-- Compact 3-Card Real Poster Showcase (hidden in S size or narrow screens) -->
              <div
                v-if="layout.sizes.hero !== 'S'"
                class="relative hidden h-[156px] w-[320px] shrink-0 lg:block"
                :class="layout.sizes.hero === 'L' ? 'scale-108 origin-right' : ''"
              >
                <!-- Left card -->
                <div
                  class="absolute top-3 left-4 h-[134px] w-[96px] -rotate-[7deg] overflow-hidden rounded-2xl shadow-xl transition hover:-translate-y-1 hover:z-10 cursor-pointer"
                  style="background: linear-gradient(155deg,#642f3a,#241115)"
                  @click="hotItems[1] && handleAddFromDouban(hotItems[1])"
                >
                  <img v-if="hotItems[1] && bestPoster(hotItems[1])" :src="bestPoster(hotItems[1])" :alt="hotItems[1].title" class="h-full w-full object-cover" />
                  <div class="absolute inset-0 flex flex-col justify-between bg-gradient-to-t from-black/75 via-transparent to-black/25 p-2 text-white">
                    <span v-if="hotItems[1]?.rating?.value" class="self-start rounded-full bg-black/55 px-1.5 py-0.5 text-[9.5px] font-semibold text-[#f3cc7c]">★ {{ hotItems[1].rating.value }}</span>
                    <div class="truncate text-[11px] font-semibold">{{ hotItems[1]?.title || '精选热播' }}</div>
                  </div>
                </div>
                <!-- Right card -->
                <div
                  class="absolute top-3.5 right-2 h-[134px] w-[96px] rotate-[7deg] overflow-hidden rounded-2xl shadow-xl transition hover:-translate-y-1 hover:z-10 cursor-pointer"
                  style="background: linear-gradient(155deg,#6b4e2b,#1d160f)"
                  @click="hotItems[2] && handleAddFromDouban(hotItems[2])"
                >
                  <img v-if="hotItems[2] && bestPoster(hotItems[2])" :src="bestPoster(hotItems[2])" :alt="hotItems[2].title" class="h-full w-full object-cover" />
                  <div class="absolute inset-0 flex flex-col justify-between bg-gradient-to-t from-black/75 via-transparent to-black/25 p-2 text-white">
                    <span v-if="hotItems[2]?.rating?.value" class="self-start rounded-full bg-black/55 px-1.5 py-0.5 text-[9.5px] font-semibold text-[#f3cc7c]">★ {{ hotItems[2].rating.value }}</span>
                    <div class="truncate text-[11px] font-semibold">{{ hotItems[2]?.title || '高分佳作' }}</div>
                  </div>
                </div>
                <!-- Front hero card -->
                <div
                  class="absolute top-0 left-[102px] z-[3] h-[152px] w-[110px] overflow-hidden rounded-2xl border border-amber-200/40 shadow-2xl transition hover:-translate-y-1 cursor-pointer"
                  style="background: linear-gradient(155deg,#274f68,#101d28)"
                  @click="hotItems[0] && handleAddFromDouban(hotItems[0])"
                >
                  <img v-if="hotItems[0] && bestPoster(hotItems[0])" :src="bestPoster(hotItems[0])" :alt="hotItems[0].title" class="h-full w-full object-cover" />
                  <div class="absolute inset-0 flex flex-col justify-between bg-gradient-to-t from-black/80 via-transparent to-black/25 p-2.5 text-white">
                    <span class="self-start rounded-full bg-black/58 px-2 py-0.5 text-[9.5px] font-semibold text-[#f3cc7c]">
                      {{ hotItems[0]?.rating?.value ? `热播 · ${hotItems[0].rating.value}` : '热门精选' }}
                    </span>
                    <div>
                      <div class="truncate text-[12px] font-bold">{{ hotItems[0]?.title || '私人影院' }}</div>
                      <div class="truncate text-[9.5px] text-white/80">{{ hotItems[0]?.year || '点击一键追剧' }}</div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- 2. Top Priority: 正在热播 (7 Lush Borderless Posters in M) -->
          <div v-else-if="slot.id === 'hot'" class="space-y-3.5">
            <div class="flex flex-wrap items-center justify-between gap-2.5 px-0.5">
              <div class="flex flex-wrap items-baseline gap-2">
                <h2 class="text-[20px] font-semibold tracking-[-0.03em] text-[hsl(var(--foreground))]">正在热播</h2>
                <span class="text-[12.5px] text-[hsl(var(--muted-foreground))]">· 轻触海报即可自动识别 TMDB 并一键追剧</span>
              </div>

              <div class="flex max-w-full items-center gap-2.5 sm:gap-3">
                <div v-if="categories.length > 1" class="flex max-w-[calc(100vw-8.5rem)] items-center gap-0.5 overflow-x-auto rounded-full bg-[var(--apple-recessed)] p-[3px] no-scrollbar sm:max-w-none">
                  <button
                    v-for="cat in categories.slice(0, 4)"
                    :key="cat.key"
                    type="button"
                    class="shrink-0 rounded-full px-3 py-1 text-[12px] font-medium transition cursor-pointer sm:px-3.5"
                    :class="hotCategory === cat.key
                      ? 'bg-[var(--apple-pill-active)] text-[hsl(var(--foreground))] font-semibold shadow-sm'
                      : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                    @click="hotCategory = cat.key"
                  >
                    {{ cat.label }}
                  </button>
                </div>
                <button
                  type="button"
                  class="inline-flex shrink-0 items-center gap-1 text-[13px] font-medium text-[var(--apple-gold)] transition hover:opacity-80 cursor-pointer"
                  @click="router.push('/discover')"
                >
                  <span>查看全部</span>
                  <ArrowRight class="h-3.5 w-3.5" />
                </button>
              </div>
            </div>

            <div v-if="hotLoading && !visibleHotItems.length" class="grid" :class="hotGridClass">
              <div v-for="i in 7" :key="i" class="space-y-2">
                <div class="aspect-[2/2.86] animate-pulse rounded-[18px] bg-[hsl(var(--muted))]" />
                <div class="h-3.5 w-3/4 animate-pulse rounded bg-[hsl(var(--muted))]" />
              </div>
            </div>

            <div
              v-else-if="!visibleHotItems.length"
              class="flex flex-col items-center justify-center gap-2 rounded-[18px] border border-dashed border-[var(--apple-hairline)] bg-[var(--apple-recessed)]/60 py-10 px-4 text-center"
            >
              <Film class="h-7 w-7 text-[hsl(var(--muted-foreground)/0.55)]" />
              <div class="text-xs font-medium text-[hsl(var(--foreground))]">
                {{ hotFailed ? hotFailMessage : '当前分类暂无推荐片单' }}
              </div>
              <p class="max-w-sm text-[11px] text-[hsl(var(--muted-foreground))]">
                若服务器在海外或网络受限，可重试或直接前往「影视发现」切换 TMDB 榜单。
              </p>
              <div class="mt-1 flex flex-wrap items-center justify-center gap-2">
                <button
                  type="button"
                  class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3.5 py-1.5 text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                  @click="refetchHot()"
                >
                  重新加载
                </button>
                <button
                  type="button"
                  class="rounded-full bg-[hsl(var(--primary))] px-3.5 py-1.5 text-xs font-medium text-[hsl(var(--primary-foreground))] hover:opacity-90 cursor-pointer"
                  @click="router.push('/discover?tab=tmdb')"
                >
                  前往 TMDB 榜单
                </button>
              </div>
            </div>

            <div v-else class="grid" :class="hotGridClass">
              <div v-for="item in visibleHotItems" :key="item.id" class="group cursor-pointer" @click="handleAddFromDouban(item)">
                <div class="relative aspect-[2/2.86] overflow-hidden rounded-[18px] bg-[hsl(var(--muted))] shadow-[0_14px_28px_-14px_rgba(0,0,0,0.4)] transition-transform duration-300 group-hover:-translate-y-1.5">
                  <img
                    v-if="bestPoster(item)"
                    :src="bestPoster(item)"
                    :alt="item.title"
                    class="h-full w-full object-cover transition-transform duration-500 ease-out group-hover:scale-105"
                    loading="lazy"
                  />
                  <div v-else class="flex h-full items-center justify-center">
                    <Film class="h-8 w-8 text-[hsl(var(--muted-foreground)/0.4)]" />
                  </div>

                  <div
                    v-if="item.rating?.value"
                    class="absolute top-2.5 left-2.5 inline-flex items-center gap-1 rounded-full border border-white/15 bg-black/44 px-2.5 py-0.5 text-[11px] font-semibold text-[#f3cc7c] tabular-nums backdrop-blur-md"
                  >
                    <Star class="h-2.5 w-2.5 fill-[#f3cc7c] text-[#f3cc7c]" />
                    <span>{{ item.rating.value }}</span>
                  </div>

                  <div
                    v-if="itemTracked(item)"
                    class="absolute top-2.5 right-2.5 inline-flex h-6 w-6 items-center justify-center rounded-full bg-emerald-500/90 text-white shadow-md"
                    title="已在追剧列表中"
                  >
                    <Check class="h-3.5 w-3.5" />
                  </div>

                  <!-- Poster-bleed frosted glass bar + solid high-contrast CTA -->
                  <div class="absolute inset-x-0 bottom-0 flex items-end bg-gradient-to-t from-black/55 via-black/15 to-transparent p-2 opacity-0 transition-opacity duration-200 group-hover:opacity-100 [@media(hover:none)]:opacity-100">
                    <div class="glass-poster-bar flex w-full items-center gap-2 rounded-[14px] p-1.5">
                      <span class="hidden min-w-0 flex-1 truncate pl-1.5 text-[11px] font-medium opacity-90 sm:block">
                        {{ item.year || '热播中' }}
                      </span>
                      <button
                        type="button"
                        class="glass-cta-solid inline-flex h-8 w-full shrink-0 items-center justify-center gap-1 rounded-full px-3 text-[12px] font-semibold transition active:scale-[0.98] disabled:opacity-60 cursor-pointer sm:w-auto"
                        :disabled="resolvingHotId === String(item.id || '')"
                        @click.stop="handleAddFromDouban(item)"
                      >
                        <Loader2 v-if="resolvingHotId === String(item.id || '')" class="h-3.5 w-3.5 animate-spin" />
                        <component v-else :is="itemTracked(item) ? Pencil : Plus" class="h-3.5 w-3.5" />
                        <span>{{ resolvingHotId === String(item.id || '') ? '识别中' : (itemTracked(item) ? '编辑' : '追剧') }}</span>
                      </button>
                    </div>
                  </div>
                </div>

                <div class="mt-2 px-0.5">
                  <p class="truncate text-[13.5px] font-semibold tracking-[-0.015em] text-[hsl(var(--foreground))]" :title="item.title">
                    {{ item.title }}
                  </p>
                  <div class="mt-0.5 flex items-center justify-between text-[11.5px] text-[hsl(var(--muted-foreground))]">
                    <span>{{ item.year || '热播中' }}</span>
                    <span v-if="itemTracked(item)" class="rounded-full bg-emerald-500/12 px-2 py-0.2 text-[10px] font-semibold text-emerald-600 dark:text-emerald-400">
                      已订阅
                    </span>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- 3. Slimmed 7-Column Horizontal Drama Calendar -->
          <DramaCalendar v-else-if="slot.id === 'calendar'" :size="layout.sizes.calendar" />

          <!-- 4/5. Standalone Full-Width Activity or Storage -->
          <DramaDashboard
            v-else-if="slot.id === 'activity' || slot.id === 'storage'"
            :section="slot.id"
            :size="layout.sizes[slot.id]"
          />

          <!-- Bottom Drag-to-Scale Handle -->
          <div
            v-if="editMode.active"
            data-resize-y
            class="resize-handle-y"
            title="按住上下拖动调节模块比例"
            @mousedown="onVerticalResizeStart($event, slot.id)"
          >
            <span class="h-[3px] w-5 rounded-full bg-current opacity-70" />
            <span>上下拖拽缩放</span>
          </div>
        </section>

        <!-- ═══ PAIRED SPLIT SLOT (Activity & Storage Side-by-Side with Draggable Splitter) ═══ -->
        <section v-else class="flex flex-col gap-4 lg:flex-row lg:items-stretch lg:gap-0">
          <!-- Left Pane -->
          <div
            :data-widget-id="slot.left"
            class="home-widget relative min-w-0 lg:shrink-0"
            :class="{
              'home-widget--edit': editMode.active,
              'home-widget--pressing': pressingCardId === slot.left,
              'home-widget--dragging': draggingCardId === slot.left,
            }"
            :style="{ '--pane-flex': `0 0 calc(${layout.splitRatio}% - 8px)` }"
            style="flex: var(--pane-flex, 1 1 auto)"
            @pointerdown="onCardPointerDown($event, slot.left)"
          >
            <div v-if="editMode.active" class="widget-ctrl-bar">
              <span data-card-drag class="widget-ctrl-drag"><GripVertical class="h-3 w-3" />{{ HOME_WIDGET_META[slot.left].name }}</span>
              <div class="inline-flex gap-0.5 rounded-full bg-[var(--apple-recessed)] p-0.5">
                <button
                  v-for="sz in SIZE_KEYS"
                  :key="sz"
                  type="button"
                  class="rounded-full px-2 py-0.5 text-[11px] font-semibold transition cursor-pointer"
                  :class="layout.sizes[slot.left] === sz ? 'bg-[var(--apple-gold)] text-white dark:text-[#12100d]' : 'text-[hsl(var(--muted-foreground))]'"
                  @click.stop="setSize(slot.left, sz)"
                >
                  {{ HOME_WIDGET_META[slot.left].sizeLabels[sz] }}
                </button>
              </div>
              <button
                type="button"
                class="inline-flex h-5 w-5 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:bg-rose-500/15 hover:text-rose-500 cursor-pointer"
                @click.stop="handleHideWidget(slot.left)"
              >
                <X class="h-3 w-3" />
              </button>
            </div>

            <DramaDashboard :section="slot.left === 'activity' ? 'activity' : 'storage'" :size="layout.sizes[slot.left]" />

            <div
              v-if="editMode.active"
              data-resize-y
              class="resize-handle-y"
              @mousedown="onVerticalResizeStart($event, slot.left)"
            >
              <span class="h-[3px] w-5 rounded-full bg-current opacity-70" />
              <span>拖拽缩放</span>
            </div>
          </div>

          <!-- Interactive Center Vertical Splitter (Desktop Only) -->
          <div
            class="group relative hidden w-4 shrink-0 cursor-col-resize items-center justify-center select-none lg:flex"
            title="按住左右拖动调节两栏比例，双击恢复 53:47"
            @mousedown="onSplitDragStart"
            @dblclick="setSplitRatio(53)"
          >
            <div
              class="rounded-full transition-all"
              :class="editMode.active || splitterDragging
                ? 'h-16 w-[5px] bg-[var(--apple-gold)] shadow-[0_0_0_4px_var(--apple-gold-soft)]'
                : 'h-10 w-1 bg-[var(--apple-hairline)] group-hover:h-16 group-hover:w-[5px] group-hover:bg-[var(--apple-gold)]'"
            />
            <span
              class="pointer-events-none absolute top-1/2 left-1/2 z-30 -translate-x-1/2 -translate-y-1/2 rounded-full bg-[#1d1d1f] px-2.5 py-0.5 text-[11px] font-bold whitespace-nowrap text-[#f3cc7c] tabular-nums shadow-lg transition-opacity"
              :class="splitterDragging ? 'opacity-100' : 'opacity-0 group-hover:opacity-100'"
            >
              {{ layout.splitRatio }}% / {{ 100 - layout.splitRatio }}%
            </span>
          </div>

          <!-- Right Pane -->
          <div
            :data-widget-id="slot.right"
            class="home-widget relative min-w-0 flex-1"
            :class="{
              'home-widget--edit': editMode.active,
              'home-widget--pressing': pressingCardId === slot.right,
              'home-widget--dragging': draggingCardId === slot.right,
            }"
            @pointerdown="onCardPointerDown($event, slot.right)"
          >
            <div v-if="editMode.active" class="widget-ctrl-bar">
              <span data-card-drag class="widget-ctrl-drag"><GripVertical class="h-3 w-3" />{{ HOME_WIDGET_META[slot.right].name }}</span>
              <div class="inline-flex gap-0.5 rounded-full bg-[var(--apple-recessed)] p-0.5">
                <button
                  v-for="sz in SIZE_KEYS"
                  :key="sz"
                  type="button"
                  class="rounded-full px-2 py-0.5 text-[11px] font-semibold transition cursor-pointer"
                  :class="layout.sizes[slot.right] === sz ? 'bg-[var(--apple-gold)] text-white dark:text-[#12100d]' : 'text-[hsl(var(--muted-foreground))]'"
                  @click.stop="setSize(slot.right, sz)"
                >
                  {{ HOME_WIDGET_META[slot.right].sizeLabels[sz] }}
                </button>
              </div>
              <button
                type="button"
                class="inline-flex h-5 w-5 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:bg-rose-500/15 hover:text-rose-500 cursor-pointer"
                @click.stop="handleHideWidget(slot.right)"
              >
                <X class="h-3 w-3" />
              </button>
            </div>

            <DramaDashboard :section="slot.right === 'storage' ? 'storage' : 'activity'" :size="layout.sizes[slot.right]" />

            <div
              v-if="editMode.active"
              data-resize-y
              class="resize-handle-y"
              @mousedown="onVerticalResizeStart($event, slot.right)"
            >
              <span class="h-[3px] w-5 rounded-full bg-current opacity-70" />
              <span>拖拽缩放</span>
            </div>
          </div>
        </section>
      </template>

      <!-- All Hidden Fallback -->
      <div
        v-if="!renderSlots.length"
        class="flex flex-col items-center justify-center gap-3 rounded-[26px] border border-dashed border-[var(--apple-hairline)] py-20 text-center"
      >
        <p class="text-sm text-[hsl(var(--muted-foreground))]">当前所有首页板块均已隐藏</p>
        <button
          type="button"
          class="rounded-full bg-[hsl(var(--foreground))] px-5 py-2 text-xs font-semibold text-[hsl(var(--background))] cursor-pointer"
          @click="handleResetLayout"
        >
          恢复默认首页
        </button>
      </div>
    </div>

    <!-- ===== Bottom-Right Floating Customize Homepage FAB + Upward 99% Opaque Popover ===== -->
    <div
      ref="fabAnchorRef"
      class="fixed right-4 bottom-[calc(84px+env(safe-area-inset-bottom,0px))] flex flex-col items-end md:right-6 md:bottom-6"
      :class="customizerOpen ? 'z-[60]' : 'z-30 md:z-50'"
    >
      <Transition name="fab-pop">
        <div
          v-if="customizerOpen"
          class="mb-3 flex max-h-[calc(100dvh-10rem)] w-[368px] max-w-[calc(100vw-2rem)] flex-col gap-3 overflow-y-auto overscroll-contain rounded-[24px] border border-[var(--apple-hairline)] bg-[rgba(253,252,249,0.99)] p-4 shadow-2xl dark:bg-[rgba(24,23,21,0.99)]"
        >
          <div class="flex items-start justify-between gap-2">
            <div>
              <div class="text-[15px] font-bold tracking-[-0.02em] text-[hsl(var(--foreground))]">自定义首页仪表板</div>
              <div class="mt-0.5 text-[11.5px] text-[hsl(var(--muted-foreground))]">勾选显隐 · 长按丝滑上下拖动调序</div>
            </div>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-full bg-[var(--apple-recessed)] px-2.5 py-1 text-[11px] font-semibold text-[hsl(var(--muted-foreground))] transition hover:bg-[var(--apple-gold-soft)] hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click="handleResetLayout"
            >
              <RotateCcw class="h-3 w-3" />
              恢复默认
            </button>
          </div>

          <!-- Visual Resize Mode Toggle -->
          <div class="flex items-center justify-between gap-3 rounded-2xl border border-[var(--apple-gold-ring)] bg-[var(--apple-gold-soft)] px-3 py-2.5">
            <div>
              <div class="text-[12.5px] font-semibold text-[var(--apple-gold)]">可视化快捷拉伸模式</div>
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">开启后支持卡片长按拖序 + S/M/L 缩放</div>
            </div>
            <button
              type="button"
              role="switch"
              :aria-checked="editMode.active"
              class="relative h-[22px] w-10 shrink-0 rounded-full transition-colors cursor-pointer"
              :class="editMode.active ? 'bg-[var(--apple-gold)]' : 'bg-black/20 dark:bg-white/20'"
              @click="toggleEditMode()"
            >
              <span
                class="absolute top-[2px] left-[2px] h-[18px] w-[18px] rounded-full bg-white shadow transition-transform"
                :class="editMode.active ? 'translate-x-[18px]' : 'translate-x-0'"
              />
            </button>
          </div>

          <div class="flex items-center justify-between px-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span><b class="text-[var(--apple-gold)]">按住 ⋮⋮ 或长按任意行</b>上下拖动</span>
            <span>动态与存储相邻自动并排</span>
          </div>

          <!-- Silky GPU Long-Press Reorder List -->
          <div ref="cpListRef" class="flex flex-col gap-1.5 select-none">
            <div
              v-for="(id, idx) in allWidgetIds"
              :key="id"
              data-cp-row
              class="cp-drag-row flex items-center justify-between gap-2 rounded-[13px] border border-[var(--apple-hairline)] bg-[var(--apple-recessed)] px-2.5 py-2"
              :class="{
                'cp-drag-row--pressing': pressingRowId === id,
                'cp-drag-row--dragging': draggingRowId === id,
              }"
              @pointerdown="onRowPointerDown($event, id, idx)"
            >
              <span data-cp-grip class="flex shrink-0 cursor-grab items-center text-[hsl(var(--muted-foreground)/0.7)] hover:text-[var(--apple-gold)]">
                <GripVertical class="h-4 w-4" />
              </span>
              <input
                type="checkbox"
                :checked="layout.visible[id]"
                class="h-4 w-4 shrink-0 cursor-pointer rounded accent-amber-600"
                @click.stop
                @change="toggleVisible(id, ($event.target as HTMLInputElement).checked)"
              />
              <div class="pointer-events-none min-w-0 flex-1">
                <div class="flex items-center gap-1.5 text-[13px] font-semibold text-[hsl(var(--foreground))]">
                  <span class="truncate">{{ HOME_WIDGET_META[id].name }}</span>
                  <span
                    v-if="isOpsPaired && (id === 'activity' || id === 'storage')"
                    class="rounded-full bg-[var(--apple-gold-soft)] px-1.5 py-0.2 text-[9.5px] font-semibold text-[var(--apple-gold)]"
                  >
                    并排
                  </span>
                </div>
                <div class="truncate text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ HOME_WIDGET_META[id].desc }}</div>
              </div>
              <div class="flex shrink-0 items-center gap-1" @click.stop>
                <button
                  type="button"
                  :disabled="idx === 0"
                  class="inline-flex h-6 w-6 items-center justify-center rounded-lg border border-[var(--apple-hairline)] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] disabled:opacity-30 cursor-pointer"
                  @click="moveItem(id, -1)"
                >
                  <ArrowUp class="h-3 w-3" />
                </button>
                <button
                  type="button"
                  :disabled="idx === allWidgetIds.length - 1"
                  class="inline-flex h-6 w-6 items-center justify-center rounded-lg border border-[var(--apple-hairline)] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] disabled:opacity-30 cursor-pointer"
                  @click="moveItem(id, 1)"
                >
                  <ArrowDown class="h-3 w-3" />
                </button>
              </div>
            </div>
          </div>

          <!-- Canvas Width & Split Ratio Quick Controls -->
          <div class="space-y-2 border-t border-[var(--apple-hairline)] pt-2.5 text-[11.5px]">
            <div class="flex items-center justify-between gap-2">
              <span class="font-semibold text-[hsl(var(--muted-foreground))]">宽屏上限</span>
              <div class="inline-flex gap-0.5 rounded-full bg-[var(--apple-recessed)] p-0.5">
                <button
                  v-for="opt in ([{ k: 'compact', l: '1360' }, { k: 'wide', l: '1520' }, { k: 'ultra', l: '1680' }] as const)"
                  :key="opt.k"
                  type="button"
                  class="rounded-full px-2.5 py-0.5 text-[11px] font-medium transition cursor-pointer"
                  :class="layout.canvasWidth === opt.k ? 'bg-[var(--apple-pill-active)] font-semibold text-[hsl(var(--foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="setCanvasWidth(opt.k)"
                >
                  {{ opt.l }}
                </button>
              </div>
            </div>
            <div v-if="isOpsPaired" class="flex items-center justify-between gap-2">
              <span class="font-semibold text-[hsl(var(--muted-foreground))]">并排左右比例</span>
              <div class="inline-flex gap-0.5 rounded-full bg-[var(--apple-recessed)] p-0.5">
                <button
                  v-for="sp in ([{ v: 40, l: '4:6' }, { v: 53, l: '5:5' }, { v: 62, l: '6:4' }] as const)"
                  :key="sp.v"
                  type="button"
                  class="rounded-full px-2.5 py-0.5 text-[11px] font-medium transition cursor-pointer"
                  :class="Math.abs(layout.splitRatio - sp.v) <= 2 ? 'bg-[var(--apple-pill-active)] font-semibold text-[hsl(var(--foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="setSplitRatio(sp.v)"
                >
                  {{ sp.l }}
                </button>
              </div>
            </div>
            <div v-if="guideDismissed" class="flex items-center justify-between gap-2 pt-1">
              <span class="font-semibold text-[hsl(var(--muted-foreground))]">新手开播引导</span>
              <button
                type="button"
                class="rounded-full border border-[var(--apple-hairline)] bg-[var(--apple-recessed)] px-2.5 py-0.5 text-[11px] font-medium text-[hsl(var(--foreground))] hover:border-[var(--apple-gold-ring)] cursor-pointer"
                @click="restoreQuickStartGuide"
              >
                重新显示
              </button>
            </div>
          </div>
        </div>
      </Transition>

      <!-- Floating Bottom-Right Icon-Only Frosted Circle FAB (Preset A; <768px 仅非编辑/面板关闭态隐藏防锁死) -->
      <div
        class="group/fab relative items-center"
        :class="!editMode.active && !customizerOpen ? 'hidden md:inline-flex' : 'inline-flex'"
      >
        <span
          class="pointer-events-none absolute right-[calc(100%+10px)] hidden whitespace-nowrap rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card)/0.96)] px-2.5 py-1 text-[11.5px] font-semibold tracking-[-0.01em] text-[hsl(var(--foreground))] opacity-0 shadow-lg backdrop-blur transition-all duration-150 translate-x-1 group-hover/fab:translate-x-0 group-hover/fab:opacity-100 sm:block"
        >
          {{ customizerOpen ? '收起面板' : editMode.active ? '编辑布局中' : '自定义首页' }}
        </span>
        <button
          type="button"
          :aria-label="customizerOpen ? '收起自定义首页面板' : '自定义首页'"
          :title="customizerOpen ? '收起面板' : editMode.active ? '编辑布局中' : '自定义首页'"
          class="relative inline-flex h-11 w-11 items-center justify-center rounded-full border shadow-xl backdrop-blur-2xl transition-all duration-200 hover:-translate-y-0.5 hover:scale-[1.03] active:scale-95 cursor-pointer"
          :class="customizerOpen || editMode.active
            ? 'border-amber-500/80 bg-gradient-to-br from-amber-500 to-orange-500 text-white shadow-[0_12px_28px_-6px_rgba(245,158,11,0.5)]'
            : 'border-[var(--apple-hairline)] bg-[var(--apple-glass-bar)] text-[hsl(var(--foreground))] hover:border-[var(--apple-gold-ring)] hover:shadow-[0_14px_32px_-8px_rgba(166,118,38,0.28)]'"
          @click.stop="customizerOpen = !customizerOpen"
        >
          <X v-if="customizerOpen" class="pointer-events-none h-[18px] w-[18px]" />
          <SlidersHorizontal v-else class="pointer-events-none h-[18px] w-[18px]" />
          <span
            v-if="editMode.active"
            class="absolute top-0.5 right-0.5 h-2.5 w-2.5 rounded-full border-2 border-[hsl(var(--card))] bg-emerald-400 shadow-[0_0_0_2px_rgba(52,211,153,0.3)]"
          />
        </button>
      </div>
    </div>

    <DramaTaskLauncher :launcher="launcher" />
    <FirstPlayWizardModal v-model:open="firstPlayWizardOpen" />
  </div>
</template>

<style scoped>
.hero-kpi-pill {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  justify-content: space-between;
  gap: 2px;
  min-width: 0;
  padding: 8px 11px;
  border-radius: 14px;
  border: 0.5px solid var(--apple-hairline);
  background: var(--apple-recessed);
  font-size: 12px;
  color: hsl(var(--muted-foreground));
  cursor: pointer;
  text-align: left;
  transition: border-color 0.16s ease, background 0.16s ease;
}
.hero-kpi-label {
  font-size: 11px;
  line-height: 1.2;
  white-space: nowrap;
}
.hero-kpi-val {
  display: inline-flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 5px;
  min-width: 0;
}
@media (min-width: 640px) {
  .hero-kpi-pill {
    display: inline-flex;
    flex-direction: row;
    align-items: center;
    gap: 7px;
    padding: 6px 13px;
    font-size: 12.5px;
  }
  .hero-kpi-label {
    font-size: 12.5px;
  }
}
.hero-kpi-pill:hover {
  border-color: var(--apple-gold-ring);
}
.hero-kpi-pill b {
  font-size: 15px;
  font-weight: 700;
  color: hsl(var(--foreground));
  font-variant-numeric: tabular-nums;
}

.home-widget {
  contain: layout style;
}
.home-widget--edit {
  outline: 1.5px dashed var(--apple-gold-ring);
  outline-offset: 5px;
  border-radius: 26px;
}
.home-widget--pressing {
  will-change: transform;
  transform: scale(0.992);
  transition: transform 0.15s ease;
  outline: 2px solid var(--apple-gold-ring) !important;
  outline-offset: 4px;
  border-radius: 26px;
}
.home-widget--dragging {
  will-change: transform;
  outline: 2px solid var(--apple-gold) !important;
  outline-offset: 5px;
  border-radius: 26px;
  box-shadow: 0 26px 56px -14px rgba(166, 118, 38, 0.34);
  z-index: 40;
  opacity: 0.96;
  pointer-events: none;
}

.widget-ctrl-bar {
  position: absolute;
  top: -14px;
  right: 16px;
  z-index: 25;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border-radius: 9999px;
  border: 0.5px solid var(--apple-gold-ring);
  background: rgba(253, 252, 249, 0.98);
  padding: 3px 7px;
  box-shadow: 0 8px 20px -6px rgba(0, 0, 0, 0.22);
}

.widget-ctrl-drag {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  border-radius: 9999px;
  background: var(--apple-gold-soft);
  padding: 2px 8px;
  font-size: 11px;
  font-weight: 700;
  color: var(--apple-gold);
  cursor: grab;
  user-select: none;
  touch-action: none;
}

.resize-handle-y {
  position: absolute;
  left: 50%;
  bottom: -10px;
  transform: translateX(-50%);
  z-index: 24;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 18px;
  padding: 0 12px;
  border-radius: 9999px;
  border: 1px solid var(--apple-gold-ring);
  background: rgba(253, 252, 249, 0.98);
  color: var(--apple-gold);
  font-size: 10px;
  font-weight: 700;
  cursor: ns-resize;
  user-select: none;
  box-shadow: 0 4px 12px -2px rgba(0, 0, 0, 0.18);
}
.resize-handle-y:hover {
  background: var(--apple-gold);
  color: #ffffff;
}

.cp-drag-row {
  cursor: grab;
  touch-action: none;
  will-change: transform;
  transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1), box-shadow 0.18s ease, border-color 0.18s ease;
}
.cp-drag-row:hover {
  border-color: var(--apple-gold-ring);
}
.cp-drag-row--pressing {
  transform: scale(0.985);
  border-color: var(--apple-gold-ring);
  background: var(--apple-gold-soft);
}
.cp-drag-row--dragging {
  cursor: grabbing;
  transition: box-shadow 0.18s ease, border-color 0.18s ease;
  background: hsl(var(--card));
  border-color: var(--apple-gold);
  box-shadow: 0 16px 32px -10px rgba(166, 118, 38, 0.36), 0 0 0 3px var(--apple-gold-soft);
  z-index: 20;
}

.fab-pop-enter-active,
.fab-pop-leave-active {
  transition: opacity 0.2s ease, transform 0.24s cubic-bezier(0.22, 1, 0.36, 1);
  transform-origin: bottom right;
}
.fab-pop-enter-from,
.fab-pop-leave-to {
  opacity: 0;
  transform: translateY(10px) scale(0.96);
}
</style>

<style>
html.dark .widget-ctrl-bar,
html.dark .resize-handle-y {
  background: rgba(24, 23, 21, 0.98);
}
</style>
