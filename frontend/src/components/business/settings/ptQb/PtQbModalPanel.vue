<script setup lang="ts">
import { useQueryClient } from '@tanstack/vue-query'
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import {
  AlertTriangle,
  ArrowDownToLine,
  ArrowUpFromLine,
  CheckCircle2,
  ChevronDown,
  Edit3,
  FlaskConical,
  HardDrive,
  Link2,
  Loader2,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Rss,
  Save,
  Search,
  Server,
  ShieldAlert,
  Sparkles,
  Trash2,
  Tv,
} from 'lucide-vue-next'
import { toggleBuiltinExtensionModule } from '@/api/extensions'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useBuiltinExtensionModulesQuery } from '@/hooks/queries/extensions'
import PtQbRetirePreviewModal from './PtQbRetirePreviewModal.vue'
import PtQbSourceAndSearchModal from './PtQbSourceAndSearchModal.vue'
import {
  createDefaultPtQbConfig,
  extractPtQbErrorMessage,
  fetchPtQbConfig,
  fetchPtQbTorrents,
  formatPtBytes,
  formatPtEta,
  formatPtSeedDuration,
  formatPtSpeed,
  formatPtUnixTime,
  generatePtIdentifier,
  getPtTorrentStateLabel,
  hardlinkPtQbTorrent,
  isPtQbAbortError,
  isPtTorrentPaused,
  mergePtQbConfig,
  pollPtQbRss,
  pollPtQbSubscriptions,
  PT_MEDIA_CATEGORY_LABELS,
  PT_MISSING_PROMO_LABELS,
  PT_PROMO_BADGE_LABELS,
  PT_PROMO_MODE_LABELS,
  PT_SOURCE_CATEGORY_HINT_LABELS,
  PT_TIER_LABELS,
  PT_TIERS,
  runPtQbTorrentAction,
  savePtQbConfig,
  testPtQbConnection,
  testPtQbSource,
  type PtMediaCategory,
  type PtMissingPromoPolicy,
  type PtPromoMode,
  type PtQbPluginConfig,
  type PtQbServerState,
  type PtQbTestResult,
  type PtSourceItem,
  type PtSubscriptionItem,
  type PtTorrentItem,
  type PtTorrentScope,
} from '@/api/ptQbPlugin'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'

const props = withDefaults(
  defineProps<{
    active?: boolean
  }>(),
  {
    active: true,
  },
)

const auth = useAuthStore()
const queryClient = useQueryClient()
const builtinModulesQuery = useBuiltinExtensionModulesQuery()
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const togglingPlugin = ref(false)
const localEnabledOverride = ref<boolean | null>(null)
const ptQbModule = computed(
  () => (builtinModulesQuery.data.value || []).find((item) => item.module_key === 'pt_qb') || null,
)
const pluginStatusLoaded = computed(() => builtinModulesQuery.data.value !== undefined || localEnabledOverride.value !== null)
const pluginEnabled = computed(() => {
  if (localEnabledOverride.value !== null) return localEnabledOverride.value
  return Boolean(ptQbModule.value?.enabled)
})
const canTogglePlugin = computed(() => Boolean(ptQbModule.value ? ptQbModule.value.can_write : canWrite.value))

// --- 配置与运行态 ---
const loadingConfig = ref(true)
const savingConfig = ref(false)
const configError = ref('')
const persistedConfig = ref<PtQbPluginConfig>(createDefaultPtQbConfig())
const form = reactive<PtQbPluginConfig>(createDefaultPtQbConfig())

const testingQb = ref(false)
const qbTestResult = ref<PtQbTestResult | null>(null)
const testingSourceId = ref<string | null>(null)

// --- 实时队列与轮询状态 ---
const torrentScope = ref<PtTorrentScope>('managed')
const loadingTorrents = ref(false)
const torrentsError = ref('')
const torrents = ref<PtTorrentItem[]>([])
const serverState = ref<PtQbServerState | null>(null)
const pollingRss = ref(false)
const pollingSubscriptions = ref(false)
const busyTorrentHash = ref<string | null>(null)

// --- 嵌套子弹窗状态（z-[90]） ---
const childModalOpen = ref(false)
const childModalMode = ref<'source' | 'search'>('search')
const editingSource = ref<PtSourceItem | null>(null)
const retireModalOpen = ref(false)

// --- 新增 PT 追剧订阅内联表单 ---
const newSub = reactive({
  title: '',
  seasonText: '',
  category: 'tv' as PtMediaCategory,
  min_tier: '' as string,
  skip_hr: true,
  promo_mode: 'free_only' as PtPromoMode,
})

// --- 竞态与定时器收口句柄 ---
let isUnmounted = false
let configReqSeq = 0
let torrentReqSeq = 0
let configAbort: AbortController | null = null
let torrentAbort: AbortController | null = null
let pollTimer: ReturnType<typeof setInterval> | null = null

const savedQbUrl = computed(() => (persistedConfig.value.qb.url || '').trim())
const diskThresholdBytes = computed(() => Math.max(1, Number(form.qb.disk_pause_threshold_gb) || 50) * 1024 ** 3)
const isDiskSpaceLow = computed(() => {
  if (!serverState.value) return false
  return serverState.value.free_space_on_disk < diskThresholdBytes.value
})
const qbOnline = computed(() => Boolean(pluginEnabled.value && savedQbUrl.value && serverState.value && !torrentsError.value))
const coreCategoryRoutes = computed(() => form.category_routes.filter((r) => r.media_type !== 'default'))
const defaultCategoryRoute = computed(() => form.category_routes.find((r) => r.media_type === 'default') || null)

const promoModeEntries = Object.entries(PT_PROMO_MODE_LABELS) as Array<[PtPromoMode, string]>
const missingPromoEntries = Object.entries(PT_MISSING_PROMO_LABELS) as Array<[PtMissingPromoPolicy, string]>
const subCategoryOptions: PtMediaCategory[] = ['tv', 'anime', 'documentary', 'movie', 'uhd_bluray']

function applyConfigToForm(cfg: PtQbPluginConfig) {
  const cloned = mergePtQbConfig(cfg)
  persistedConfig.value = mergePtQbConfig(cfg)
  form.qb = cloned.qb
  form.sources = cloned.sources
  form.subscriptions = cloned.subscriptions
  form.category_routes = cloned.category_routes
  form.filter_policy = cloned.filter_policy
  form.seeding_policy = cloned.seeding_policy
  form.notify_policy = cloned.notify_policy
  form.brush_reserved = cloned.brush_reserved
  form.last_rss_summary = cloned.last_rss_summary
  form.last_rss_poll_at = cloned.last_rss_poll_at
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
  if (torrentAbort) {
    torrentAbort.abort()
    torrentAbort = null
  }
}

function startPollingIfEligible() {
  stopPolling()
  if (isUnmounted || !props.active || !pluginEnabled.value || !savedQbUrl.value) return
  pollTimer = setInterval(() => {
    if (isUnmounted || !props.active || !pluginEnabled.value || !savedQbUrl.value) {
      stopPolling()
      return
    }
    void loadTorrents(true)
  }, 8000)
}

async function handleSetPluginEnabled(next: boolean, silent = false): Promise<boolean> {
  if (next === pluginEnabled.value) return true
  if (!canTogglePlugin.value || togglingPlugin.value) return false
  togglingPlugin.value = true
  try {
    await toggleBuiltinExtensionModule('pt_qb', next)
    localEnabledOverride.value = next
    void queryClient.invalidateQueries({ queryKey: ['builtin-extension-modules'] })
    if (!next) {
      stopPolling()
      torrentsError.value = ''
    }
    if (!silent) {
      toast.success(next ? '已启用「PT 下载与保种」扩展，当前表单内容已保留' : '已静音「PT 下载与保种」扩展，后台已停止轮询')
    }
    return true
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, next ? '启用 PT 下载与保种扩展失败' : '静音 PT 下载与保种扩展失败'))
    return false
  } finally {
    togglingPlugin.value = false
  }
}

async function loadConfig() {
  if (configAbort) configAbort.abort()
  const seq = ++configReqSeq
  const controller = new AbortController()
  configAbort = controller
  loadingConfig.value = true
  configError.value = ''
  try {
    const cfg = await fetchPtQbConfig(controller.signal)
    if (seq !== configReqSeq || isUnmounted) return
    applyConfigToForm(cfg)
    if (pluginEnabled.value && cfg.qb.url.trim()) {
      void loadTorrents(false)
      startPollingIfEligible()
    } else {
      stopPolling()
      if (!cfg.qb.url.trim()) {
        torrents.value = []
        serverState.value = null
      }
      if (!pluginEnabled.value) {
        torrentsError.value = ''
      }
    }
  } catch (err) {
    if (seq !== configReqSeq || isUnmounted || isPtQbAbortError(err)) return
    configError.value = extractPtQbErrorMessage(err, '读取 PT 与 qBittorrent 配置失败')
  } finally {
    if (seq === configReqSeq && !isUnmounted) {
      loadingConfig.value = false
    }
  }
}

async function loadTorrents(silent = false) {
  if (!pluginEnabled.value || !savedQbUrl.value || isUnmounted) return
  if (torrentAbort) torrentAbort.abort()
  const seq = ++torrentReqSeq
  const controller = new AbortController()
  torrentAbort = controller
  if (!silent) loadingTorrents.value = true
  try {
    const res = await fetchPtQbTorrents(torrentScope.value, controller.signal)
    if (seq !== torrentReqSeq || isUnmounted) return
    torrents.value = res.items || []
    serverState.value = res.server_state || null
    torrentsError.value = ''
  } catch (err) {
    if (seq !== torrentReqSeq || isUnmounted || isPtQbAbortError(err)) return
    torrentsError.value = extractPtQbErrorMessage(err, '读取 qBittorrent 任务列表失败')
  } finally {
    if (seq === torrentReqSeq && !isUnmounted) {
      loadingTorrents.value = false
    }
  }
}

async function handleSaveConfig(successMessage = 'PT 与 qBittorrent 配置已保存') {
  if (!canWrite.value || savingConfig.value) return false
  if (Boolean(form.qb.qb_path_prefix.trim()) !== Boolean(form.qb.local_path_prefix.trim())) {
    toast.error('路径映射需同时填写 qB 内路径前缀与本容器挂载前缀')
    return false
  }
  let autoEnabled = false
  if (!pluginEnabled.value) {
    if (!canTogglePlugin.value) {
      toast.error('当前扩展已静音，请先启用「PT 下载与保种」扩展后再保存')
      return false
    }
    const enabledOk = await handleSetPluginEnabled(true, true)
    if (!enabledOk) return false
    autoEnabled = true
  }
  savingConfig.value = true
  try {
    const saved = await savePtQbConfig(form, persistedConfig.value)
    applyConfigToForm(saved)
    toast.success(autoEnabled ? `已自动启用扩展，${successMessage}` : successMessage)
    if (pluginEnabled.value && saved.qb.url.trim()) {
      void loadTorrents(false)
      startPollingIfEligible()
    } else {
      stopPolling()
      torrents.value = []
      serverState.value = null
    }
    return true
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, '保存配置失败'))
    return false
  } finally {
    savingConfig.value = false
  }
}

async function handleTestQb() {
  if (!canWrite.value || !pluginEnabled.value || testingQb.value) return
  if (!form.qb.url.trim()) {
    toast.error('请先填写 qBittorrent 服务地址')
    return
  }
  testingQb.value = true
  try {
    const res = await testPtQbConnection(form.qb)
    qbTestResult.value = res
    serverState.value = {
      free_space_on_disk: res.free_space_on_disk,
      dl_info_speed: res.dl_info_speed,
      up_info_speed: res.up_info_speed,
    }
    toast.success(`qB 连接正常（WebAPI ${res.webapi_version}，剩余 ${formatPtBytes(res.free_space_on_disk)}）`)
  } catch (err) {
    qbTestResult.value = null
    toast.error(extractPtQbErrorMessage(err, 'qBittorrent 连通性测试失败'))
  } finally {
    testingQb.value = false
  }
}

async function handleQuickTestSource(source: PtSourceItem) {
  if (!canWrite.value || !pluginEnabled.value || testingSourceId.value) return
  testingSourceId.value = source.id
  try {
    const res = await testPtQbSource({ source_id: source.id })
    const promoHint = res.has_promo_fields
      ? '已检出优惠字段'
      : `未检出优惠字段（按「${PT_MISSING_PROMO_LABELS[form.filter_policy.missing_promo_policy]}」处理）`
    toast.info(`${source.name}：获取 ${res.items.length} 条预览，${promoHint}`)
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, `测试站点「${source.name}」失败`))
  } finally {
    testingSourceId.value = null
  }
}

function openCreateSourceModal() {
  editingSource.value = null
  childModalMode.value = 'source'
  childModalOpen.value = true
}

function openEditSourceModal(source: PtSourceItem) {
  editingSource.value = { ...source }
  childModalMode.value = 'source'
  childModalOpen.value = true
}

function openSearchModal() {
  if (!pluginEnabled.value) return
  editingSource.value = null
  childModalMode.value = 'search'
  childModalOpen.value = true
}

async function handleSaveSourceFromModal(nextSource: PtSourceItem) {
  const idx = form.sources.findIndex((s) => s.id === nextSource.id)
  if (idx >= 0) {
    form.sources.splice(idx, 1, nextSource)
  } else {
    form.sources.push(nextSource)
  }
  const ok = await handleSaveConfig(`站点源「${nextSource.name}」已保存`)
  if (ok) {
    childModalOpen.value = false
    editingSource.value = null
  }
}

async function handleDeleteSource(source: PtSourceItem) {
  if (!canWrite.value) return
  const ok = await confirmDialog({
    title: `确认删除站点源「${source.name}」`,
    description: '删除后该站点将不再参与定时轮询与聚合搜种，已推送至 qBittorrent 的任务不受影响。',
    confirmText: '确认删除',
    variant: 'destructive',
  })
  if (!ok) return
  form.sources = form.sources.filter((s) => s.id !== source.id)
  await handleSaveConfig(`已删除站点源「${source.name}」`)
}

async function handleToggleSource(source: PtSourceItem, enabled: boolean) {
  if (!canWrite.value) return
  source.enabled = enabled
  await handleSaveConfig(`站点源「${source.name}」已${enabled ? '启用' : '停用'}`)
}

async function handleAddSubscription() {
  if (!canWrite.value) return
  const title = newSub.title.trim()
  if (!title) {
    toast.error('请填写要订阅的剧名')
    return
  }
  const seasonNum = newSub.seasonText.trim() ? Number(newSub.seasonText.trim()) : null
  if (seasonNum !== null && (!Number.isInteger(seasonNum) || seasonNum < 0 || seasonNum > 9999)) {
    toast.error('季号需为 0–9999 之间的整数，留空表示匹配全部季')
    return
  }
  const item: PtSubscriptionItem = {
    id: generatePtIdentifier('sub'),
    title,
    season: seasonNum,
    tmdb_id: null,
    category: newSub.category,
    min_tier: newSub.min_tier || null,
    skip_hr: Boolean(newSub.skip_hr),
    promo_mode: newSub.promo_mode,
    enabled: true,
    downloaded_episodes: [],
  }
  form.subscriptions.push(item)
  const ok = await handleSaveConfig(`已添加 PT 追剧订阅「${title}」`)
  if (ok) {
    newSub.title = ''
    newSub.seasonText = ''
    newSub.min_tier = ''
  }
}

async function handleToggleSubscription(sub: PtSubscriptionItem, enabled: boolean) {
  if (!canWrite.value) return
  sub.enabled = enabled
  await handleSaveConfig(`订阅「${sub.title}」已${enabled ? '启用' : '停用'}`)
}

async function handleDeleteSubscription(sub: PtSubscriptionItem) {
  if (!canWrite.value) return
  const ok = await confirmDialog({
    title: `确认删除 PT 追剧订阅「${sub.title}」`,
    description: '删除后不再自动抓取该剧新集，已推送到下载器的任务保留不动。',
    confirmText: '确认删除',
    variant: 'destructive',
  })
  if (!ok) return
  form.subscriptions = form.subscriptions.filter((s) => s.id !== sub.id)
  await handleSaveConfig(`已删除订阅「${sub.title}」`)
}

async function handlePollRss() {
  if (!canRun.value || !pluginEnabled.value || pollingRss.value) return
  pollingRss.value = true
  try {
    const res = await pollPtQbRss()
    form.last_rss_summary = res.summary
    form.last_rss_poll_at = Math.floor(Date.now() / 1000)
    toast.success(`RSS 轮询完成：推种 ${res.summary.pushed} 条，跳过 ${res.summary.skipped} 条，异常 ${res.summary.errors} 条`)
    void loadTorrents(true)
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, '执行 RSS 轮询失败'))
  } finally {
    pollingRss.value = false
  }
}

async function handlePollSubscriptions() {
  if (!canRun.value || !pluginEnabled.value || pollingSubscriptions.value) return
  pollingSubscriptions.value = true
  try {
    const res = await pollPtQbSubscriptions()
    form.last_rss_summary = res.summary
    form.last_rss_poll_at = Math.floor(Date.now() / 1000)
    toast.success(`PT 追剧订阅轮询完成：推种 ${res.summary.pushed} 条，跳过 ${res.summary.skipped} 条`)
    void loadConfig()
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, '执行 PT 追剧订阅轮询失败'))
  } finally {
    pollingSubscriptions.value = false
  }
}

async function handleTogglePauseResume(item: PtTorrentItem) {
  if (!canRun.value || !pluginEnabled.value || busyTorrentHash.value) return
  const nextAction = isPtTorrentPaused(item.state) ? 'resume' : 'pause'
  busyTorrentHash.value = item.hash
  try {
    await runPtQbTorrentAction({ infohash: item.hash, action: nextAction })
    toast.success(nextAction === 'pause' ? '已暂停任务' : '已继续任务')
    void loadTorrents(true)
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, nextAction === 'pause' ? '暂停任务失败' : '恢复任务失败'))
  } finally {
    busyTorrentHash.value = null
  }
}

async function handleHardlinkTorrent(item: PtTorrentItem) {
  if (!canRun.value || !pluginEnabled.value || busyTorrentHash.value) return
  busyTorrentHash.value = item.hash
  try {
    const res = await hardlinkPtQbTorrent(item.hash)
    toast.success('同卷零空间硬链入库成功', { description: res.hardlink_dest })
    void loadTorrents(true)
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, '硬链入库失败'))
  } finally {
    busyTorrentHash.value = null
  }
}

async function handleSafeRemoveTorrent(item: PtTorrentItem) {
  if (!canRun.value || !pluginEnabled.value || busyTorrentHash.value) return
  const confirmed = await confirmDialog({
    title: `确认从 qBittorrent 安全移出任务`,
    description: `「${item.name}」仅从下载器队列中移出，默认保留本地做种源文件与已入库硬链接，不会删除任何磁盘文件。`,
    confirmText: '确认安全移出',
    variant: 'default',
  })
  if (!confirmed) return
  busyTorrentHash.value = item.hash
  try {
    await runPtQbTorrentAction({ infohash: item.hash, action: 'delete', delete_files: false })
    toast.success('已从 qBittorrent 安全移出任务（本地源文件已保留）')
    void loadTorrents(true)
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, '移出任务失败'))
  } finally {
    busyTorrentHash.value = null
  }
}

function torrentProgressPercent(progress: number): number {
  const pct = Math.round(Math.max(0, Math.min(1, Number(progress || 0))) * 100)
  return Number.isFinite(pct) ? pct : 0
}

function hasHrTag(item: PtTorrentItem): boolean {
  return Boolean(item.is_hr || String(item.tags || '').split(',').map((t) => t.trim()).includes('cas_hr'))
}

// 所有 watch 严格声明在全部 ref / reactive / computed 之后
watch(
  () => ptQbModule.value?.enabled,
  (val) => {
    if (typeof val === 'boolean') {
      localEnabledOverride.value = null
    }
  },
)

watch(
  () => pluginEnabled.value,
  (enabled) => {
    if (!enabled) {
      stopPolling()
      torrentsError.value = ''
      return
    }
    if (savedQbUrl.value) {
      void loadTorrents(false)
      startPollingIfEligible()
    }
  },
)

watch(
  () => torrentScope.value,
  () => {
    if (!pluginEnabled.value) return
    void loadTorrents(false)
  },
)

watch(
  () => props.active,
  (isActive) => {
    if (isActive) {
      startPollingIfEligible()
    } else {
      stopPolling()
    }
  },
)

onMounted(() => {
  void loadConfig()
})

onBeforeUnmount(() => {
  isUnmounted = true
  stopPolling()
  if (configAbort) {
    configAbort.abort()
    configAbort = null
  }
})
</script>

<template>
  <div class="space-y-5 text-xs">
    <!-- 扩展静音态内联启用条（不关弹窗、不丢当前表单草稿） -->
    <div
      v-if="pluginStatusLoaded && !pluginEnabled"
      class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-amber-900 dark:text-amber-200"
    >
      <div class="flex min-w-0 flex-1 items-start gap-2.5">
        <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <div class="space-y-0.5">
          <div class="font-semibold">「PT 下载与保种」扩展当前处于静音状态</div>
          <p class="text-[11px] opacity-90">
            静音时后台零定时轮询、零下载器探测；您可先在下方编辑配置草稿，直接点击右侧「立即启用扩展」或「启用并保存配置」，无需关闭弹窗且不会丢失已填内容。
          </p>
        </div>
      </div>
      <div class="flex shrink-0 items-center gap-2.5">
        <ToggleSwitch
          :model-value="pluginEnabled"
          :disabled="!canTogglePlugin || togglingPlugin"
          @update:model-value="(v: boolean) => handleSetPluginEnabled(v)"
        />
        <Button
          type="button"
          size="sm"
          class="h-8 text-xs"
          :disabled="!canTogglePlugin || togglingPlugin"
          @click="handleSetPluginEnabled(true)"
        >
          <Loader2 v-if="togglingPlugin" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Play v-else class="mr-1.5 h-3.5 w-3.5" />
          立即启用扩展
        </Button>
      </div>
    </div>

    <!-- 读取配置错误提示 -->
    <div
      v-if="configError"
      class="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-destructive/35 bg-destructive/10 px-4 py-3 text-destructive"
    >
      <span>{{ configError }}</span>
      <Button type="button" variant="outline" size="sm" class="h-7 text-xs" @click="loadConfig">重试加载</Button>
    </div>

    <!-- ==================== 第一层：顶部高频主卡（实时状态 & 活跃下载/做种队列） ==================== -->
    <section class="rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-4 shadow-xs space-y-4">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div class="space-y-1.5">
          <div class="flex flex-wrap items-center gap-2">
            <span class="inline-flex h-7 w-7 items-center justify-center rounded-xl bg-amber-500/14 text-amber-600 dark:text-amber-400">
              <Server class="h-4 w-4" />
            </span>
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">qBittorrent 实时状态与保种队列</h3>
            <Badge v-if="pluginStatusLoaded && !pluginEnabled" variant="outline" class="text-[10px]">扩展已静音</Badge>
            <Badge v-else-if="!pluginStatusLoaded" variant="secondary" class="text-[10px]">正在同步</Badge>
            <Badge v-else-if="!savedQbUrl" variant="outline" class="text-[10px]">未配置下载器</Badge>
            <Badge v-else-if="qbOnline" variant="default" class="text-[10px]">已连接 · 每 8 秒刷新</Badge>
            <Badge v-else-if="torrentsError" variant="destructive" class="text-[10px]">连接异常</Badge>
            <Badge v-else variant="secondary" class="text-[10px]">正在同步</Badge>
          </div>

          <div class="flex flex-wrap items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span class="inline-flex items-center gap-1">
              <ArrowDownToLine class="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
              下行：<strong class="font-mono text-[hsl(var(--foreground))]">{{ formatPtSpeed(serverState?.dl_info_speed) }}</strong>
            </span>
            <span class="inline-flex items-center gap-1">
              <ArrowUpFromLine class="h-3.5 w-3.5 text-amber-600 dark:text-amber-400" />
              上行：<strong class="font-mono text-[hsl(var(--foreground))]">{{ formatPtSpeed(serverState?.up_info_speed) }}</strong>
            </span>
            <span class="inline-flex items-center gap-1">
              <HardDrive class="h-3.5 w-3.5" :class="isDiskSpaceLow ? 'text-destructive' : 'text-[hsl(var(--muted-foreground))]'" />
              磁盘余量：
              <strong
                class="font-mono"
                :class="isDiskSpaceLow ? 'text-destructive' : 'text-[hsl(var(--foreground))]'"
              >
                {{ serverState ? formatPtBytes(serverState.free_space_on_disk) : '—' }}
              </strong>
              <span>（熔断阈值 {{ form.qb.disk_pause_threshold_gb }} GB）</span>
            </span>
            <span v-if="form.last_rss_poll_at">
              最近轮询：{{ formatPtUnixTime(form.last_rss_poll_at) }}
              <template v-if="form.last_rss_summary">
                （推 {{ form.last_rss_summary.pushed }} / 跳 {{ form.last_rss_summary.skipped }}）
              </template>
            </span>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            class="h-8 min-w-[min(7.5rem,100%)] text-xs"
            :disabled="!canRun || !pluginEnabled"
            @click="openSearchModal"
          >
            <Search class="mr-1.5 h-3.5 w-3.5" />
            搜种推种
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            class="h-8 text-xs"
            :disabled="!canRun || !pluginEnabled || pollingRss || !savedQbUrl"
            @click="handlePollRss"
          >
            <Loader2 v-if="pollingRss" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Rss v-else class="mr-1.5 h-3.5 w-3.5" />
            立即轮询 RSS
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            class="h-8 text-xs"
            :disabled="!canRun || !pluginEnabled || pollingSubscriptions || !savedQbUrl"
            @click="handlePollSubscriptions"
          >
            <Loader2 v-if="pollingSubscriptions" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Tv v-else class="mr-1.5 h-3.5 w-3.5" />
            立即轮询 PT 追剧订阅
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            class="h-8 text-xs"
            :disabled="!pluginEnabled || loadingTorrents || !savedQbUrl"
            @click="loadTorrents(false)"
          >
            <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="{ 'animate-spin': loadingTorrents }" />
            刷新
          </Button>
        </div>
      </div>

      <!-- 磁盘余量低空间熔断预警条 -->
      <div
        v-if="isDiskSpaceLow"
        class="flex items-start gap-2 rounded-xl border border-destructive/40 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
      >
        <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0" />
        <span>
          下载磁盘剩余空间（{{ formatPtBytes(serverState?.free_space_on_disk) }}）已低于熔断阈值（{{ form.qb.disk_pause_threshold_gb }} GB），自动与手动推种均已暂停保护，请先清理空间或执行达标退种。
        </span>
      </div>

      <div
        v-if="torrentsError"
        class="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2 text-xs text-amber-800 dark:text-amber-200"
      >
        {{ torrentsError }}
      </div>

      <!-- 队列范围筛选栏 -->
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">队列显示范围</label>
          <select
            v-model="torrentScope"
            class="h-7 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
          >
            <option value="managed">仅插件托管任务（{{ form.qb.managed_tag || 'cas_pt' }}）</option>
            <option value="all">qBittorrent 全部任务</option>
          </select>
          <Badge variant="outline" class="text-[10px]">共 {{ torrents.length }} 条</Badge>
        </div>
        <Button
          type="button"
          size="sm"
          class="h-8 text-xs"
          :disabled="!canWrite || savingConfig || togglingPlugin || (!pluginEnabled && !canTogglePlugin)"
          @click="handleSaveConfig()"
        >
          <Loader2 v-if="savingConfig || togglingPlugin" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Save v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ !pluginEnabled && canTogglePlugin ? '启用并保存配置' : '保存全部配置' }}
        </Button>
      </div>

      <!-- 实时下载/做种表（外包 overflow-x-auto，绝不叠加 overflow-hidden） -->
      <div v-if="loadingConfig" class="py-8 text-center text-[hsl(var(--muted-foreground))]">
        正在加载配置与下载器状态...
      </div>
      <div
        v-else-if="pluginStatusLoaded && !pluginEnabled"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] py-8 text-center text-[hsl(var(--muted-foreground))]"
      >
        当前扩展已静音，后台零定时任务与零轮询；启用后将自动同步下载器实时队列。
      </div>
      <div
        v-else-if="!savedQbUrl"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] py-8 text-center text-[hsl(var(--muted-foreground))]"
      >
        请先在下方左侧填写 qBittorrent 连接信息并点击「保存全部配置」，随后即可实时查看下载、保种与硬链状态。
      </div>
      <div
        v-else-if="torrents.length === 0"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] py-8 text-center text-[hsl(var(--muted-foreground))]"
      >
        当前范围内暂无种子任务，可点击上方「搜种推种」或等待定时轮询推送。
      </div>
      <div v-else class="overflow-x-auto rounded-xl border border-[hsl(var(--border)/0.75)]">
        <table class="w-full min-w-[680px] border-collapse text-left text-xs">
          <thead class="bg-[hsl(var(--muted)/0.45)] text-[11px] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2 font-medium">种子名称与标记</th>
              <th class="px-3 py-2 font-medium">进度 / 状态</th>
              <th class="px-3 py-2 font-medium">速率 / 剩余时间</th>
              <th class="px-3 py-2 font-medium">分享率 / 保种时长</th>
              <th class="px-3 py-2 font-medium">硬链状态</th>
              <th class="px-3 py-2 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.55)]">
            <tr v-for="item in torrents" :key="item.hash" class="hover:bg-[hsl(var(--muted)/0.2)]">
              <td class="max-w-[260px] px-3 py-2.5">
                <div class="truncate font-medium text-[hsl(var(--foreground))]" :title="item.name">
                  {{ item.name }}
                </div>
                <div class="mt-1 flex flex-wrap items-center gap-1 text-[10px]">
                  <span v-if="item.category" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[hsl(var(--muted-foreground))]">
                    {{ item.category }}
                  </span>
                  <span class="text-[hsl(var(--muted-foreground))]">{{ formatPtBytes(item.size) }}</span>
                  <span
                    v-if="item.promo"
                    class="rounded bg-emerald-500/12 px-1.5 py-0.5 text-emerald-700 dark:text-emerald-300"
                  >
                    {{ PT_PROMO_BADGE_LABELS[item.promo] || item.promo }}
                  </span>
                  <span
                    v-if="hasHrTag(item)"
                    class="inline-flex items-center gap-0.5 rounded bg-rose-500/15 px-1.5 py-0.5 font-medium text-rose-700 dark:text-rose-300"
                  >
                    <ShieldAlert class="h-2.5 w-2.5" />
                    H&R
                  </span>
                </div>
                <div v-if="item.error" class="mt-1 truncate text-[11px] text-destructive" :title="item.error">
                  异常：{{ item.error }}
                </div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <div class="w-28 space-y-1">
                  <div class="flex items-center justify-between text-[11px]">
                    <span>{{ getPtTorrentStateLabel(item.state) }}</span>
                    <span class="font-mono">{{ torrentProgressPercent(item.progress) }}%</span>
                  </div>
                  <div class="h-1.5 w-full rounded-full bg-[hsl(var(--muted))]">
                    <div
                      class="h-1.5 rounded-full transition-all"
                      :class="torrentProgressPercent(item.progress) >= 100 ? 'bg-emerald-500' : 'bg-[#E5B869]'"
                      :style="{ width: `${torrentProgressPercent(item.progress)}%` }"
                    />
                  </div>
                </div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5 font-mono text-[11px]">
                <div class="text-emerald-600 dark:text-emerald-400">↓ {{ formatPtSpeed(item.dlspeed) }}</div>
                <div class="text-amber-600 dark:text-amber-400">↑ {{ formatPtSpeed(item.upspeed) }}</div>
                <div class="font-sans text-[10px] text-[hsl(var(--muted-foreground))]">预计 {{ formatPtEta(item.eta) }}</div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <div class="font-mono text-[hsl(var(--foreground))]">{{ Number(item.ratio || 0).toFixed(2) }}</div>
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ formatPtSeedDuration(item.seeding_time) }}</div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <span
                  v-if="item.hardlinked_at"
                  class="inline-flex items-center gap-1 rounded-full bg-emerald-500/12 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                  :title="item.hardlink_dest || '已完成硬链入库'"
                >
                  <CheckCircle2 class="h-3 w-3" />
                  已硬链入库
                </span>
                <span
                  v-else
                  class="inline-flex items-center rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
                >
                  未入库
                </span>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5 text-right">
                <div class="inline-flex flex-wrap items-center justify-end gap-1">
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    class="h-7 px-2 text-[11px]"
                    :disabled="!canRun || !pluginEnabled || busyTorrentHash === item.hash"
                    :title="isPtTorrentPaused(item.state) ? '继续任务' : '暂停任务'"
                    @click="handleTogglePauseResume(item)"
                  >
                    <Play v-if="isPtTorrentPaused(item.state)" class="mr-1 h-3 w-3" />
                    <Pause v-else class="mr-1 h-3 w-3" />
                    {{ isPtTorrentPaused(item.state) ? '继续' : '暂停' }}
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    class="h-7 px-2 text-[11px] text-amber-600 dark:text-amber-400"
                    :disabled="!canRun || !pluginEnabled || busyTorrentHash === item.hash || item.progress < 1"
                    title="同卷零空间硬链入库，只读不移动做种源文件"
                    @click="handleHardlinkTorrent(item)"
                  >
                    <Link2 class="mr-1 h-3 w-3" />
                    硬链入库
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    class="h-7 px-2 text-[11px] text-destructive"
                    :disabled="!canRun || !pluginEnabled || busyTorrentHash === item.hash"
                    title="安全移出下载器任务（保留本地源文件）"
                    @click="handleSafeRemoveTorrent(item)"
                  >
                    <Trash2 class="mr-1 h-3 w-3" />
                    安全移出
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- ==================== 第二层：中层双列配置卡 ==================== -->
    <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <!-- 左卡：qB 连接 & 站点源管理 + 精简 PT 追剧订阅 -->
      <section class="space-y-4 rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-4 shadow-xs">
        <!-- qB 连接 -->
        <div class="space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">qBittorrent 连接配置</h4>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">兼容 qB 4.x 与 5.x 接口，密码加密保存；更换地址域名须重填密码</p>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              class="h-7 text-xs"
              :disabled="!canWrite || !pluginEnabled || testingQb"
              @click="handleTestQb"
            >
              <Loader2 v-if="testingQb" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <FlaskConical v-else class="mr-1 h-3.5 w-3.5" />
              测试连接
            </Button>
          </div>

          <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <div class="space-y-1 sm:col-span-2">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">WebUI 服务地址</label>
              <Input
                v-model="form.qb.url"
                placeholder="http://192.168.1.10:8080"
                class="h-8 font-mono text-xs"
                :disabled="!canWrite"
              />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">登录用户名</label>
              <Input v-model="form.qb.username" placeholder="admin" class="h-8 text-xs" :disabled="!canWrite" />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">
                登录密码
                <span v-if="form.qb.has_password" class="font-normal text-emerald-600 dark:text-emerald-400">（已加密）</span>
              </label>
              <Input
                v-model="form.qb.password"
                type="password"
                autocomplete="off"
                :placeholder="form.qb.has_password ? '留空或掩码保持原密码' : '输入 qBittorrent 密码'"
                class="h-8 text-xs"
                :disabled="!canWrite"
              />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">定时轮询间隔（分钟）</label>
              <Input
                v-model.number="form.qb.rss_poll_interval_min"
                type="number"
                min="5"
                max="720"
                class="h-8 text-xs"
                :disabled="!canWrite"
              />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">插件托管标签</label>
              <Input v-model="form.qb.managed_tag" placeholder="cas_pt" class="h-8 font-mono text-xs" :disabled="!canWrite" />
            </div>
          </div>

          <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
            <label class="flex items-center gap-2">
              <ToggleSwitch v-model="form.qb.verify_ssl" :disabled="!canWrite" />
              <span>校验 HTTPS 证书</span>
            </label>
            <span v-if="qbTestResult" class="text-emerald-600 dark:text-emerald-400">
              已验证 WebAPI {{ qbTestResult.webapi_version }} · 余量 {{ formatPtBytes(qbTestResult.free_space_on_disk) }}
            </span>
          </div>
        </div>

        <hr class="border-[hsl(var(--border)/0.65)]" />

        <!-- 站点源管理（RSS / Torznab） -->
        <div class="space-y-2.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">站点源管理（RSS / Torznab）</h4>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">支持标准公网 RSS 与内网 Jackett / Prowlarr 聚合器，最多 20 个</p>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              class="h-7 text-xs"
              :disabled="!canWrite || !pluginEnabled || form.sources.length >= 20"
              @click="openCreateSourceModal"
            >
              <Plus class="mr-1 h-3.5 w-3.5" />
              添加站点源
            </Button>
          </div>

          <div
            v-if="form.sources.length === 0"
            class="rounded-xl border border-dashed border-[hsl(var(--border))] py-5 text-center text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            尚未配置站点源，点击「添加站点源」新增 RSS 或 Torznab 源。
          </div>

          <div v-else class="space-y-2">
            <div
              v-for="src in form.sources"
              :key="src.id"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.16)] px-3 py-2"
            >
              <div class="min-w-0 flex-1 space-y-0.5">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-medium text-[hsl(var(--foreground))]">{{ src.name }}</span>
                  <Badge variant="outline" class="text-[10px]">
                    {{ src.protocol === 'torznab' ? 'Torznab' : 'RSS' }}
                  </Badge>
                  <Badge variant="secondary" class="text-[10px]">
                    {{ PT_SOURCE_CATEGORY_HINT_LABELS[src.category_hint] || src.category_hint }}
                  </Badge>
                  <span v-if="src.rss_auto_push" class="text-[10px] text-emerald-600 dark:text-emerald-400">自动推种</span>
                </div>
                <div class="truncate font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
                  {{ src.protocol === 'rss' ? '订阅地址已加密隐藏' : (src.url || '未填写地址') }}
                </div>
              </div>
              <div class="flex items-center gap-1.5">
                <ToggleSwitch
                  :model-value="src.enabled"
                  :disabled="!canWrite"
                  @update:model-value="(v: boolean) => handleToggleSource(src, v)"
                />
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-[11px]"
                  :disabled="!canWrite || !pluginEnabled || testingSourceId === src.id"
                  title="测试站点连通并预览前 5 条"
                  @click="handleQuickTestSource(src)"
                >
                  <Loader2 v-if="testingSourceId === src.id" class="h-3.5 w-3.5 animate-spin" />
                  <FlaskConical v-else class="h-3.5 w-3.5" />
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-[11px]"
                  :disabled="!canWrite || !pluginEnabled"
                  title="编辑站点源"
                  @click="openEditSourceModal(src)"
                >
                  <Edit3 class="h-3.5 w-3.5" />
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-[11px] text-destructive"
                  :disabled="!canWrite"
                  title="删除站点源"
                  @click="handleDeleteSource(src)"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                </Button>
              </div>
            </div>
          </div>
        </div>

        <hr class="border-[hsl(var(--border)/0.65)]" />

        <!-- 精简 PT 追剧订阅列表 -->
        <div class="space-y-2.5">
          <div>
            <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">精简 PT 追剧订阅</h4>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              按剧名与季号自动追踪更新集数，独立设定最低画质与保号偏好，已下集数自动去重
            </p>
          </div>

          <div class="grid grid-cols-1 gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.16)] p-3 sm:grid-cols-6">
            <Input
              v-model="newSub.title"
              placeholder="输入剧名，例如：庆余年"
              class="h-8 text-xs sm:col-span-3"
              :disabled="!canWrite"
            />
            <Input
              v-model="newSub.seasonText"
              placeholder="季号（留空全季）"
              class="h-8 text-xs sm:col-span-1"
              :disabled="!canWrite"
            />
            <select
              v-model="newSub.category"
              class="h-8 rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))] sm:col-span-2"
              :disabled="!canWrite"
            >
              <option v-for="cat in subCategoryOptions" :key="cat" :value="cat">
                {{ PT_MEDIA_CATEGORY_LABELS[cat] }}
              </option>
            </select>
            <select
              v-model="newSub.min_tier"
              class="h-8 rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))] sm:col-span-2"
              :disabled="!canWrite"
            >
              <option value="">画质跟随全局（{{ PT_TIER_LABELS[form.filter_policy.min_tier] || form.filter_policy.min_tier }}）</option>
              <option v-for="tier in PT_TIERS" :key="tier" :value="tier">
                最低 {{ PT_TIER_LABELS[tier] || tier }}
              </option>
            </select>
            <select
              v-model="newSub.promo_mode"
              class="h-8 rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))] sm:col-span-2"
              :disabled="!canWrite"
            >
              <option v-for="[val, label] in promoModeEntries" :key="val" :value="val">
                {{ label }}
              </option>
            </select>
            <div class="flex items-center justify-between gap-2 sm:col-span-2">
              <label class="flex items-center gap-1.5 text-[11px]">
                <input v-model="newSub.skip_hr" type="checkbox" :disabled="!canWrite" />
                跳过 H&R
              </label>
              <Button
                type="button"
                size="sm"
                class="h-8 px-2.5 text-xs"
                :disabled="!canWrite || !newSub.title.trim()"
                @click="handleAddSubscription"
              >
                <Plus class="mr-1 h-3.5 w-3.5" />
                添加
              </Button>
            </div>
          </div>

          <div
            v-if="form.subscriptions.length === 0"
            class="rounded-xl border border-dashed border-[hsl(var(--border))] py-4 text-center text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            暂无 PT 追剧订阅，在上方输入剧名即可开启自动追更。
          </div>

          <div v-else class="space-y-1.5">
            <div
              v-for="sub in form.subscriptions"
              :key="sub.id"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card))] px-3 py-2"
            >
              <div class="min-w-0 flex-1 space-y-0.5">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-medium text-[hsl(var(--foreground))]">{{ sub.title }}</span>
                  <Badge v-if="sub.season !== null" variant="outline" class="text-[10px]">第 {{ sub.season }} 季</Badge>
                  <Badge variant="secondary" class="text-[10px]">
                    {{ PT_MEDIA_CATEGORY_LABELS[sub.category] || sub.category }}
                  </Badge>
                  <Badge v-if="sub.min_tier" variant="outline" class="text-[10px]">
                    {{ PT_TIER_LABELS[sub.min_tier] || sub.min_tier }}
                  </Badge>
                </div>
                <div class="flex flex-wrap items-center gap-2 text-[10px] text-[hsl(var(--muted-foreground))]">
                  <span>{{ PT_PROMO_MODE_LABELS[sub.promo_mode] }}</span>
                  <span>{{ sub.skip_hr ? '跳过 H&R' : '允许 H&R' }}</span>
                  <span>已追 {{ sub.downloaded_episodes?.length || 0 }} 集</span>
                </div>
              </div>
              <div class="flex items-center gap-1.5">
                <ToggleSwitch
                  :model-value="sub.enabled"
                  :disabled="!canWrite"
                  @update:model-value="(v: boolean) => handleToggleSubscription(sub, v)"
                />
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-destructive"
                  :disabled="!canWrite"
                  title="删除订阅"
                  @click="handleDeleteSubscription(sub)"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                </Button>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- 右卡：按类型分流（5 类目录与限速）+ 画质优选为主 & 保号过滤 -->
      <section class="space-y-4 rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-4 shadow-xs">
        <!-- 按类型分流 -->
        <div class="space-y-2.5">
          <div>
            <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">按类型分流（5 类目录与限速）</h4>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              自动按电影、剧集、动漫、纪录片与 4K 原盘分发至对应 qB 分类、保存目录与硬链目标根（限速填 0 表示不限速）
            </p>
          </div>

          <div class="overflow-x-auto rounded-xl border border-[hsl(var(--border)/0.75)]">
            <table class="w-full min-w-[640px] border-collapse text-left text-[11px]">
              <thead class="bg-[hsl(var(--muted)/0.45)] text-[hsl(var(--muted-foreground))]">
                <tr>
                  <th class="px-2.5 py-2 font-medium">媒体类型</th>
                  <th class="px-2.5 py-2 font-medium">qB 分类</th>
                  <th class="px-2.5 py-2 font-medium">qB 保存目录</th>
                  <th class="px-2.5 py-2 font-medium">硬链入库目录</th>
                  <th class="px-2.5 py-2 font-medium">下行 KB/s</th>
                  <th class="px-2.5 py-2 font-medium">上行 KB/s</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-[hsl(var(--border)/0.55)]">
                <tr v-for="rule in coreCategoryRoutes" :key="rule.media_type">
                  <td class="whitespace-nowrap px-2.5 py-1.5 font-medium text-[hsl(var(--foreground))]">
                    {{ PT_MEDIA_CATEGORY_LABELS[rule.media_type] }}
                  </td>
                  <td class="px-2 py-1.5">
                    <Input v-model="rule.qb_category" placeholder="如 cas-movie" class="h-7 text-[11px]" :disabled="!canWrite" />
                  </td>
                  <td class="px-2 py-1.5">
                    <Input v-model="rule.save_path" placeholder="/downloads/movies" class="h-7 font-mono text-[11px]" :disabled="!canWrite" />
                  </td>
                  <td class="px-2 py-1.5">
                    <Input
                      v-model="rule.organize_target_dir"
                      placeholder="/media/library/movies"
                      class="h-7 font-mono text-[11px]"
                      :disabled="!canWrite"
                    />
                  </td>
                  <td class="px-2 py-1.5">
                    <Input v-model.number="rule.dl_limit_kbps" type="number" min="0" class="h-7 w-20 text-[11px]" :disabled="!canWrite" />
                  </td>
                  <td class="px-2 py-1.5">
                    <Input v-model.number="rule.up_limit_kbps" type="number" min="0" class="h-7 w-20 text-[11px]" :disabled="!canWrite" />
                  </td>
                </tr>
                <tr v-if="defaultCategoryRoute" class="bg-[hsl(var(--muted)/0.16)]">
                  <td class="whitespace-nowrap px-2.5 py-1.5 font-medium text-[hsl(var(--muted-foreground))]">
                    {{ PT_MEDIA_CATEGORY_LABELS.default }}
                  </td>
                  <td class="px-2 py-1.5">
                    <Input v-model="defaultCategoryRoute.qb_category" placeholder="cas-default" class="h-7 text-[11px]" :disabled="!canWrite" />
                  </td>
                  <td class="px-2 py-1.5">
                    <Input v-model="defaultCategoryRoute.save_path" placeholder="/downloads/other" class="h-7 font-mono text-[11px]" :disabled="!canWrite" />
                  </td>
                  <td class="px-2 py-1.5">
                    <Input
                      v-model="defaultCategoryRoute.organize_target_dir"
                      placeholder="/media/library/other"
                      class="h-7 font-mono text-[11px]"
                      :disabled="!canWrite"
                    />
                  </td>
                  <td class="px-2 py-1.5">
                    <Input v-model.number="defaultCategoryRoute.dl_limit_kbps" type="number" min="0" class="h-7 w-20 text-[11px]" :disabled="!canWrite" />
                  </td>
                  <td class="px-2 py-1.5">
                    <Input v-model.number="defaultCategoryRoute.up_limit_kbps" type="number" min="0" class="h-7 w-20 text-[11px]" :disabled="!canWrite" />
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <hr class="border-[hsl(var(--border)/0.65)]" />

        <!-- 画质优选为主 & 保号硬过滤 -->
        <div class="space-y-3">
          <div class="flex items-center gap-1.5">
            <Sparkles class="h-4 w-4 text-[#E5B869]" />
            <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">画质优选与保号硬过滤</h4>
          </div>

          <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">最低接受画质档位</label>
              <select
                v-model="form.filter_policy.min_tier"
                class="h-8 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                :disabled="!canWrite"
              >
                <option v-for="tier in PT_TIERS" :key="tier" :value="tier">
                  {{ PT_TIER_LABELS[tier] || tier }}
                </option>
              </select>
            </div>

            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">促销优惠过滤档位</label>
              <select
                v-model="form.filter_policy.promo_mode"
                class="h-8 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                :disabled="!canWrite"
              >
                <option v-for="[val, label] in promoModeEntries" :key="val" :value="val">
                  {{ label }}
                </option>
              </select>
            </div>

            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">站点缺优惠字段时的策略</label>
              <select
                v-model="form.filter_policy.missing_promo_policy"
                class="h-8 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                :disabled="!canWrite"
              >
                <option v-for="[val, label] in missingPromoEntries" :key="val" :value="val">
                  {{ label }}
                </option>
              </select>
            </div>

            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">低空间暂停推种阈值（GB）</label>
              <Input
                v-model.number="form.qb.disk_pause_threshold_gb"
                type="number"
                min="1"
                max="50000"
                class="h-8 text-xs"
                :disabled="!canWrite"
              />
            </div>

            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">最低做种人数</label>
              <Input
                v-model.number="form.filter_policy.min_seeders"
                type="number"
                min="0"
                max="10000"
                class="h-8 text-xs"
                :disabled="!canWrite"
              />
            </div>

            <div class="grid grid-cols-2 gap-2">
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">最小体积（MB）</label>
                <Input
                  v-model.number="form.filter_policy.min_size_mb"
                  type="number"
                  min="0"
                  class="h-8 text-xs"
                  :disabled="!canWrite"
                />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">最大体积（GB）</label>
                <Input
                  v-model.number="form.filter_policy.max_size_gb"
                  type="number"
                  min="1"
                  max="2048"
                  class="h-8 text-xs"
                  :disabled="!canWrite"
                />
              </div>
            </div>
          </div>

          <div class="grid grid-cols-1 gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.16)] p-3 sm:grid-cols-2">
            <label class="flex items-center justify-between gap-2">
              <span>自动跳过 H&R 考核种</span>
              <ToggleSwitch v-model="form.filter_policy.skip_hr" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>同片同集自动去重</span>
              <ToggleSwitch v-model="form.filter_policy.dedup_same_work_episode" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>优先中字版本（+60 分）</span>
              <ToggleSwitch v-model="form.filter_policy.prefer_chinese_sub" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>优先主流官组（+45 分）</span>
              <ToggleSwitch v-model="form.filter_policy.prefer_official_group" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>排除枪版、预告与样片</span>
              <ToggleSwitch v-model="form.filter_policy.exclude_cam_and_trailer" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>接纳 4K 原盘（BDMV/ISO）</span>
              <ToggleSwitch v-model="form.filter_policy.allow_raw_disc" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>排除单层杜比视界（P5）</span>
              <ToggleSwitch v-model="form.filter_policy.exclude_dv_profile5_only" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>允许更高画质洗版</span>
              <ToggleSwitch v-model="form.filter_policy.allow_quality_upgrade" :disabled="!canWrite" />
            </label>
          </div>

          <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">包含关键词正则（可选）</label>
              <Input
                v-model="form.filter_policy.include_regex"
                placeholder="例如：国粤双语|中字"
                class="h-8 font-mono text-xs"
                :disabled="!canWrite"
              />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">排除关键词正则（可选）</label>
              <Input
                v-model="form.filter_policy.exclude_regex"
                placeholder="例如：3D|SBS|HSBS"
                class="h-8 font-mono text-xs"
                :disabled="!canWrite"
              />
            </div>
          </div>
        </div>
      </section>
    </div>

    <!-- ==================== 第三层：底层折叠区（<details> 懒展开） ==================== -->
    <div class="space-y-3">
      <!-- 折叠面板 1：同卷硬链保种入库 & 达标自动退种 -->
      <details class="group rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] shadow-xs">
        <summary class="flex cursor-pointer list-none items-center justify-between gap-2 px-4 py-3.5 text-sm font-semibold text-[hsl(var(--foreground))]">
          <div class="flex flex-wrap items-center gap-2">
            <Link2 class="h-4 w-4 text-[#E5B869]" />
            <span>同卷硬链保种入库、路径映射与达标自动退种</span>
            <Badge :variant="form.seeding_policy.auto_retire_enabled ? 'default' : 'outline'" class="text-[10px]">
              {{ form.seeding_policy.auto_retire_enabled ? '自动退种已开启' : '自动退种已关闭' }}
            </Badge>
          </div>
          <ChevronDown class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition-transform group-open:rotate-180" />
        </summary>

        <div class="space-y-4 border-t border-[hsl(var(--border)/0.6)] p-4">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">qB 容器内下载根前缀（可选，须成对填写）</label>
              <Input
                v-model="form.qb.qb_path_prefix"
                placeholder="例如：/downloads"
                class="h-8 font-mono text-xs"
                :disabled="!canWrite"
              />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">本容器对应挂载前缀（须与媒体库同卷）</label>
              <Input
                v-model="form.qb.local_path_prefix"
                placeholder="例如：/media/downloads"
                class="h-8 font-mono text-xs"
                :disabled="!canWrite"
              />
            </div>
          </div>

          <div class="grid grid-cols-1 gap-2.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.16)] p-3 sm:grid-cols-2">
            <label class="flex items-center justify-between gap-2">
              <span>下载完成后自动同卷硬链入库（严禁移动源文件）</span>
              <ToggleSwitch v-model="form.seeding_policy.auto_hardlink_on_complete" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>硬链入库后局部通知 Emby / Jellyfin 刷新</span>
              <ToggleSwitch v-model="form.seeding_policy.trigger_emby_refresh_after_link" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>开启保种达标自动退种（每小时巡检）</span>
              <ToggleSwitch v-model="form.seeding_policy.auto_retire_enabled" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>仅自动退种本插件托管标签的任务</span>
              <ToggleSwitch v-model="form.seeding_policy.retire_only_managed" :disabled="!canWrite" />
            </label>
          </div>

          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">最小保种时长（小时）</label>
              <Input v-model.number="form.seeding_policy.min_seed_hours" type="number" min="1" class="h-8 text-xs" :disabled="!canWrite" />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">达标分享率</label>
              <Input
                v-model.number="form.seeding_policy.target_ratio"
                type="number"
                step="0.1"
                min="0.1"
                max="100"
                class="h-8 text-xs"
                :disabled="!canWrite"
              />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">最大保种天数</label>
              <Input v-model.number="form.seeding_policy.max_seed_days" type="number" min="1" class="h-8 text-xs" :disabled="!canWrite" />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">H&R 考核种策略</label>
              <select
                v-model="form.seeding_policy.hr_retire_mode"
                class="h-8 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                :disabled="!canWrite"
              >
                <option value="never">始终保留不退种</option>
                <option value="after_hr_hours">满 H&R 保种时长后退种</option>
              </select>
            </div>
            <div class="space-y-1">
              <label class="text-[11px] font-medium text-[hsl(var(--foreground))]">H&R 最小保种（小时）</label>
              <Input
                v-model.number="form.seeding_policy.hr_min_seed_hours"
                type="number"
                min="24"
                class="h-8 text-xs"
                :disabled="!canWrite || form.seeding_policy.hr_retire_mode === 'never'"
              />
            </div>
          </div>

          <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2.5 text-amber-800 dark:text-amber-200">
            <div class="flex-1 space-y-1">
              <div class="flex items-center gap-2 font-medium">
                <ToggleSwitch v-model="form.seeding_policy.retire_delete_source_files" :disabled="!canWrite" />
                <span>达标退种时同步清理下载目录源文件（默认关闭）</span>
              </div>
              <p class="text-[11px] opacity-90">
                安全护栏：开启后系统会在退种前逐个核验种子内所有视频文件的硬链接计数，仅确认全部文件已在媒体库存在有效硬链接时才允许清理下载源文件，否则自动拦截保留。
              </p>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              class="h-8 shrink-0 text-xs"
              :disabled="!canRun || !pluginEnabled || !savedQbUrl"
              @click="retireModalOpen = true"
            >
              <ShieldAlert class="mr-1.5 h-3.5 w-3.5" />
              退种预演（不实际退种）
            </Button>
          </div>

          <!-- 通知事件偏好 -->
          <div class="grid grid-cols-2 gap-2 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.12)] p-3 sm:grid-cols-4">
            <label class="flex items-center justify-between gap-2">
              <span>开始下载通知</span>
              <ToggleSwitch v-model="form.notify_policy.on_download_started" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>下载完成通知</span>
              <ToggleSwitch v-model="form.notify_policy.on_download_completed" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>红种异常通知</span>
              <ToggleSwitch v-model="form.notify_policy.on_torrent_error" :disabled="!canWrite" />
            </label>
            <label class="flex items-center justify-between gap-2">
              <span>低空间预警</span>
              <ToggleSwitch v-model="form.notify_policy.on_disk_space_low" :disabled="!canWrite" />
            </label>
          </div>
        </div>
      </details>

      <!-- 折叠面板 2：二期保守刷流预留（只读说明 + 参数保活） -->
      <details class="group rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] shadow-xs">
        <summary class="flex cursor-pointer list-none items-center justify-between gap-2 px-4 py-3 text-sm font-semibold text-[hsl(var(--foreground))]">
          <div class="flex flex-wrap items-center gap-2">
            <span>二期预留：保守刷流参数（默认关闭 · 仅配置保活）</span>
            <Badge variant="outline" class="text-[10px]">一期零后台刷流</Badge>
          </div>
          <ChevronDown class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition-transform group-open:rotate-180" />
        </summary>
        <div class="space-y-3 border-t border-[hsl(var(--border)/0.6)] p-4 text-[11px] text-[hsl(var(--muted-foreground))]">
          <p>
            当前一期版本仅预留二期保守刷流配置结构，默认关闭且不会执行任何后台刷流行为；所有预留参数在保存配置与声明式备份恢复中完整保活，不会丢失。
          </p>
          <div class="grid grid-cols-2 gap-2 rounded-xl border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--muted)/0.16)] p-3 sm:grid-cols-4">
            <div>启用状态：<strong class="text-[hsl(var(--foreground))]">{{ form.brush_reserved.enabled ? '已标记' : '关闭' }}</strong></div>
            <div>仅零下载量优惠：<strong class="text-[hsl(var(--foreground))]">{{ form.brush_reserved.free_only_enforced ? '强制' : '未强制' }}</strong></div>
            <div>最大并发下载：<strong class="font-mono text-[hsl(var(--foreground))]">{{ form.brush_reserved.max_concurrent_downloading }}</strong></div>
            <div>每日上传上限：<strong class="font-mono text-[hsl(var(--foreground))]">{{ form.brush_reserved.max_daily_upload_gb }} GB</strong></div>
            <div>动态下行限速：<strong class="font-mono text-[hsl(var(--foreground))]">{{ form.brush_reserved.dynamic_dl_limit_kbps }} KB/s</strong></div>
            <div>动态上行限速：<strong class="font-mono text-[hsl(var(--foreground))]">{{ form.brush_reserved.dynamic_up_limit_kbps }} KB/s</strong></div>
            <div>人数区间：<strong class="font-mono text-[hsl(var(--foreground))]">下载 ≥{{ form.brush_reserved.min_leechers }} / 做种 ≤{{ form.brush_reserved.max_seeders }}</strong></div>
            <div>体积区间：<strong class="font-mono text-[hsl(var(--foreground))]">{{ form.brush_reserved.min_size_gb }}–{{ form.brush_reserved.max_size_gb }} GB</strong></div>
          </div>
        </div>
      </details>
    </div>

    <!-- 底部保存条 -->
    <div class="flex flex-wrap items-center justify-end gap-2 border-t border-[hsl(var(--border)/0.6)] pt-3">
      <Button
        type="button"
        variant="outline"
        size="sm"
        class="h-8 text-xs"
        :disabled="loadingConfig"
        @click="loadConfig"
      >
        重置为已保存配置
      </Button>
      <Button
        type="button"
        size="sm"
        class="h-8 text-xs"
        :disabled="!canWrite || savingConfig || togglingPlugin || (!pluginEnabled && !canTogglePlugin)"
        @click="handleSaveConfig()"
      >
        <Loader2 v-if="savingConfig || togglingPlugin" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
        <Save v-else class="mr-1.5 h-3.5 w-3.5" />
        {{ !pluginEnabled && canTogglePlugin ? '启用并保存配置' : '保存全部配置' }}
      </Button>
    </div>

    <!-- 嵌套子弹窗（z-[90]）：站点源编辑测试 / 聚合搜种推种 -->
    <PtQbSourceAndSearchModal
      :open="childModalOpen"
      :mode="childModalMode"
      :editing-source="editingSource"
      :sources="form.sources"
      :promo-mode="form.filter_policy.promo_mode"
      :missing-promo-policy="form.filter_policy.missing_promo_policy"
      :can-write="canWrite && pluginEnabled"
      :can-run="canRun && pluginEnabled"
      @close="childModalOpen = false"
      @save-source="handleSaveSourceFromModal"
      @pushed="loadTorrents(true)"
    />

    <!-- 嵌套子弹窗（z-[90]）：达标退种预演与确认执行 -->
    <PtQbRetirePreviewModal
      :open="retireModalOpen"
      :can-run="canRun && pluginEnabled"
      @close="retireModalOpen = false"
      @executed="loadTorrents(true)"
    />
  </div>
</template>
