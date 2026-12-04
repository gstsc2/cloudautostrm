<script setup lang="ts">
import { ref, reactive, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogHeader,
  AlertDialogFooter,
  AlertDialogTitle,
  AlertDialogDescription,
  AlertDialogCancel,
} from '@/components/ui/alert-dialog'
import {
  Activity,
  BarChart3,
  Save,
  FolderOpen,
  FolderOutput,
  Play,
  Pause,
  XCircle,
  RefreshCw,
  Zap,
  ListChecks,
  Database,
  Server,
  Globe,
  FileCode2,
  HardDrive,
  Plus,
  Trash2,
  BookOpen,
  History,
  ShieldAlert,
  KeyRound,
  Eye,
  EyeOff,
  Copy,
  GitCompareArrows,
  Wrench,
  ChevronDown,
  Sparkles,
  CheckCircle2,
  AlertTriangle,
  Info,
} from 'lucide-vue-next'
import ThreeWayReconcileCard from './ThreeWayReconcileCard.vue'
import StrmDirectoryPreviewCard from './StrmDirectoryPreviewCard.vue'
import {
  clearStreamHeadCache,
  fetchActiveStrmSyncJob,
  fetchPlaybackSessions,
  fetchStreamCacheStats,
  fetchStrmPrefixAudit,
  fetchStrmSyncJob,
  fetchStrmSyncState,
  pauseStrmSyncJob,
  reconcileStrmOrphans,
  rewriteStrmPrefix,
  runStrmHealthCheck,
  submitStrmSyncJob,
  updatePlaybackAccelConfig,
  type PlaybackSessionItem,
  type StreamCacheStatsResult,
  type StrmHealthCheckResult,
  type StrmPrefixAuditResult,
  type StrmReconcileResult,
  type StrmRewriteResult,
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
  submitDL302CasTask,
  fetchDL302CasTask,
  fetchDL302CasEngine,
  pauseDL302CasTask,
  resumeDL302CasTask,
  cancelDL302CasTask,
  type NativeCasEngineInfo,
  fetchDl2Stats,
  fetchDl2Health,
  migrateLegacyCasx,
  type Dl2StatsResult,
  type Dl2HealthResult,
  type DL302CasLegacyMigrateResult,
} from '@/api/dl302'
import { useToast } from '@/composables/useToast'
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
import Dl302CasTaskDialog from './Dl302CasTaskDialog.vue'
import LongJobProgressBar from '@/components/common/LongJobProgressBar.vue'
import PlaybackQualityTab from '@/components/business/playback/PlaybackQualityTab.vue'
import PlaybackTelemetryTab from '@/components/business/playback/PlaybackTelemetryTab.vue'
import { useLongJob } from '@/composables/useLongJob'
import type { DL302Config, DL302CASTask, DL302SkippedAccount, DL302SupportedAccount, DL302SupportedDriver, DL302StrmGenerateResult, ProxyTarget } from '@/types/dl302'

const props = withDefaults(
  defineProps<{
    mode?: 'full' | 'strm' | 'policy' | 'analytics'
  }>(),
  { mode: 'full' },
)

const router = useRouter()
const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const showQuarkCompareTable = ref(false)

type PolicySubTabKey = 'routes' | 'quark' | 'cas' | 'proxy'
const POLICY_SUB_KEYS: readonly string[] = ['routes', 'quark', 'cas', 'proxy']
const policySubTab = ref<PolicySubTabKey>('routes')

const POLICY_SUB_TABS: ReadonlyArray<{
  key: PolicySubTabKey
  label: string
  icon: any
  advanced?: boolean
}> = [
  { key: 'routes', label: '302 路由与加速', icon: Zap },
  { key: 'quark', label: '夸克转码策略', icon: Sparkles },
  { key: 'cas', label: 'CAS 秒传', icon: Database, advanced: true },
  { key: 'proxy', label: '播放器反代', icon: Server, advanced: true },
]

function selectPolicySubTab(sub: PolicySubTabKey) {
  policySubTab.value = sub
  if (sub === 'cas') void loadCasEngine()
  else if (sub === 'routes') {
    void loadDl2Stats()
    void loadAccelStats()
  }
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
  { key: 'advanced', label: '进阶工具（CAS / 反代）', icon: Wrench },
]

const ANALYTICS_SUB_TABS: ReadonlyArray<{ key: 'telemetry' | 'sessions' | 'quality'; label: string; icon: any }> = [
  { key: 'telemetry', label: '播放统计', icon: BarChart3 },
  { key: 'sessions', label: '播放日志', icon: History },
  { key: 'quality', label: '播放质量', icon: Activity },
]

const ADVANCED_SUB_TABS: ReadonlyArray<{ key: 'cas' | 'proxy'; label: string; icon: any }> = [
  { key: 'cas', label: 'CAS 秒传管理', icon: Database },
  { key: 'proxy', label: '播放器反代', icon: Server },
]

type StrmSubTabKey = 'preview' | 'migrate' | 'sync' | 'config' | 'health' | 'reconcile'
type StrmGroupKey = 'sync_group' | 'health_group' | 'config_group'
const STRM_SUB_KEYS: readonly string[] = ['sync', 'preview', 'health', 'reconcile', 'config', 'migrate']

const DL302_TAB_KEYS: readonly string[] = ['strm', 'dl302', 'telemetry', 'sessions', 'quality', 'cas', 'proxy']
const route = useRoute()
const activeTab = ref<Dl302TabKey>('strm')
const lastAnalyticsSub = ref<'telemetry' | 'sessions' | 'quality'>('telemetry')
const lastAdvancedSub = ref<'cas' | 'proxy'>('cas')
const strmSubTab = ref<StrmSubTabKey>(
  STRM_SUB_KEYS.includes(String(route.query.sub || '')) ? (String(route.query.sub) as StrmSubTabKey) : 'sync',
)
const lastStrmSync = ref<'sync' | 'preview'>('sync')
const lastStrmHealth = ref<'health' | 'reconcile'>('health')
const lastStrmConfig = ref<'config' | 'migrate'>('config')

const activeStrmGroup = computed<StrmGroupKey>(() => {
  if (strmSubTab.value === 'sync' || strmSubTab.value === 'preview') return 'sync_group'
  if (strmSubTab.value === 'health' || strmSubTab.value === 'reconcile') return 'health_group'
  return 'config_group'
})

function selectStrmSubTab(sub: StrmSubTabKey) {
  strmSubTab.value = sub
  if (sub === 'sync' || sub === 'preview') lastStrmSync.value = sub
  else if (sub === 'health' || sub === 'reconcile') lastStrmHealth.value = sub
  else lastStrmConfig.value = sub
}

function selectStrmGroup(group: StrmGroupKey) {
  if (group === 'sync_group') selectStrmSubTab(lastStrmSync.value)
  else if (group === 'health_group') selectStrmSubTab(lastStrmHealth.value)
  else selectStrmSubTab(lastStrmConfig.value)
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

// F-053: 会话化播放申请日志
const sessionsLoading = ref(false)
const playbackSessions = ref<PlaybackSessionItem[]>([])
const sessionsOnlyErrors = ref(false)

async function loadPlaybackSessions() {
  sessionsLoading.value = true
  try {
    const res = await fetchPlaybackSessions({
      only_errors: sessionsOnlyErrors.value || undefined,
      hours: 168,
      page: 1,
      page_size: 40,
    })
    playbackSessions.value = res.items
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载播放会话日志失败'))
  } finally {
    sessionsLoading.value = false
  }
}

// F-054: 播放加速（片头首段缓存 + Nginx 零缓冲直通）
const accelStats = ref<StreamCacheStatsResult | null>(null)
const accelForm = reactive({
  head_cache_enabled: true,
  head_cache_mb_per_file: 16,
  head_cache_max_total_mb: 512,
  prefetch_chunks: 1,
})
const savingAccel = ref(false)

async function loadAccelStats() {
  try {
    const res = await fetchStreamCacheStats()
    accelStats.value = res
    accelForm.head_cache_enabled = res.config.head_cache_enabled
    accelForm.head_cache_mb_per_file = res.config.head_cache_mb_per_file
    accelForm.head_cache_max_total_mb = res.config.head_cache_max_total_mb
    accelForm.prefetch_chunks = res.config.prefetch_chunks
  } catch {
    // ignore optional panel load error
  }
}

async function handleSaveAccel() {
  savingAccel.value = true
  try {
    await updatePlaybackAccelConfig({
      head_cache_enabled: accelForm.head_cache_enabled,
      head_cache_mb_per_file: Number(accelForm.head_cache_mb_per_file),
      head_cache_max_total_mb: Number(accelForm.head_cache_max_total_mb),
      prefetch_chunks: Number(accelForm.prefetch_chunks),
    })
    toast.success('播放加速配置已保存')
    await loadAccelStats()
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存失败'))
  } finally {
    savingAccel.value = false
  }
}

async function handleClearHeadCache() {
  try {
    const res = await clearStreamHeadCache()
    toast.success(`已清理 ${res.removed_files} 个缓存分片，释放 ${formatBytes(res.freed_bytes)}`)
    await loadAccelStats()
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理缓存失败'))
  }
}

// F-039: STRM 死链巡检与一键自愈
const healthChecking = ref(false)
const strmHealthResult = ref<StrmHealthCheckResult | null>(null)

async function handleStrmHealthCheck(autoHeal: boolean) {
  healthChecking.value = true
  try {
    const res = await runStrmHealthCheck({ probe_http: false, auto_heal: autoHeal, limit: 500 })
    strmHealthResult.value = res
    toast.success(autoHeal ? 'STRM 巡检与自愈完成' : 'STRM 死链巡检完成', {
      description: res.message,
    })
  } catch (err) {
    toast.error(extractErrorMessage(err, 'STRM 巡检失败'))
  } finally {
    healthChecking.value = false
  }
}

// R2-52 + T11: 孤儿 STRM 对账与安全移入 .trash/（接入 useLongJob 进度条）
const reconcilingOrphans = ref(false)
const strmReconcileResult = ref<StrmReconcileResult | null>(null)
const strmLongJob = useLongJob<any>({
  storageKey: 'dl302-strm-long-job',
  label: 'STRM 同步 / 对账',
  module: 'strm_sync',
})

async function handleStrmReconcile(dryRun: boolean) {
  reconcilingOrphans.value = true
  try {
    const res = await strmLongJob.run(() => reconcileStrmOrphans(dryRun))
    if (!res) return
    strmReconcileResult.value = res
    if (res.ok) {
      toast.success(dryRun ? '孤儿 STRM 预览完成' : '孤儿 STRM 对账完成', {
        description: res.message,
      })
    } else {
      toast.info(res.message || '未执行孤儿对账')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '孤儿 STRM 对账失败'))
  } finally {
    reconcilingOrphans.value = false
  }
}

function handleTabSelect(key: Dl302TabKey) {
  activeTab.value = key
  if (key === 'telemetry' || key === 'sessions' || key === 'quality') {
    lastAnalyticsSub.value = key
  } else if (key === 'cas' || key === 'proxy') {
    lastAdvancedSub.value = key
  }
  if (key === 'dl302') {
    void loadAccelStats()
    void loadDl2Stats()
  } else if (key === 'sessions') loadPlaybackSessions()
  else if (key === 'cas') loadCasEngine()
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
    if (sub === 'accel') {
      policySubTab.value = 'routes'
      void loadAccelStats()
    } else if (POLICY_SUB_KEYS.includes(sub)) {
      policySubTab.value = sub as PolicySubTabKey
      if (sub === 'cas') void loadCasEngine()
    } else if (key === 'cas' || key === 'proxy') {
      policySubTab.value = key
      if (key === 'cas') void loadCasEngine()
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
watch(() => [route.query.tab, route.query.sub], ([t]) => applyRouteTab(t))

// ---------------- v2.39.12: 夸克播放策略 3 大板块场景与优缺点 + 一键预设 + 组合体检 ----------------
type QuarkPresetKey = 'lan_remux' | 'anti_limit_302' | 'multi_wan_smooth'

const QUARK_PRESETS: ReadonlyArray<{
  key: QuarkPresetKey
  title: string
  badge: string
  desc: string
}> = [
  {
    key: 'lan_remux',
    title: '家庭内网看 4K 原盘',
    badge: '画质无损',
    desc: '内网走原画保杜比/原盘音轨，外网自动切超清转码 302 省上行带宽',
  },
  {
    key: 'anti_limit_302',
    title: '防下载限速全转码 302',
    badge: '最省心推荐',
    desc: '内外网全走夸克云端转码真 302，零下载额度消耗、不占 NAS 带宽',
  },
  {
    key: 'multi_wan_smooth',
    title: '多人外网兼顾流畅',
    badge: '抗并发稳播',
    desc: '优先转码流降码率，降级走网页窗口反代避开单号 TV 异地多 IP 风控',
  },
]

const QUARK_PLAY_MODE_GUIDES: Record<
  'all_streaming' | 'wan_streaming' | 'download',
  {
    title: string
    tags: { text: string; tone: 'emerald' | 'sky' | 'amber' }[]
    scenario: string
    pros: string
    cons: string
  }
> = {
  all_streaming: {
    title: '全场景转码 302（推荐）',
    tags: [
      { text: '省下载额度', tone: 'emerald' },
      { text: '不占 NAS 带宽', tone: 'sky' },
    ],
    scenario: '日常看剧/综艺/动漫，追求起播快、不被夸克下载额度限速，且不想消耗 NAS 上行流量。',
    pros: '内外网统一走夸克 TV method=streaming 真 307/302 直连，几乎不扣下载流量配额、不经 NAS 中转。',
    cons: '非原盘封装（部分杜比视界/无损全景声/多音轨/外挂内封字幕可能被云端转码精简）；极少数刚上传新片或 .iso 无转码流需靠下方兜底策略。',
  },
  wan_streaming: {
    title: '仅外网转码 302',
    tags: [
      { text: '内网杜比原盘', tone: 'emerald' },
      { text: '外网真 302', tone: 'sky' },
    ],
    scenario: '在家电视/Apple TV 用 Infuse/Kodi 看 4K REMUX 原盘，出门手机/平板外网追剧兼顾省流量。',
    pros: '内网（命中下方内网 CIDR）走原画流保留完整音轨字幕，外网自动切云端转码 302 避免卡顿与 NAS 上行打满。',
    cons: '内网播放原画仍计入夸克下载通道额度（重度刷大体积原盘可能触发官方限速），需正确填写内网网段 CIDR。',
  },
  download: {
    title: '原画下载（传统）',
    tags: [
      { text: '杜比/原盘无损', tone: 'emerald' },
      { text: '会耗下载额度', tone: 'amber' },
    ],
    scenario: '极致画质党、家庭影音室高码率原盘/全景声，或云端尚未转码的蓝光 ISO/特殊封装资源。',
    pros: '100% 原始文件比特流，完整保留杜比视界、DTS-HD/TrueHD、多音轨与内封特效字幕。',
    cons: '消耗夸克下载通道流量额度（超额后易限速）；若回退到网页接口反代，会占用 NAS 出口带宽。',
  },
}

const QUARK_API_GUIDES: Record<
  'auto' | 'tv' | 'web',
  { title: string; scenario: string; pros: string; cons: string }
> = {
  auto: {
    title: '自动（TV 优先 · 推荐）',
    scenario: '绝大多数单人/家庭用户通用首选。',
    pros: '账号已绑定 TV 扫码凭据时优先走 TV 接口拿免 Referer 高速直链，未绑或失效时自动平滑回退网页接口不中断。',
    cons: '多地多人共享同一个夸克账号并发看原画时，TV 接口可能触发官方设备/IP 并发风控。',
  },
  tv: {
    title: '仅 TV API',
    scenario: '已完成夸克 TV 扫码授权，希望严格走 307 直连、彻底杜绝任何流量走 NAS 网页反代。',
    pros: '链接不强绑网页 Referer，播放器 307 直连成功率高、基本不占 NAS 带宽。',
    cons: '若账号 TV 凭据过期或未扫码则直接报错无回退；夸克官方对单账号 TV 端异地多 IP 并发更敏感，多人共享建议配多账号负载均衡。',
  },
  web: {
    title: '仅网页反代',
    scenario: '未扫 TV 码（仅有网页 Cookie），或多人多地共享同一账号希望绕开 TV 端并发风控。',
    pros: '仅需普通网页 Cookie，多端通过 NAS 统一出口访问，规避单号异地多 IP 触发 TV 设备风控。',
    cons: '夸克网页直链强制校验 Cookie 与 Referer，必须经 NAS 流式反代转发，会消耗 NAS 本地上下行带宽。',
  },
}

const QUARK_TRANSPORT_GUIDES: Record<
  'auto' | 'proxy' | 'redirect',
  { title: string; scenario: string; pros: string; cons: string }
> = {
  auto: {
    title: '自动（推荐）',
    scenario: '默认最佳实践：智能区分接口特性与客户端兼容性。',
    pros: 'TV 直链自动 307 零中转，网页直链自动走 Range 窗口反代注入 Cookie/Referer + 片头缓存加速首帧。',
    cons: '不同账号类型行为略有差异（可在下方「播放记录」一眼看到实际命中的是 302 还是反代）。',
  },
  proxy: {
    title: '强制窗口反代',
    scenario: '播放器较挑剔（电视内置播放器/旧版 Kodi/浏览器网页播放），或多人异地共享需统一收口到 NAS 出口 IP。',
    pros: '兼容几乎全部播放器，支持片头片尾内存快缓与 Seek 加速，所有请求从 NAS 单 IP 发出减少多地风控。',
    cons: '视频流全程经过 NAS 转发，受 NAS 带宽与 CPU 约束，高码率 4K 多路并发时对带宽要求较高。',
  },
  redirect: {
    title: '强制 307 直链',
    scenario: '确定使用 TV API 且播放器支持 307 跳转（Infuse / VidHub / 爆米花 / MPV），希望 NAS 带宽占用绝对为 0。',
    pros: 'NAS 仅返回几百字节 307 跳转头，完全不中转媒体流，带宽零开销。',
    cons: '若上方取链接口落到网页接口，外部播放器因缺失夸克 Cookie/Referer 极易直接 403 播不了。',
  },
}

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
      text: '组合冲突预警：「仅网页反代」+「强制 307 直链」会让播放器直连需要 Cookie/Referer 的网页链，极易报 403 播放失败！建议将传输策略改为「自动」或「强制窗口反代」。',
    })
  }
  if (form.quark_download_api === 'tv') {
    tips.push({
      level: 'info',
      text: '并发边界提醒：夸克 TV 接口同一账号在多地不同 IP 同时播放可能触发官方并发/设备风控；多人异地共享建议开启上方多账号负载均衡，或将取链改「自动/仅网页反代」。',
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
  dl2_route_strategy: 'priority' as 'priority' | 'weighted_rr' | 'smart',
  dl2_prefer_cached_account: true,
  quark_download_api: 'auto' as 'auto' | 'tv' | 'web',
  quark_intranet_transport: 'auto' as 'auto' | 'redirect' | 'proxy',
  quark_play_mode: 'download' as 'all_streaming' | 'wan_streaming' | 'download',
  quark_wan_streaming_enabled: false,
  quark_lan_default_quality: '4k' as '4k' | 'super' | 'high' | 'low',
  quark_wan_default_quality: 'super' as '4k' | 'super' | 'high' | 'low',
  quark_streaming_fallback: 'fallback_raw' as 'fallback_raw' | 'strict',
  dl2_url_token: '',
  strm_enabled: false,
  strm_mode: 'auto' as 'auto' | 'independent',
  strm_layout: 'account' as 'account' | 'flat',
  strm_root_dir: '/strm',
  strm_prefix_url: '',
  strm_include_cas_root_dir: false,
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
  toast.info('已生成 24 位随机 Token，请点击下方「保存 302 设置」使其生效')
}
async function copyDl2UrlToken() {
  const tok = form.dl2_url_token.trim()
  if (!tok) return
  try {
    await navigator.clipboard.writeText(tok)
    toast.success('已复制播放直链 Token')
  } catch {
    toast.error('复制失败，请手动选中复制')
  }
}

const DL2_ROUTE_STRATEGY_OPTIONS = [
  {
    value: 'priority' as const,
    label: '固定主备优先',
    badge: '默认',
    desc: '按账号默认/优先级顺序固定尝试，主号失效或 401/403/429 时自动故障切换至同网盘备号。',
  },
  {
    value: 'weighted_rr' as const,
    label: '平滑加权轮询 (SWRR)',
    badge: '负载均衡',
    desc: '按各账号播放权重 (0–100) 平滑分摊并发播放压力；权重为 0 的账号仅作故障备胎。',
  },
  {
    value: 'smart' as const,
    label: '智能最优健康选路',
    badge: '推荐多号',
    desc: '结合近期解析耗时、错误率、401/429 冷却及非会员大文件限速自动动态调权，优先走最快健康号。',
  },
] as const

const DL2_DRIVE_OPTIONS = [
  { driveType: 'cloud189', route: '/dl2/189', mode: '302 直连', label: '天翼云盘 (189)', note: '网页 Cookie 真 302，>950MB 短路直调 + 下一集自动预热' },
  { driveType: '115', route: '/dl2/115', mode: '302 直连', label: '115 网盘 (115)', note: 'm115 proapi 直链，按播放器 UA 分桶缓存防 403' },
  { driveType: 'cloud139', route: '/dl2/139', mode: '302 直连', label: '中国移动云盘 (139)', note: 'hcy/file/getDownloadUrl 真 302 直链' },
  { driveType: '123pan', route: '/dl2/123', mode: '302 直连', label: '123 云盘 (123)', note: 'download_info 签名 + params 解包真 302' },
  { driveType: 'aliyun', route: '/dl2/aliyun', mode: '302 直连', label: '阿里云盘 (aliyun)', note: '优先 OpenAPI getDownloadUrl，回退 v2 直链' },
  { driveType: 'quark', route: '/dl2/quark', mode: 'TV真302/反代', label: '夸克网盘 (quark)', note: '有 TV 凭据优先走高速真 302（支持外网多码率），缺失时回退网页流式反代' },
  { driveType: 'uc', route: '/dl2/uc', mode: '流式反代', label: 'UC 网盘 (uc)', note: '长连接池 Range 流式反代 + 片头 2MB/片尾 1MB 内存快缓' },
  { driveType: 'guangya', route: '/dl2/guangya', mode: '流式反代', label: '光鸭云盘 (guangya)', note: '长连接池 Range 流式反代 + 片头 2MB/片尾 1MB 内存快缓' },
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

// --- Proxy Targets ---
const PROXY_TYPE_OPTIONS = [
  { value: 'fnos', label: '飞牛影视' },
  { value: 'emby', label: 'Emby' },
  { value: 'jellyfin', label: 'Jellyfin' },
  { value: 'generic', label: '通用透传' },
] as const
const proxyTargets = ref<(ProxyTarget & { _key: number })[]>([])
let proxyTargetKeySeq = 0

function addProxyTarget() {
  proxyTargets.value.push({
    id: '',
    name: '',
    type: 'generic',
    target_url: '',
    listen_addr: '',
    path_offset: 0,
    enabled: true,
    _key: ++proxyTargetKeySeq,
  })
}

function removeProxyTarget(index: number) {
  proxyTargets.value.splice(index, 1)
}

const casSubmitting = reactive<Record<number, boolean>>({})
const casActionLoading = reactive<Record<string, boolean>>({})

const taskDialog = reactive({ open: false, accountId: 0, accountName: '' })
const fastComputeDialog = reactive({ open: false, account: null as DL302SupportedAccount | null })

let pollTimer: ReturnType<typeof setTimeout> | null = null
let pollInFlight = false
let pollDelayMs = 3000
let pollSession = 0

function applyConfig(data: DL302Config) {
  form.intranet_cidrs_text = Array.isArray(data.intranet_cidrs) ? data.intranet_cidrs.filter(Boolean).join('\n') : ''
  form.auto_balance = Boolean(data.auto_balance)
  form.cas_root_dir = String(data.cas_root_dir || '')
  form.cas_workers = Number(data.cas_workers) > 0 ? Number(data.cas_workers) : 4
  form.copy_download_mode = data.copy_download_mode === '1' ? '1' : '0'
  form.dl2_strm_drives = Array.isArray(data.dl2_strm_drives) ? [...data.dl2_strm_drives] : ['cloud189']
  form.dl2_route_strategy =
    data.dl2_route_strategy === 'weighted_rr' || data.dl2_route_strategy === 'smart'
      ? data.dl2_route_strategy
      : 'priority'
  form.dl2_prefer_cached_account = data.dl2_prefer_cached_account !== false
  form.quark_download_api =
    data.quark_download_api === 'tv' || data.quark_download_api === 'web'
      ? data.quark_download_api
      : 'auto'
  form.quark_intranet_transport =
    data.quark_intranet_transport === 'redirect' || data.quark_intranet_transport === 'proxy'
      ? data.quark_intranet_transport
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
  form.dl2_url_token = String(data.dl2_url_token || '')
  form.strm_enabled = Boolean(data.strm_enabled)
  form.strm_mode = data.strm_mode === 'independent' ? 'independent' : 'auto'
  form.strm_layout = data.strm_layout === 'flat' ? 'flat' : 'account'
  form.strm_root_dir = String(data.strm_root_dir || '/strm')
  form.strm_prefix_url = String(data.strm_prefix_url || '')
  form.strm_include_cas_root_dir = Boolean(data.strm_include_cas_root_dir)
  form.strm_source_priority = data.strm_source_priority === 'cas_first' ? 'cas_first' : 'video_first'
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
    proxyTargets.value = data.proxy_targets.map((t) => ({ ...t, _key: ++proxyTargetKeySeq }))
  }
}

async function loadPage() {
  stopPoller()
  loading.value = true
  try {
    const [driverData, configData] = await Promise.all([fetchDL302SupportedDrivers(), fetchDL302Config()])
    drivers.value = driverData
    applyConfig(configData)
    if (!strmSummary.enabled && !String(route.query.sub || '').trim()) {
      selectStrmSubTab('config')
    }
    startPoller()
  } catch (e) {
    toast.error(extractErrorMessage(e, '加载失败'))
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
  if (account.drive_type === 'cloud139') {
    fastComputeDialog.account = account
    fastComputeDialog.open = true
    return
  }
  void doGenerate(account, false)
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
    toast.success(result.message || 'CAS 任务已提交')
    startPoller()
  } catch (e) {
    toast.error(extractErrorMessage(e, '提交 CAS 任务失败'))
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
  fastCompute: false,
})

function openScopedCasDialog(account: DL302SupportedAccount) {
  if (!canWrite.value || !canGenerateCas(account)) return
  scopedCasDialog.account = account
  scopedCasDialog.dirPathsText = ''
  scopedCasDialog.filePathsText = ''
  scopedCasDialog.fastCompute = account.drive_type === 'cloud139'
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
  scopedCasDialog.open = false
  scopedCasDialog.account = null
  void doGenerate(account, scopedCasDialog.fastCompute, {
    dir_paths: dirPaths,
    file_paths: filePaths,
  })
}
function confirmFastCompute(fastCompute: boolean) {
  const account = fastComputeDialog.account
  fastComputeDialog.open = false
  fastComputeDialog.account = null
  if (account) void doGenerate(account, fastCompute)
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

// --- CIDR parse ---
function parseCIDRText(text: string): string[] | null {
  const parts = String(text || '')
    .split(/[\r\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (!parts.length) return null
  return Array.from(new Set(parts))
}

// --- section saves ---
async function saveProxy() {
  if (!canWrite.value) return
  savingProxy.value = true
  try {
    const targets = proxyTargets.value.map(({ _key, ...rest }) => rest)
    const data = await patchDL302Config({
      intranet_cidrs: parseCIDRText(form.intranet_cidrs_text),
      proxy_targets: targets.length > 0 ? targets as any : null,
    })
    applyConfig(data)
    toast.success('反代设置已保存，已触发 dl302 重载')
  } catch (e) {
    toast.error(extractErrorMessage(e, '保存失败'))
  } finally {
    savingProxy.value = false
  }
}
async function saveDl302() {
  if (!canWrite.value) return
  savingDl302.value = true
  try {
    const data = await patchDL302Config({
      auto_balance: Boolean(form.auto_balance),
      dl2_strm_drives: [...form.dl2_strm_drives],
      dl2_route_strategy: form.dl2_route_strategy,
      dl2_prefer_cached_account: Boolean(form.dl2_prefer_cached_account),
      quark_download_api: form.quark_download_api,
      quark_intranet_transport: form.quark_intranet_transport,
      quark_play_mode: form.quark_play_mode,
      quark_wan_streaming_enabled: form.quark_play_mode !== 'download',
      quark_lan_default_quality: form.quark_lan_default_quality,
      quark_wan_default_quality: form.quark_wan_default_quality,
      quark_streaming_fallback: form.quark_streaming_fallback,
      dl2_url_token: form.dl2_url_token.trim(),
    })
    applyConfig(data)
    await loadDl2Stats()
    toast.success('302 与多账号选路设置已保存（选路策略即时生效）')
  } catch (e) {
    toast.error(extractErrorMessage(e, '保存失败'))
  } finally {
    savingDl302.value = false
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
  if (!canWrite.value) return
  savingCas.value = true
  try {
    const data = await patchDL302Config({
      cas_root_dir: form.cas_root_dir ? form.cas_root_dir.trim() : null,
      cas_workers: Number(form.cas_workers) > 0 ? Number(form.cas_workers) : 4,
      copy_download_mode: form.copy_download_mode,
    })
    applyConfig(data)
    toast.success('CAS 设置已保存')
  } catch (e) {
    toast.error(extractErrorMessage(e, '保存失败'))
  } finally {
    savingCas.value = false
  }
}
async function saveStrm() {
  if (!canWrite.value) return
  savingStrm.value = true
  try {
    const data = await patchDL302Config({
      strm_enabled: Boolean(form.strm_enabled),
      strm_mode: form.strm_mode,
      strm_layout: form.strm_layout,
      strm_root_dir: form.strm_root_dir.trim() || '/strm',
      strm_prefix_url: form.strm_prefix_url ? form.strm_prefix_url.trim() : null,
      strm_include_cas_root_dir: Boolean(form.strm_include_cas_root_dir),
      strm_source_priority: form.strm_source_priority,
    })
    applyConfig(data)
    toast.success('STRM 设置已保存')
  } catch (e) {
    toast.error(extractErrorMessage(e, '保存失败'))
  } finally {
    savingStrm.value = false
  }
}
async function quickEnableStrm() {
  if (!canWrite.value || savingStrm.value) return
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
      strm_source_priority: form.strm_source_priority,
    })
    applyConfig(data)
    toast.success('已开启全局 STRM 生成', {
      description: '后续扫描/整理入库时将自动生成 .strm 文件，也可直接点击「立即生成 STRM」。',
    })
  } catch (e) {
    toast.error(extractErrorMessage(e, '开启 STRM 失败'))
  } finally {
    savingStrm.value = false
  }
}
async function handleGenerateStrm() {
  if (!canWrite.value) return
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

const newPrefixValidation = computed<{ error: string; warning: string }>(() => {
  const raw = rewriteForm.new_prefix.trim()
  if (!raw) return { error: '', warning: '' }
  if (!/^https?:\/\//i.test(raw)) {
    return { error: '新前缀必须以 http:// 或 https:// 开头', warning: '' }
  }
  try {
    const parsed = new URL(raw)
    if (parsed.pathname && parsed.pathname !== '/') {
      return { error: '新前缀只能填写协议、域名/IP 与端口，不能包含子路径（如 /dl/quark）', warning: '' }
    }
    if (parsed.port === '5226') {
      return {
        error: '',
        warning: '检测到端口 5226（常用于反代端口）；若直连 302 播放，请确认实际端口（常见 5115 / 9000 / 5116）。',
      }
    }
  } catch {
    return { error: '请输入合法的 URL（如 http://192.168.1.10:5115 或 https://media.example.com）', warning: '' }
  }
  return { error: '', warning: '' }
})

async function loadPrefixAudit() {
  try {
    prefixAudit.value = await fetchStrmPrefixAudit()
    if (!rewriteForm.old_prefix && prefixAudit.value?.entries?.length) {
      rewriteForm.old_prefix = prefixAudit.value.entries[0].base
    }
    if (!rewriteForm.new_prefix && form.strm_prefix_url) {
      rewriteForm.new_prefix = form.strm_prefix_url
    }
  } catch {
    // 忽略目录尚未创建场景
  }
}

async function handleRewritePrefix(dryRun: boolean) {
  const targetNew = rewriteForm.new_prefix.trim().replace(/\/+$/, '')
  if (!targetNew) {
    toast.error('请输入新的播放地址前缀（如 http://192.168.9.200:5116）')
    return
  }
  if (newPrefixValidation.value.error) {
    toast.error(newPrefixValidation.value.error)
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
  if (!window.confirm(`确定将 .strm 播放地址从 ${snap.to} 一键回滚至 ${snap.from} 吗？`)) return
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
const strmCheckpoints = ref<StrmScanCheckpointItem[]>([])
const strmSyncAccounts = ref<Array<{ id: number; name: string; drive_type: string }>>([])
const strmPausing = ref(false)
let strmJobPollTimer: number | null = null

const globalSyncState = computed(() => {
  const list = strmSyncState.value?.states || []
  return list.find((s) => s.account_id === 0) || list[0] || null
})

function stopStrmJobPoll() {
  if (strmJobPollTimer !== null) {
    window.clearTimeout(strmJobPollTimer)
    strmJobPollTimer = null
  }
}

function scheduleStrmJobPoll(jobId: string) {
  stopStrmJobPoll()
  strmJobPollTimer = window.setTimeout(async () => {
    try {
      const latest = await fetchStrmSyncJob(jobId)
      if (!latest?.found) {
        strmSyncing.value = false
        return
      }
      strmSyncJob.value = latest
      if (latest.finished) {
        strmSyncing.value = false
        strmPausing.value = false
        if (latest.result) strmSyncResult.value = latest.result
        if (latest.paused) {
          toast.info(latest.message || '已安全暂停并保存扫盘断点')
        } else if (latest.status === 'success') {
          toast.success(latest.message || 'STRM 同步完成')
        } else {
          toast.error(latest.error || latest.message || 'STRM 同步失败')
        }
        await Promise.all([loadStrmSyncState(), loadActiveStrmSyncJob(), loadPrefixAudit(), refreshConfig()])
        return
      }
      scheduleStrmJobPoll(jobId)
    } catch {
      scheduleStrmJobPoll(jobId)
    }
  }, 1500)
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
    strmSyncAccounts.value = res.accounts || []
    if (res.active_job && !res.active_job.finished) {
      strmSyncJob.value = res.active_job
      strmSyncing.value = true
      scheduleStrmJobPoll(res.active_job.job_id)
    } else if (res.latest_job) {
      strmSyncJob.value = res.latest_job
      if (res.latest_job.result) strmSyncResult.value = res.latest_job.result
      strmSyncing.value = false
    }
  } catch {
    // 忽略初始化前
  }
}

async function handleStrmSync(mode: 'full' | 'incremental', overrideAccountId?: number) {
  if (!canWrite.value) return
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
  void loadPrefixAudit()
  void loadStrmSyncState()
  void loadActiveStrmSyncJob()
  void loadDl2Stats()
  strmLongJob.restoreIfActive()
})
onBeforeUnmount(() => {
  stopPoller()
  stopStrmJobPoll()
})
</script>

<template>
  <div :class="props.mode === 'full' ? 'mx-auto max-w-6xl' : 'w-full'">
    <!-- Header（仅 full 独立页展示；三路归位时由宿主页面提供精简头） -->
    <div v-if="props.mode === 'full'" class="mb-5 flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 class="text-xl font-bold text-[hsl(var(--foreground))]">🌐 302 代理</h2>
        <p class="mt-0.5 text-sm text-[hsl(var(--muted-foreground))]">DL302 直连 / 反代、CAS 秒传与 STRM 生成</p>
      </div>
      <Button variant="outline" size="sm" :disabled="loading" @click="loadPage">
        <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': loading }" />
        刷新页面
      </Button>
    </div>

    <!-- 4 主 Tab（仅 full 模式显示） -->
    <div v-if="props.mode === 'full'" class="mb-4 flex overflow-x-auto overscroll-x-contain">
      <div class="mp-tabs">
        <button
          v-for="tab in PRIMARY_TABS"
          :key="tab.key"
          type="button"
          class="mp-tab shrink-0"
          :class="activePrimaryTab === tab.key ? 'mp-tab--active' : ''"
          @click="handlePrimaryTabSelect(tab.key)"
        >
          <component :is="tab.icon" class="h-4 w-4" />
          {{ tab.label }}
        </button>
      </div>
    </div>

    <!-- 播放分析二级切换（full 或 analytics 模式） -->
    <div v-if="activePrimaryTab === 'analytics' && (props.mode === 'full' || props.mode === 'analytics')" class="mb-5 flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <button
          v-for="sub in ANALYTICS_SUB_TABS"
          :key="sub.key"
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition-colors cursor-pointer"
          :class="
            activeTab === sub.key
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))] font-semibold'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
          "
          @click="handleTabSelect(sub.key)"
        >
          <component :is="sub.icon" class="h-3.5 w-3.5" />
          {{ sub.label }}
        </button>
      </div>
      <Button v-if="props.mode === 'analytics'" variant="outline" size="sm" :disabled="loading" @click="loadPage">
        <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
        刷新
      </Button>
    </div>

    <!-- 进阶工具二级切换（仅 full 模式） -->
    <div v-if="props.mode === 'full' && activePrimaryTab === 'advanced'" class="mb-5 flex flex-wrap items-center gap-2">
      <button
        v-for="sub in ADVANCED_SUB_TABS"
        :key="sub.key"
        type="button"
        class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition-colors cursor-pointer"
        :class="
          activeTab === sub.key
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))] font-semibold'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
        "
        @click="handleTabSelect(sub.key)"
      >
        <component :is="sub.icon" class="h-3.5 w-3.5" />
        {{ sub.label }}
      </button>
      <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
        普通 STRM + 302 播放无需配置此页，仅在使用旧版 CAS 迁移或 8097 透明反代时按需开启
      </span>
    </div>

    <!-- policy 模式全宽标题 + 4 分区胶囊导航（与「搜索与 AI」「系统与维护」视觉统一） -->
    <div
      v-if="props.mode === 'policy'"
      class="mb-5 flex flex-wrap items-center justify-between gap-3"
    >
      <div>
        <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">播放与 302</h2>
        <p class="text-xs text-[hsl(var(--muted-foreground))]">
          全宽分栏管理 8 大网盘 /dl2/ 直链路由、多账号负载均衡、夸克转码策略，以及 CAS 秒传与播放器反代进阶引擎
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <div class="inline-flex flex-wrap items-center gap-1 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.5)] p-1 text-xs">
          <button
            v-for="sub in POLICY_SUB_TABS"
            :key="sub.key"
            type="button"
            class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition cursor-pointer"
            :class="
              policySubTab === sub.key
                ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-xs'
                : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="selectPolicySubTab(sub.key)"
          >
            <component :is="sub.icon" class="h-3.5 w-3.5" />
            <span>{{ sub.label }}</span>
            <span
              v-if="sub.advanced"
              class="rounded px-1 py-0.5 text-[9.5px] leading-none"
              :class="
                policySubTab === sub.key
                  ? 'bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))]'
                  : 'bg-[hsl(var(--background)/0.7)] text-[hsl(var(--muted-foreground))]'
              "
            >
              进阶
            </span>
          </button>
        </div>
        <Button variant="outline" size="sm" class="h-8 px-2.5 text-xs" :disabled="loading" @click="loadPage">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          刷新
        </Button>
      </div>
    </div>

    <!-- Loading -->
    <div v-if="loading" class="space-y-4">
      <Skeleton v-for="i in 4" :key="i" class="h-28 w-full rounded-xl" />
    </div>

    <template v-else>
      <LongJobProgressBar
        class="mb-4"
        :running="strmLongJob.running.value"
        label="STRM 同步 / 对账"
        :stage="strmLongJob.stage.value"
        :done="strmLongJob.done.value"
        :total="strmLongJob.total.value"
        :percent="strmLongJob.percent.value"
        :message="strmLongJob.message.value"
        :elapsed-sec="strmLongJob.elapsedSec.value"
        :eta-sec="strmLongJob.etaSec.value"
        :error-message="strmLongJob.errorMessage.value"
        :cancellable="true"
        @cancel="strmLongJob.cancel()"
      />

      <!-- T7: 播放质量回流看板 -->
      <div v-if="activeTab === 'quality'" class="space-y-6">
        <PlaybackQualityTab />
      </div>

      <!-- 302 播放遥测（原「订阅与播放」页迁入） -->
      <div v-if="activeTab === 'telemetry'" class="space-y-6">
        <PlaybackTelemetryTab />
      </div>

      <!-- ================= 302 设置与播放加速 ================= -->
      <div v-show="activeTab === 'dl302'" class="w-full space-y-5">
        <!-- 子区 1：302 路由与加速（全宽 12 栅格左右两栏：左 7 列网盘开关+播放加速，右 5 列多账号选路+Token+健康表） -->
        <div v-show="props.mode !== 'policy' || policySubTab === 'routes'" class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
          <div class="space-y-5 xl:col-span-7">
        <!-- v2.31.0: 自研 /dl2/ 全网盘 302 / 流式反代引擎面板 -->
        <SettingCard
          title="自研 /dl2/ 全网盘 302 与流式反代引擎"
          description="8 大网盘全原生支持（5 盘真 302 直连 + 夸克/UC/光鸭 Range 流式反代与片头片尾内存快缓 + 下一集自动预热）；外部反代可对接 POST /api/dl2/resolve"
          :icon="Zap"
        >
          <div class="space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-2 text-xs text-sky-700 dark:text-sky-300">
              <span>
                通道状态：{{ dl2Stats?.enabled !== false ? '已启用' : '已关闭' }} · 已接入 {{ dl2Stats?.supported_drives?.length ?? 8 }} 大网盘
              </span>
              <span v-if="dl2Stats" class="tabular-nums">
                直链缓存 {{ dl2Stats.cache_size }} 条 · 命中 {{ dl2Stats.hits }} / 未中 {{ dl2Stats.misses }}
                <template v-if="dl2Stats.proxy_cache">
                  · 片头片尾快缓 {{ dl2Stats.proxy_cache.hits }} 命中 / {{ formatBytes(dl2Stats.proxy_cache.used_bytes) }}
                </template>
                <template v-if="dl2Stats.p95_ms !== null"> · p95 {{ dl2Stats.p95_ms }} ms</template>
              </span>
            </div>

            <div>
              <div class="mb-2 text-xs font-medium text-[hsl(var(--foreground))]">
                勾选以下网盘生成 `.strm` 时直接写入自研 `/dl2/` 地址（保存后执行一次 STRM 同步生效）：
              </div>
              <div class="grid gap-2 sm:grid-cols-2">
                <button
                  v-for="opt in DL2_DRIVE_OPTIONS"
                  :key="opt.driveType"
                  type="button"
                  :disabled="!canWrite"
                  class="flex items-start gap-2.5 rounded-lg border p-2.5 text-left transition-colors"
                  :class="
                    form.dl2_strm_drives.includes(opt.driveType)
                      ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10'
                      : 'border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 hover:bg-[hsl(var(--muted))]/60'
                  "
                  @click="toggleDl2StrmDrive(opt.driveType)"
                >
                  <input
                    type="checkbox"
                    class="mt-0.5 h-4 w-4 accent-[hsl(var(--primary))]"
                    :checked="form.dl2_strm_drives.includes(opt.driveType)"
                    :disabled="!canWrite"
                    tabindex="-1"
                  />
                  <div class="min-w-0 flex-1">
                    <div class="flex items-center justify-between gap-1 text-xs font-semibold text-[hsl(var(--foreground))]">
                      <span>{{ opt.label }}</span>
                      <div class="flex items-center gap-1">
                        <span
                          class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                          :class="opt.mode === '302 直连' ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' : 'bg-amber-500/15 text-amber-700 dark:text-amber-300'"
                        >
                          {{ opt.mode }}
                        </span>
                        <code class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">{{ opt.route }}</code>
                      </div>
                    </div>
                    <p class="mt-0.5 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">{{ opt.note }}</p>
                  </div>
                </button>
              </div>
            </div>
          </div>
          <template #footer>
            <div class="flex flex-wrap items-center gap-2">
              <Button size="sm" :disabled="!canWrite || savingDl302" @click="saveDl302">
                <Save class="mr-1 h-4 w-4" />
                {{ savingDl302 ? '保存中...' : '保存自研 302 路由' }}
              </Button>
              <Button variant="outline" size="sm" :disabled="dl2Warming" @click="handleWarmupDl2">
                <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': dl2Warming }" />
                {{ dl2Warming ? '预热中...' : '预热 /dl2 适配器' }}
              </Button>
            </div>
          </template>
        </SettingCard>

        <!-- 播放加速（Nginx 零缓冲直通 + 片头首段 LRU 缓存） -->
        <SettingCard title="播放加速" description="Nginx /dl/ 零缓冲直通 + 长连接复用已启用，并支持本地片头首段 LRU 缓存参数管理" :icon="Zap">
          <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-emerald-500/10 border border-emerald-500/30 px-3 py-2 text-xs text-emerald-600 dark:text-emerald-300">
            <span>Nginx /dl/ 零缓冲直通 + upstream keepalive 32 已激活</span>
            <span v-if="accelStats">
              片头缓存：{{ accelStats.files }} 个文件 / {{ formatBytes(accelStats.total_bytes) }} · 命中率 {{ (accelStats.hit_rate * 100).toFixed(1) }}%
            </span>
          </div>
          <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
            <div class="min-w-0">
              <div class="text-sm font-medium">启用片头首段缓存</div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">缓存每部影片开头片段加速 Emby/Infuse 探测与起播首帧，容量按 LRU 自动淘汰。</p>
            </div>
            <ToggleSwitch v-model="accelForm.head_cache_enabled" :disabled="!canWrite" />
          </div>
          <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div>
              <label class="mb-1.5 block text-xs font-medium">单文件片头大小 (MB, 2-64)</label>
              <Input v-model.number="accelForm.head_cache_mb_per_file" type="number" min="2" max="64" :disabled="!canWrite" />
            </div>
            <div>
              <label class="mb-1.5 block text-xs font-medium">总缓存上限 (MB, 64-8192)</label>
              <Input v-model.number="accelForm.head_cache_max_total_mb" type="number" min="64" max="8192" :disabled="!canWrite" />
            </div>
            <div>
              <label class="mb-1.5 block text-xs font-medium">预读并发分片数 (1-4)</label>
              <Input v-model.number="accelForm.prefetch_chunks" type="number" min="1" max="4" :disabled="!canWrite" />
            </div>
          </div>
          <template #footer>
            <Button size="sm" :disabled="!canWrite || savingAccel" @click="handleSaveAccel">
              <Save class="mr-1 h-4 w-4" />
              {{ savingAccel ? '保存中...' : '保存加速参数' }}
            </Button>
            <Button size="sm" variant="outline" @click="loadAccelStats">刷新统计</Button>
            <Button v-if="canWrite" size="sm" variant="outline" @click="handleClearHeadCache">清空片头缓存</Button>
          </template>
        </SettingCard>
          </div>

          <div class="xl:col-span-5">
        <SettingCard
          title="多账号播放选路与负载均衡"
          description="同一网盘配置多个账号时控制 /dl2/ 播放解析的账号分配、缓存命中优先与自动故障切换（各账号播放权重可在「网盘账号 → 编辑」调整）"
          :icon="Activity"
        >
          <div class="space-y-4">
            <div class="grid gap-2.5 sm:grid-cols-3">
              <button
                v-for="opt in DL2_ROUTE_STRATEGY_OPTIONS"
                :key="opt.value"
                type="button"
                :disabled="!canWrite"
                class="flex flex-col items-start gap-1.5 rounded-xl border p-3 text-left transition-colors cursor-pointer disabled:cursor-not-allowed"
                :class="
                  form.dl2_route_strategy === opt.value
                    ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10 ring-1 ring-[hsl(var(--primary))]/40'
                    : 'border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 hover:bg-[hsl(var(--muted))]/55'
                "
                @click="form.dl2_route_strategy = opt.value"
              >
                <div class="flex w-full items-center justify-between gap-1.5">
                  <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ opt.label }}</span>
                  <span
                    class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                    :class="
                      form.dl2_route_strategy === opt.value
                        ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                        : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                    "
                  >
                    {{ opt.badge }}
                  </span>
                </div>
                <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ opt.desc }}</p>
              </button>
            </div>

            <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
              <div class="min-w-0">
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">lsdir 缓存精准命中优先</div>
                <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  开启后：若同网盘仅部分账号的目录缓存里存在该文件，直接锁定命中账号组选路，避免对无该文件的账号无效探盘；当多个账号目录结构一致（均命中）时，再按上方选路策略分配。
                </p>
              </div>
              <ToggleSwitch v-model="form.dl2_prefer_cached_account" :disabled="!canWrite" />
            </div>

            <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
              <div class="min-w-0">
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">自动均衡（历史兼容开关）</div>
                <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  开启后保留全局多账号自动故障切换与复用语义；单账号故障时将自动无缝切至其余可用候选账号。
                </p>
              </div>
              <ToggleSwitch v-model="form.auto_balance" :disabled="!canWrite" />
            </div>

            <!-- 播放直链访问 Token（可选安全锁 + 开与不开使用说明） -->
            <div class="space-y-2.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 px-3 py-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--foreground))]">
                  <KeyRound class="h-3.5 w-3.5 text-amber-500" />
                  <span>播放直链访问 Token（可选防盗链安全锁）</span>
                </div>
                <span
                  class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                  :class="
                    form.dl2_url_token.trim()
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                      : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                  "
                >
                  {{ form.dl2_url_token.trim() ? '已配置（保存后对 /dl2/ 与 /dl/ 生效）' : '未启用（留空不鉴权）' }}
                </span>
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <div class="relative min-w-[220px] flex-1">
                  <Input
                    v-model="form.dl2_url_token"
                    :type="showDl2UrlToken ? 'text' : 'password'"
                    autocomplete="off"
                    placeholder="留空 = 关闭鉴权；填写 4–128 位字母/数字/-/_/. 即可开启"
                    :disabled="!canWrite"
                    class="pr-9 font-mono text-xs"
                  />
                  <button
                    type="button"
                    class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]"
                    :title="showDl2UrlToken ? '隐藏 Token' : '显示 Token'"
                    @click="showDl2UrlToken = !showDl2UrlToken"
                  >
                    <EyeOff v-if="showDl2UrlToken" class="h-3.5 w-3.5" />
                    <Eye v-else class="h-3.5 w-3.5" />
                  </button>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  :disabled="!canWrite"
                  @click="generateDl2UrlToken"
                >
                  <RefreshCw class="mr-1 h-3.5 w-3.5" />
                  一键生成
                </Button>
                <Button
                  v-if="form.dl2_url_token.trim()"
                  type="button"
                  variant="outline"
                  size="sm"
                  @click="copyDl2UrlToken"
                >
                  <Copy class="mr-1 h-3.5 w-3.5" />
                  复制
                </Button>
                <Button
                  v-if="form.dl2_url_token.trim()"
                  type="button"
                  variant="outline"
                  size="sm"
                  :disabled="!canWrite"
                  @click="form.dl2_url_token = ''"
                >
                  <Trash2 class="mr-1 h-3.5 w-3.5" />
                  清空关闭
                </Button>
              </div>

              <div class="grid gap-2 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))] sm:grid-cols-2">
                <div class="rounded-md border border-[hsl(var(--border))]/70 bg-[hsl(var(--background))]/70 p-2">
                  <div class="mb-0.5 font-medium text-[hsl(var(--foreground))]">不开启（留空，默认）</div>
                  <p>
                    适合仅在<strong>局域网</strong>使用，或外网通过 <strong>Tailscale / WireGuard / 飞牛中继</strong> 等组网回家的个人用户；开箱即用，无需重新生成存量 <code>.strm</code>。
                  </p>
                </div>
                <div class="rounded-md border border-amber-500/30 bg-amber-500/5 p-2">
                  <div class="mb-0.5 font-medium text-[hsl(var(--foreground))]">开启（填写 Token，公网强烈推荐）</div>
                  <p>
                    适合将 <code>/dl2/</code> 通过<strong>公网端口映射 / DDNS / 反代域名</strong>暴露到公网的场景，防止路径猜测或爬虫盗刷网盘流量。Token 会自动写入新生成的 <code>.strm</code>，内/外网播放均全自动无感。
                  </p>
                </div>
              </div>
              <p class="text-[11px] text-amber-700 dark:text-amber-300">
                提示：首次开启、更换或清空 Token 并保存后，请前往「STRM 生成」执行一次<strong>全量同步（无需勾选删孤儿）</strong>，以更新现有 <code>.strm</code> 文件中的 <code>?token=</code> 参数，否则旧 <code>.strm</code> 播放会返回 403。
              </p>
            </div>

            <!-- 实时账号路由健康遥测 -->
            <div v-if="dl2Stats?.routing?.accounts?.length" class="space-y-2">
              <div class="flex items-center justify-between gap-2 text-xs">
                <span class="font-medium text-[hsl(var(--foreground))]">
                  实时账号路由状态（{{ dl2Stats.routing.accounts.length }} 个已启用账号 · 故障切换 {{ dl2Stats.failover_switches ?? 0 }} 次）
                </span>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                  @click="router.push('/drives')"
                >
                  去调整账号权重
                </button>
              </div>
              <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
                <table class="w-full text-left text-xs">
                  <thead class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted))]/50 text-[11px] text-[hsl(var(--muted-foreground))]">
                    <tr>
                      <th class="px-2.5 py-2 font-medium">账号 / 网盘</th>
                      <th class="px-2 py-2 font-medium text-right">权重</th>
                      <th class="px-2 py-2 font-medium text-right">健康分</th>
                      <th class="px-2 py-2 font-medium text-right">选中 / 成功</th>
                      <th class="px-2 py-2 font-medium text-right">均耗时</th>
                      <th class="px-2.5 py-2 font-medium">状态</th>
                    </tr>
                  </thead>
                  <tbody class="divide-y divide-[hsl(var(--border))]">
                    <tr v-for="acc in dl2Stats.routing.accounts" :key="acc.account_id" class="hover:bg-[hsl(var(--muted))]/25">
                      <td class="px-2.5 py-1.5">
                        <div class="flex items-center gap-1.5">
                          <span class="font-medium text-[hsl(var(--foreground))]">{{ acc.account_name || `#${acc.account_id}` }}</span>
                          <code class="rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">{{ acc.drive_key }}</code>
                        </div>
                      </td>
                      <td class="px-2 py-1.5 text-right tabular-nums">
                        <span
                          v-if="acc.weight === 0"
                          class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                        >
                          备胎 (0)
                        </span>
                        <span v-else class="font-medium text-[hsl(var(--foreground))]">{{ acc.weight }}</span>
                      </td>
                      <td class="px-2 py-1.5 text-right tabular-nums">
                        <span
                          class="font-semibold"
                          :class="
                            acc.health_score >= 80
                              ? 'text-emerald-600 dark:text-emerald-400'
                              : acc.health_score >= 50
                                ? 'text-amber-600 dark:text-amber-400'
                                : 'text-red-500'
                          "
                        >
                          {{ acc.health_score }}
                        </span>
                      </td>
                      <td class="px-2 py-1.5 text-right tabular-nums text-[hsl(var(--muted-foreground))]">
                        {{ acc.selected_count }} / {{ acc.success_count }}
                        <span v-if="acc.failover_in_count > 0" class="text-[10px] text-sky-600 dark:text-sky-400">(接管 {{ acc.failover_in_count }})</span>
                      </td>
                      <td class="px-2 py-1.5 text-right tabular-nums text-[hsl(var(--muted-foreground))]">
                        {{ acc.avg_resolve_ms !== null ? `${acc.avg_resolve_ms} ms` : '-' }}
                      </td>
                      <td class="px-2.5 py-1.5">
                        <div class="flex flex-wrap items-center gap-1">
                          <span
                            v-if="acc.in_cooldown"
                            class="rounded bg-red-500/15 px-1.5 py-0.5 text-[10px] font-medium text-red-600 dark:text-red-400"
                            :title="acc.last_error || ''"
                          >
                            冷却 {{ acc.cooldown_remaining_s }}s
                          </span>
                          <span
                            v-if="acc.vip_limited"
                            class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                            :title="acc.last_error || ''"
                          >
                            非会员大文件降权 {{ acc.vip_limited_remaining_s }}s
                          </span>
                          <span
                            v-if="!acc.in_cooldown && !acc.vip_limited"
                            class="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                          >
                            正常
                          </span>
                          <span
                            v-if="acc.error_rate > 0"
                            class="text-[10px] text-amber-600 dark:text-amber-400"
                            :title="acc.last_error || ''"
                          >
                            错误率 {{ Math.round(acc.error_rate * 100) }}%
                          </span>
                        </div>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>
          <template #footer>
            <div class="flex flex-wrap items-center gap-2">
              <Button size="sm" :disabled="!canWrite || savingDl302" @click="saveDl302">
                <Save class="mr-1 h-4 w-4" />
                {{ savingDl302 ? '保存中...' : '保存选路与 302 设置' }}
              </Button>
              <Button size="sm" variant="outline" @click="loadDl2Stats">
                <RefreshCw class="mr-1 h-3.5 w-3.5" />
                刷新路由指标
              </Button>
            </div>
          </template>
        </SettingCard>
          </div>
        </div>

        <!-- 子区 2：夸克转码策略（全宽 12 栅格分栏，一屏直达） -->
        <div v-show="props.mode !== 'policy' || policySubTab === 'quark'" class="space-y-6">
          <SettingCard
            title="夸克播放策略（全场景转码 302 防限速 / TV API）"
            description="按使用场景一键套用，或微调 3 大板块参数；每个选项均附适用场景与优缺点说明"
            :icon="Sparkles"
          >
            <template #actions>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                @click="showQuarkCompareTable = !showQuarkCompareTable"
              >
                <BookOpen class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                <span>{{ showQuarkCompareTable ? '收起完整对比表' : '三模式完整对比表' }}</span>
                <ChevronDown class="h-3.5 w-3.5 transition-transform" :class="showQuarkCompareTable ? 'rotate-180' : ''" />
              </button>
            </template>
            <div class="space-y-4">

              <!-- 3 场景一键预设卡片 -->
              <div class="space-y-1.5">
                <div class="flex items-center gap-1.5 text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                  <Sparkles class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                  <span>一键按场景配置（点击自动填充下方 3 项，保存后生效）</span>
                </div>
                <div class="grid gap-2 sm:grid-cols-3">
                  <button
                    v-for="preset in QUARK_PRESETS"
                    :key="preset.key"
                    type="button"
                    :disabled="!canWrite"
                    class="flex flex-col items-start gap-1 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-2.5 text-left transition hover:border-[hsl(var(--primary)/0.6)] hover:bg-[hsl(var(--primary)/0.06)] cursor-pointer disabled:cursor-not-allowed disabled:opacity-60"
                    @click="applyQuarkPreset(preset.key)"
                  >
                    <div class="flex w-full items-center justify-between gap-1">
                      <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ preset.title }}</span>
                      <span class="rounded-full bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 text-[10px] font-medium text-[hsl(var(--primary))]">
                        {{ preset.badge }}
                      </span>
                    </div>
                    <p class="text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">{{ preset.desc }}</p>
                  </button>
                </div>
              </div>

              <!-- 实时组合体检提示 -->
              <div class="space-y-1.5">
                <div
                  v-for="(diag, idx) in quarkComboDiagnostics"
                  :key="idx"
                  class="flex items-start gap-2 rounded-lg border px-3 py-2 text-[11.5px] leading-relaxed"
                  :class="
                    diag.level === 'warn'
                      ? 'border-amber-500/35 bg-amber-500/10 text-amber-800 dark:text-amber-300'
                      : diag.level === 'info'
                        ? 'border-sky-500/30 bg-sky-500/10 text-sky-800 dark:text-sky-300'
                        : 'border-emerald-500/30 bg-emerald-500/10 text-emerald-800 dark:text-emerald-300'
                  "
                >
                  <AlertTriangle v-if="diag.level === 'warn'" class="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <Info v-else-if="diag.level === 'info'" class="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <CheckCircle2 v-else class="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span>{{ diag.text }}</span>
                </div>
              </div>

              <!-- 折叠三模式优缺点总表 + 并发风控边界 -->
              <div v-if="showQuarkCompareTable" class="overflow-x-auto rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-2.5 text-[11px]">
                <table class="w-full min-w-[540px] border-collapse text-left">
                  <thead>
                    <tr class="border-b border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))]">
                      <th class="py-1.5 pr-2 font-medium">模式</th>
                      <th class="px-2 py-1.5 font-medium">下载额度</th>
                      <th class="px-2 py-1.5 font-medium">NAS 带宽</th>
                      <th class="px-2 py-1.5 font-medium">画质/音轨</th>
                      <th class="pl-2 py-1.5 font-medium">最适合谁</th>
                    </tr>
                  </thead>
                  <tbody class="divide-y divide-[hsl(var(--border)/0.5)]">
                    <tr>
                      <td class="py-1.5 pr-2 font-semibold text-emerald-600 dark:text-emerald-400">全场景转码 302</td>
                      <td class="px-2 py-1.5">几乎零消耗</td>
                      <td class="px-2 py-1.5">零占用（真 302）</td>
                      <td class="px-2 py-1.5">4K/超清转码流（部分原盘音轨精简）</td>
                      <td class="pl-2 py-1.5">日常追剧/综艺/防限速首选</td>
                    </tr>
                    <tr>
                      <td class="py-1.5 pr-2 font-semibold text-sky-600 dark:text-sky-400">仅外网转码 302</td>
                      <td class="px-2 py-1.5">仅内网原画消耗</td>
                      <td class="px-2 py-1.5">外网零占用</td>
                      <td class="px-2 py-1.5">内网原盘无损 / 外网流畅转码</td>
                      <td class="pl-2 py-1.5">家看 4K 原盘 + 外出手机追剧</td>
                    </tr>
                    <tr>
                      <td class="py-1.5 pr-2 font-semibold text-amber-600 dark:text-amber-400">原画下载（传统）</td>
                      <td class="px-2 py-1.5">全额消耗（易限速）</td>
                      <td class="px-2 py-1.5">网页反代占带宽</td>
                      <td class="px-2 py-1.5">100% 原始比特流 / 杜比全景声</td>
                      <td class="pl-2 py-1.5">影音室极致画质 / .iso 原盘</td>
                    </tr>
                  </tbody>
                </table>
                <div class="mt-2 rounded-md bg-[hsl(var(--background)/0.75)] px-2.5 py-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <strong>夸克并发与异地风控边界：</strong>单账号 TV 接口通常适合个人/家庭同宽带使用；若多人多地异地同时播放，夸克官方可能触发并发数或风控校验，推荐搭配「多账号负载均衡」或将降级接口切为「仅网页反代」统一由 NAS 出口转发。
                </div>
              </div>

              <!-- 全宽 12 栅格分栏：左 7 列播放模式与清晰度，右 5 列原画取链与传输策略 -->
              <div class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
                <div class="space-y-4 xl:col-span-7">
              <!-- 板块 1：夸克播放模式三档 -->
              <div class="space-y-2">
                <label class="block text-xs font-semibold text-[hsl(var(--foreground))]">① 夸克播放模式（控制是否走云端转码 302）</label>
                <div class="grid gap-2 sm:grid-cols-3">
                  <button
                    v-for="modeKey in (['all_streaming', 'wan_streaming', 'download'] as const)"
                    :key="modeKey"
                    type="button"
                    :disabled="!canWrite"
                    class="flex flex-col items-start gap-1.5 rounded-xl border p-2.5 text-left transition cursor-pointer disabled:cursor-not-allowed"
                    :class="
                      form.quark_play_mode === modeKey
                        ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                        : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] hover:bg-[hsl(var(--muted)/0.5)]'
                    "
                    @click="
                      form.quark_play_mode = modeKey;
                      form.quark_wan_streaming_enabled = modeKey !== 'download'
                    "
                  >
                    <span class="text-xs font-semibold text-[hsl(var(--foreground))]">
                      {{ QUARK_PLAY_MODE_GUIDES[modeKey].title }}
                    </span>
                    <div class="flex flex-wrap gap-1">
                      <span
                        v-for="tag in QUARK_PLAY_MODE_GUIDES[modeKey].tags"
                        :key="tag.text"
                        class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                        :class="
                          tag.tone === 'emerald'
                            ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                            : tag.tone === 'sky'
                              ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                              : 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                        "
                      >
                        {{ tag.text }}
                      </span>
                    </div>
                  </button>
                </div>
                <!-- 当前选中模式的场景与优缺点卡片 -->
                <div class="rounded-lg border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.3)] p-2.5 text-[11.5px] leading-relaxed space-y-1">
                  <div><strong class="text-[hsl(var(--foreground))]">适用场景：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_PLAY_MODE_GUIDES[form.quark_play_mode].scenario }}</span></div>
                  <div><strong class="text-emerald-600 dark:text-emerald-400">优点：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_PLAY_MODE_GUIDES[form.quark_play_mode].pros }}</span></div>
                  <div><strong class="text-amber-600 dark:text-amber-400">缺点/注意：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_PLAY_MODE_GUIDES[form.quark_play_mode].cons }}</span></div>
                  <div class="text-[11px] text-[hsl(var(--muted-foreground))]">单次播放仍可在 URL 末尾追加 <code>?q=4k|super|high|low|raw</code> 临时强制切换画质。</div>
                </div>
              </div>

              <!-- 转码画质与无转码流兜底策略 -->
              <div
                v-if="form.quark_play_mode !== 'download'"
                class="grid grid-cols-1 gap-3 rounded-lg bg-[hsl(var(--muted))]/40 p-3 sm:grid-cols-3"
              >
                <div v-if="form.quark_play_mode === 'all_streaming'">
                  <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">内网默认清晰度</label>
                  <select
                    v-model="form.quark_lan_default_quality"
                    :disabled="!canWrite"
                    class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                  >
                    <option value="4k">4K 优先（无则降超清）</option>
                    <option value="super">超清 HLS (super)</option>
                    <option value="high">高清 HLS (high)</option>
                    <option value="low">流畅 HLS (low)</option>
                  </select>
                </div>
                <div>
                  <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">外网默认清晰度</label>
                  <select
                    v-model="form.quark_wan_default_quality"
                    :disabled="!canWrite"
                    class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                  >
                    <option value="4k">4K 优先 MP4</option>
                    <option value="super">超清 HLS (super · 推荐)</option>
                    <option value="high">高清 HLS (high)</option>
                    <option value="low">流畅 HLS (low)</option>
                  </select>
                </div>
                <div>
                  <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">无转码流兜底策略</label>
                  <select
                    v-model="form.quark_streaming_fallback"
                    :disabled="!canWrite"
                    class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                  >
                    <option value="fallback_raw">自动降级原画（兼容 .iso/新片）</option>
                    <option value="strict">严格仅转码（零下载额度消耗）</option>
                  </select>
                </div>
              </div>

                </div>
                <!-- 板块 2 & 板块 3：原画下载/降级取链接口 + 原画下载传输策略 -->
                <div class="space-y-3 xl:col-span-5">
                <div class="space-y-2 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.18)] p-3">
                  <label class="block text-xs font-semibold text-[hsl(var(--foreground))]">② 原画下载 / 降级取链接口</label>
                  <div class="mp-tabs flex w-full">
                    <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_download_api === 'auto' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_download_api = 'auto'">自动（TV 优先）</button>
                    <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_download_api === 'tv' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_download_api = 'tv'">仅 TV API</button>
                    <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_download_api === 'web' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_download_api = 'web'">仅网页反代</button>
                  </div>
                  <div class="space-y-1 text-[11px] leading-relaxed">
                    <div><strong class="text-[hsl(var(--foreground))]">适用场景：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_API_GUIDES[form.quark_download_api].scenario }}</span></div>
                    <div><strong class="text-emerald-600 dark:text-emerald-400">优点：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_API_GUIDES[form.quark_download_api].pros }}</span></div>
                    <div><strong class="text-amber-600 dark:text-amber-400">缺点/边界：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_API_GUIDES[form.quark_download_api].cons }}</span></div>
                  </div>
                </div>

                <div class="space-y-2 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.18)] p-3">
                  <span class="block text-xs font-semibold text-[hsl(var(--foreground))]">③ 原画下载传输策略</span>
                  <div class="mp-tabs flex w-full">
                    <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_intranet_transport === 'auto' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_intranet_transport = 'auto'">自动（推荐）</button>
                    <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_intranet_transport === 'proxy' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_intranet_transport = 'proxy'">强制窗口反代</button>
                    <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_intranet_transport === 'redirect' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_intranet_transport = 'redirect'">强制 307 直链</button>
                  </div>
                  <div class="space-y-1 text-[11px] leading-relaxed">
                    <div><strong class="text-[hsl(var(--foreground))]">适用场景：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_TRANSPORT_GUIDES[form.quark_intranet_transport].scenario }}</span></div>
                    <div><strong class="text-emerald-600 dark:text-emerald-400">优点：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_TRANSPORT_GUIDES[form.quark_intranet_transport].pros }}</span></div>
                    <div><strong class="text-amber-600 dark:text-amber-400">缺点/边界：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_TRANSPORT_GUIDES[form.quark_intranet_transport].cons }}</span></div>
                  </div>
                </div>
                </div>
              </div>
            </div>
            <template #footer>
              <Button size="sm" :disabled="!canWrite || savingDl302" @click="saveDl302">
                <Save class="mr-1 h-4 w-4" />
                {{ savingDl302 ? '保存中...' : '保存夸克播放策略' }}
              </Button>
            </template>
          </SettingCard>
        </div>

      </div>

      <!-- ================= CAS 管理 ================= -->
      <div v-show="activeTab === 'cas' || (props.mode === 'policy' && policySubTab === 'cas')" class="w-full space-y-5">
        <div class="rounded-xl border border-emerald-500/30 bg-emerald-500/5 p-4 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-2">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-semibold text-emerald-700 dark:text-emerald-300">
              ⚡ {{ casEngine?.native_enabled !== false ? '自研纯 Python CAS 秒传引擎在线（零 Go 依赖）' : '兼容模式：Go dl302 CAS 引擎' }}
            </span>
            <div v-if="casEngine" class="flex flex-wrap items-center gap-2 text-[11px]">
              <span class="rounded bg-[hsl(var(--background))] px-2 py-0.5 border border-[hsl(var(--border))]">
                哈希缓存：<b>{{ casEngine.hash_cache_entries }}</b> 条
              </span>
              <span class="rounded bg-[hsl(var(--background))] px-2 py-0.5 border border-[hsl(var(--border))]">
                本地 .cas 清单：<b>{{ casEngine.local_cas_files }}</b> 份
              </span>
              <span class="rounded bg-[hsl(var(--background))] px-2 py-0.5 border border-[hsl(var(--border))]">
                支持秒传：<b>{{ casEngine.supported_rapid_drives.length }}</b> 盘
              </span>
            </div>
          </div>
          <div>
            「生成 CAS 数据」复用账号配置中的 <b class="text-[hsl(var(--foreground))]">STRM 扫描路径</b>：通过单遍流式计算 MD5 / SHA1 / SHA256 / 115 pre_sha1 / 天翼 slice_md5（支持 <code class="rounded bg-[hsl(var(--muted))] px-1">fast_compute</code> 复用哈希缓存），向其余启用网盘零流量探测秒传并写入 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 多源清单（供 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/</code> 多源自动故障转移播放）。
          </div>
        </div>

        <!-- CAS settings -->
        <SettingCard title="CAS 设置" description="CAS 秒传数据生成的全局参数" :icon="Database">
          <template #actions>
            <a
              href="/docs#cas-settings"
              target="_blank"
              rel="noopener noreferrer"
              title="查看 CAS 参数说明（新页面打开）"
              class="inline-flex items-center gap-0.5 text-xs text-[hsl(var(--primary))] hover:underline"
            >
              <BookOpen class="h-3 w-3" />
              参数说明
            </a>
          </template>
          <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div>
              <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">CAS 文件生成目录</label>
              <Input v-model="form.cas_root_dir" placeholder="/cas" :disabled="!canWrite" />
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">上传到网盘的统一目录，所有驱动共用。</p>
            </div>
            <div>
              <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">CAS 并发 Worker</label>
              <Input v-model="form.cas_workers" type="number" placeholder="4" :disabled="!canWrite" />
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">并发数（1-32），与复制任务独立，默认 4。</p>
            </div>
            <div>
              <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">CAS 复制下载模式</label>
              <div class="mp-tabs flex w-full">
                <button
                  type="button"
                  class="mp-tab flex-1 justify-center py-1.5 text-xs"
                  :class="form.copy_download_mode === '0' ? 'mp-tab--active' : ''"
                  :disabled="!canWrite"
                  @click="form.copy_download_mode = '0'"
                >
                  流式（边下边传）
                </button>
                <button
                  type="button"
                  class="mp-tab flex-1 justify-center py-1.5 text-xs"
                  :class="form.copy_download_mode === '1' ? 'mp-tab--active' : ''"
                  :disabled="!canWrite"
                  @click="form.copy_download_mode = '1'"
                >
                  下载（先下后传）
                </button>
              </div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">CAS 跨盘复制任务的下载传输方式（0=流式 / 1=先下载再上传）。</p>
            </div>
          </div>
          <div v-if="legacyCasResult" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-3 text-xs space-y-1">
            <div class="font-medium text-[hsl(var(--foreground))]">{{ legacyCasResult.message }}</div>
            <div v-if="legacyCasResult.sample_paths?.length" class="font-mono text-[11px] text-[hsl(var(--muted-foreground))] space-y-0.5 max-h-28 overflow-auto">
              <div v-for="p in legacyCasResult.sample_paths.slice(0, 8)" :key="p" class="truncate">{{ p }}</div>
            </div>
          </div>
          <template #footer>
            <Button size="sm" :disabled="!canWrite || savingCas" @click="saveCas">
              <Save class="mr-1 h-4 w-4" />
              {{ savingCas ? '保存中...' : '保存 CAS 设置' }}
            </Button>
            <Button size="sm" variant="outline" :disabled="!canWrite || legacyCasMigrating" @click="handleLegacyCasMigrate(true)">
              <RefreshCw class="mr-1 h-3.5 w-3.5" :class="legacyCasMigrating ? 'animate-spin' : ''" />
              扫描旧版 CASX
            </Button>
            <Button
              v-if="legacyCasResult && legacyCasResult.unmanaged_count > 0"
              size="sm"
              variant="outline"
              :disabled="!canWrite || legacyCasMigrating"
              @click="handleLegacyCasMigrate(false)"
            >
              <Zap class="mr-1 h-3.5 w-3.5" />
              一键转换旧版 CASX（{{ Math.min(100, legacyCasResult.unmanaged_count) }} 条）
            </Button>
          </template>
        </SettingCard>

        <!-- Driver groups -->
        <div class="space-y-5">
          <div>
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">驱动账号</h3>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              按账号配置 STRM/CAS 扫描路径并触发批量或单作品 CAS 清单生成；日常使用普通 STRM + 302 播放时无需手动生成 CAS。
            </p>
          </div>
          <div v-if="!drivers.length" class="rounded-xl border border-dashed border-[hsl(var(--border))] py-12 text-center text-sm text-[hsl(var(--muted-foreground))]">暂无支持 302 的驱动账号</div>
          <div v-for="driver in drivers.filter(d => d.code !== 'guangya')" :key="driver.code" class="space-y-3">
            <div class="flex flex-wrap items-center gap-2">
              <span class="text-sm font-semibold text-[hsl(var(--foreground))]">{{ driver.drive_name }}</span>
              <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                账号 {{ driver.account_count }} · 启用 {{ driver.enabled_count }} · 默认 {{ driver.default_account_name || '-' }}
              </span>
            </div>
            <div v-if="driver.accounts?.length" class="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
              <div v-for="account in driver.accounts" :key="account.account_id" class="flex flex-col gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-sm transition-shadow hover:shadow-md">
                <!-- header -->
                <div class="flex items-start gap-3">
                  <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[hsl(var(--primary))]/10 text-[hsl(var(--primary))]">
                    <HardDrive class="h-4 w-4" />
                  </div>
                  <div class="min-w-0 flex-1">
                    <div class="flex items-center gap-2">
                      <span class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ account.account_name }}</span>
                      <span v-if="account.is_default" class="shrink-0 rounded-full bg-[hsl(var(--secondary))] px-1.5 py-0 text-[10px] text-[hsl(var(--secondary-foreground))]">默认</span>
                    </div>
                    <div class="truncate text-xs text-[hsl(var(--muted-foreground))]">{{ account.nickname || account.username || '未命名账号' }} · {{ account.drive_name }}</div>
                  </div>
                </div>
                <!-- status pills -->
                <div class="flex flex-wrap gap-1.5">
                  <span class="rounded-full px-2 py-0.5 text-[11px]" :class="account.enabled ? 'bg-green-500/15 text-green-600 dark:text-green-400' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'">
                    {{ account.enabled ? '启用' : '禁用' }}
                  </span>
                  <span class="rounded-full px-2 py-0.5 text-[11px]" :class="account.runtime_status === 'active' ? 'bg-green-500/15 text-green-600 dark:text-green-400' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'">
                    {{ account.runtime_status === 'active' ? '在线' : (account.runtime_status || '未探测') }}
                  </span>
                  <span class="rounded-full px-2 py-0.5 text-[11px]" :class="casStatusClass(currentTask(account)?.status)">
                    {{ casStatusText(currentTask(account)?.status) }}
                  </span>
                  <span
                    v-if="account.supports_302 === false || account.credential_mode === 'tv_only'"
                    class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:text-amber-300"
                  >
                    缺网页 Cookie
                  </span>
                </div>
                <!-- BUG-036: TV-only warning banner -->
                <div
                  v-if="account.supports_302 === false || account.credential_mode === 'tv_only'"
                  class="rounded-xl border border-amber-500/30 bg-amber-500/10 px-2.5 py-2 text-[11px] leading-relaxed text-amber-700 dark:text-amber-300"
                >
                  <div class="flex items-center justify-between gap-2">
                    <span class="font-semibold">TV 扫码模式：不支持 302 直链 / CAS</span>
                    <button
                      type="button"
                      class="shrink-0 font-semibold text-[hsl(var(--primary))] hover:underline cursor-pointer"
                      @click="router.push('/drives')"
                    >
                      去补 Cookie
                    </button>
                  </div>
                  <p class="mt-0.5 text-[10.5px] opacity-90">
                    请前往「网盘账号」重新扫码获取网页 Cookie 或手动粘贴浏览器 Cookie。
                  </p>
                </div>
                <!-- path + summary -->
                <div class="space-y-1 text-xs">
                  <div class="text-[hsl(var(--muted-foreground))]">STRM 扫描路径</div>
                  <code class="block truncate rounded-md bg-[hsl(var(--muted))] px-2 py-1 text-[11px] text-[hsl(var(--foreground))]" :title="accountCasBasePath(account) || '未配置'">
                    {{ accountCasBasePath(account) || '未配置' }}
                  </code>
                  <p class="pt-0.5 leading-relaxed text-[hsl(var(--muted-foreground))]">{{ buildCasSummary(account, currentTask(account)) }}</p>
                </div>
                <!-- progress -->
                <div v-if="canGenerateCas(account) && currentTask(account)" class="space-y-1">
                  <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
                    <div class="h-full rounded-full bg-[hsl(var(--primary))] transition-all" :style="{ width: `${taskPercent(currentTask(account))}%` }" />
                  </div>
                  <div class="flex justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
                    <span>进度 {{ taskProgressText(currentTask(account)) }}</span>
                    <span>{{ formatBytes(currentTask(account)?.done_bytes || 0) }} / {{ formatBytes(currentTask(account)?.total_bytes || 0) }}</span>
                  </div>
                </div>
                <!-- actions -->
                <div class="mt-auto flex flex-wrap items-center gap-1 border-t border-[hsl(var(--border))] pt-3">
                  <Button
                    v-if="canGenerateCas(account)"
                    size="sm"
                    class="h-7 px-2 text-xs"
                    :disabled="!canWrite || Boolean(casSubmitting[account.account_id])"
                    @click="handleGenerateCas(account)"
                  >
                    <Zap class="mr-1 h-3 w-3" />
                    {{ casSubmitting[account.account_id] ? '提交中' : '生成 CAS' }}
                  </Button>
                  <Button
                    v-if="canGenerateCas(account)"
                    variant="outline"
                    size="sm"
                    class="h-7 px-2 text-xs"
                    :disabled="!canWrite || Boolean(casSubmitting[account.account_id])"
                    title="按单作品目录或指定视频文件生成 CAS"
                    @click="openScopedCasDialog(account)"
                  >
                    单作品 CAS
                  </Button>
                  <Button v-if="canPauseTask(currentTask(account))" variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="!canWrite" @click="runTaskAction(account, 'pause')">
                    <Pause class="mr-1 h-3 w-3" />暂停
                  </Button>
                  <Button v-if="canResumeTask(currentTask(account))" variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="!canWrite" @click="runTaskAction(account, 'resume')">
                    <Play class="mr-1 h-3 w-3" />继续
                  </Button>
                  <Button v-if="canCancelTask(currentTask(account))" variant="ghost" size="sm" class="h-7 px-2 text-xs text-red-500 hover:text-red-600" :disabled="!canWrite" @click="runTaskAction(account, 'cancel')">
                    <XCircle class="mr-1 h-3 w-3" />停止
                  </Button>
                  <div class="flex-1" />
                  <Button v-if="canGenerateCas(account)" variant="ghost" size="sm" class="h-7 px-2 text-xs" @click="openTaskDialog(account)">
                    <ListChecks class="mr-1 h-3 w-3" />管理任务
                  </Button>
                  <span v-else-if="account.supports_302 === false || account.credential_mode === 'tv_only'" class="text-[11px] text-amber-600 dark:text-amber-400">
                    需网页 Cookie
                  </span>
                  <span v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">未配置扫描路径</span>
                </div>
              </div>
            </div>
            <div v-else class="rounded-xl border border-dashed border-[hsl(var(--border))] py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">当前驱动下暂无账号</div>
          </div>
        </div>
      </div>

      <!-- ================= 反代设置 ================= -->
      <div v-show="activeTab === 'proxy' || (props.mode === 'policy' && policySubTab === 'proxy')" class="grid w-full grid-cols-1 items-start gap-5 xl:grid-cols-12">
        <div class="xl:col-span-12 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2 text-xs text-[hsl(var(--muted-foreground))]">
          普通 STRM + 302 直链播放无需配置反代目标；仅在使用 Emby/Jellyfin 透明 302 劫持反代（8097 端口）或旧版 CAS 迁移时按需开启。
        </div>
        <div class="xl:col-span-7">
        <!-- 多目标反代列表 -->
        <SettingCard title="反代目标" description="配置多个反代目标，每个系统独立端口和处理方式" :icon="Server">
          <template #actions>
            <a
              href="/docs#proxy-settings"
              target="_blank"
              rel="noopener noreferrer"
              title="查看反代参数说明（新页面打开）"
              class="inline-flex items-center gap-0.5 text-xs text-[hsl(var(--primary))] hover:underline"
            >
              <BookOpen class="h-3 w-3" />
              参数说明
            </a>
          </template>
          <div v-if="proxyTargets.length === 0" class="rounded-lg border border-dashed border-[hsl(var(--border))] py-6 text-center text-sm text-[hsl(var(--muted-foreground))]">
            暂无反代目标，点击下方按钮添加
          </div>
          <div v-for="(target, idx) in proxyTargets" :key="target._key" class="rounded-lg border border-[hsl(var(--border))] p-3 space-y-2">
            <div class="flex items-center justify-between">
              <span class="text-sm font-medium text-[hsl(var(--foreground))]">#{{ idx + 1 }} {{ target.name || '未命名' }}</span>
              <Button variant="ghost" size="sm" class="h-7 w-7 p-0 text-[hsl(var(--destructive))]" :disabled="!canWrite" @click="removeProxyTarget(idx)">
                <Trash2 class="h-4 w-4" />
              </Button>
            </div>
            <div class="grid grid-cols-2 gap-2">
              <div>
                <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">名称</label>
                <Input v-model="target.name" placeholder="如：飞牛影视" :disabled="!canWrite" class="h-8 text-sm" />
              </div>
              <div>
                <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">系统类型</label>
                <select
                  v-model="target.type"
                  :disabled="!canWrite"
                  class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))] disabled:opacity-50"
                >
                  <option v-for="opt in PROXY_TYPE_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">目标地址</label>
                <Input v-model="target.target_url" placeholder="http://192.168.1.100:8096" :disabled="!canWrite" class="h-8 text-sm" />
              </div>
              <div>
                <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">监听端口</label>
                <Input v-model="target.listen_addr" placeholder="5225" :disabled="!canWrite" class="h-8 text-sm" />
              </div>
              <div>
                <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">路径偏移</label>
                <Input v-model="target.path_offset" type="number" placeholder="0" :disabled="!canWrite" class="h-8 text-sm" />
              </div>
              <div class="flex items-end">
                <label class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
                  <input type="checkbox" v-model="target.enabled" :disabled="!canWrite" class="rounded" />
                  启用
                </label>
              </div>
            </div>
          </div>
          <Button variant="outline" size="sm" :disabled="!canWrite" @click="addProxyTarget">
            <Plus class="mr-1 h-4 w-4" />
            添加反代目标
          </Button>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            类型说明：飞牛影视＝响应改写模式，Emby/Jellyfin＝下载接口 302 拦截，通用透传＝纯代理无干预。
          </p>
        </SettingCard>
        </div>

        <div class="xl:col-span-5">
        <!-- 全局配置（内网CIDR等） -->
        <SettingCard title="全局设置" description="所有反代目标共享的全局配置" :icon="Globe">
          <div>
            <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">内网网段 (CIDR)</label>
            <textarea
              v-model="form.intranet_cidrs_text"
              rows="6"
              :disabled="!canWrite"
              placeholder="10.0.0.0/8&#10;172.16.0.0/12&#10;192.168.0.0/16&#10;127.0.0.0/8&#10;::1/128"
              class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 font-mono text-sm text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))] disabled:opacity-50"
            />
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">每行一个网段，命中内网直连绕过代理（所有反代目标共享）。</p>
          </div>
          <template #footer>
            <Button size="sm" :disabled="!canWrite || savingProxy" @click="saveProxy">
              <Save class="mr-1 h-4 w-4" />
              {{ savingProxy ? '保存中...' : '保存反代设置' }}
            </Button>
          </template>
        </SettingCard>
        </div>
      </div>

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
            <Button v-if="strmSubTab !== 'config'" size="sm" variant="outline" @click="selectStrmSubTab('config')">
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

        <!-- STRM 运维三级子页收敛：6 → 3 主分区 + 组内轻量切换 -->
        <div class="flex flex-wrap items-center justify-between gap-2.5">
          <div class="mp-tabs">
            <button
              type="button"
              class="mp-tab text-xs"
              :class="activeStrmGroup === 'sync_group' ? 'mp-tab--active' : ''"
              @click="selectStrmGroup('sync_group')"
            >
              <RefreshCw class="h-3.5 w-3.5" />
              同步与预览
            </button>
            <button
              type="button"
              class="mp-tab text-xs"
              :class="activeStrmGroup === 'health_group' ? 'mp-tab--active' : ''"
              @click="selectStrmGroup('health_group')"
            >
              <ShieldAlert class="h-3.5 w-3.5" />
              巡检与对账
            </button>
            <button
              type="button"
              class="mp-tab text-xs"
              :class="activeStrmGroup === 'config_group' ? 'mp-tab--active' : ''"
              @click="selectStrmGroup('config_group')"
            >
              <FileCode2 class="h-3.5 w-3.5" />
              STRM 开关与配置
              <span
                v-if="!loading && !strmSummary.enabled"
                class="ml-1 rounded-full bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-amber-700 dark:text-amber-300"
              >
                未开启
              </span>
              <span
                v-else-if="prefixAudit?.mismatch"
                class="ml-1 inline-block h-1.5 w-1.5 rounded-full bg-amber-500"
                title="检测到播放地址前缀不一致"
              />
            </button>
          </div>

          <!-- 当前分区内的 2 项精细切换 -->
          <div v-if="activeStrmGroup === 'sync_group'" class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.7)] p-1 text-xs">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-full px-3 py-1 font-medium transition cursor-pointer"
              :class="strmSubTab === 'sync' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="selectStrmSubTab('sync')"
            >
              <RefreshCw class="h-3 w-3" />
              全量 / 增量同步
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-full px-3 py-1 font-medium transition cursor-pointer"
              :class="strmSubTab === 'preview' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="selectStrmSubTab('preview')"
            >
              <FolderOpen class="h-3 w-3" />
              目录预览与缓存对照
            </button>
          </div>

          <div v-else-if="activeStrmGroup === 'health_group'" class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.7)] p-1 text-xs">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-full px-3 py-1 font-medium transition cursor-pointer"
              :class="strmSubTab === 'health' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="selectStrmSubTab('health')"
            >
              <ShieldAlert class="h-3 w-3" />
              死链巡检与自愈
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-full px-3 py-1 font-medium transition cursor-pointer"
              :class="strmSubTab === 'reconcile' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="selectStrmSubTab('reconcile')"
            >
              <GitCompareArrows class="h-3 w-3" />
              三方差集对账
            </button>
          </div>

          <div v-else class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.7)] p-1 text-xs">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-full px-3 py-1 font-medium transition cursor-pointer"
              :class="strmSubTab === 'config' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="selectStrmSubTab('config')"
            >
              <FileCode2 class="h-3 w-3" />
              STRM 生成与设置
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-full px-3 py-1 font-medium transition cursor-pointer"
              :class="strmSubTab === 'migrate' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="selectStrmSubTab('migrate')"
            >
              <Globe class="h-3 w-3" />
              播放地址迁移（换 IP / 域名）
              <span
                v-if="prefixAudit?.mismatch"
                class="rounded-full bg-amber-500/20 px-1.5 text-[10px] font-semibold text-amber-600 dark:text-amber-300"
              >
                待迁移
              </span>
            </button>
          </div>
        </div>

        <!-- 子卡 0：STRM 生成目录预览与缓存刷新对照 -->
        <StrmDirectoryPreviewCard
          v-if="strmSubTab === 'preview'"
          @jump-sync="strmSubTab = 'sync'"
          @jump-config="strmSubTab = 'config'"
        />

        <!-- 子卡 1：播放地址迁移（首屏可见，3 步向导） -->
        <SettingCard
          v-show="strmSubTab === 'migrate'"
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

        <!-- 子卡 2：全量 / 增量同步 -->
        <SettingCard
          v-show="strmSubTab === 'sync'"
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

            <!-- 未完成断点提示横幅 -->
            <div
              v-if="strmCheckpoints.length > 0 && !strmSyncing"
              class="rounded-xl border border-amber-500/35 bg-amber-500/8 p-3 space-y-2"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="font-medium text-amber-700 dark:text-amber-300">
                  检测到 {{ strmCheckpoints.length }} 个网盘存在未完成的扫盘断点（可从暂停/中断处直接继续）
                </div>
              </div>
              <div class="space-y-1.5">
                <div
                  v-for="cp in strmCheckpoints"
                  :key="`${cp.account_id}-${cp.base_path}`"
                  class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5"
                >
                  <div class="min-w-0 flex-1 text-[11px] text-[hsl(var(--foreground))]">
                    <span class="font-semibold">{{ cp.account_name }}</span>
                    <span class="mx-1 text-[hsl(var(--muted-foreground))]">({{ cp.base_path }})</span>
                    <span>已扫 {{ cp.scanned_dirs }} 目录 · 待续扫 {{ cp.pending_dirs }} 目录 · 已缓存 {{ cp.cached_items }} 项</span>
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

            <!-- 扫盘范围、节奏间隔与跨账号并发配置 -->
            <div class="grid gap-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] p-3 sm:grid-cols-3">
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
            <Button size="sm" variant="ghost" @click="strmSubTab = 'preview'">
              <FolderOpen class="mr-1 h-4 w-4" />
              查看目录预览与缓存对照
            </Button>
          </template>
        </SettingCard>

        <!-- 子卡 3：STRM 生成与设置 -->
        <SettingCard v-show="strmSubTab === 'config'" title="STRM 生成与设置" description="自动生成媒体库可播放的 .strm 文件" :icon="FileCode2">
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
            自动：合并所有账号指向 /dl/auto；独立 + 含账号目录：落成 /strm/&lt;账号名&gt;/电影/…；独立 + 扁平目录：直接落成 /strm/电影/…（多账号同名冲突时自动回退账号子目录避免覆盖）。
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

          <template #footer>
            <Button size="sm" :disabled="!canWrite || savingStrm" @click="saveStrm">
              <Save class="mr-1 h-4 w-4" />
              {{ savingStrm ? '保存中...' : '保存 STRM 设置' }}
            </Button>
            <Button variant="outline" size="sm" :disabled="!canWrite || generatingStrm" @click="handleGenerateStrm">
              <FolderOutput class="mr-1 h-4 w-4" />
              {{ generatingStrm ? '生成中...' : '立即生成 STRM' }}
            </Button>
            <Button variant="ghost" size="sm" @click="strmSubTab = 'preview'">
              <FolderOpen class="mr-1 h-4 w-4" />
              预览生成目录与缓存
            </Button>
          </template>
        </SettingCard>

        <!-- 子卡 4：STRM 死链巡检与一键自愈 -->
        <SettingCard v-show="strmSubTab === 'health'" title="STRM 死链巡检与一键自愈" description="【日常快速排查】仅校验本地 .strm 是否为空、URL 无效或网盘缓存已失效，并支持一键重建修复（耗时短）；如需核对网盘 / STRM / Emby 三方漏缺请切右侧「三方对账」" :icon="ShieldAlert">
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

        <!-- 子卡 4b：R2-52 孤儿 STRM 对账与 .trash/ 安全回收 -->
        <SettingCard
          v-show="strmSubTab === 'health'"
          title="孤儿 STRM 对账与安全回收"
          description="比对磁盘 .strm 与当前网盘目录缓存差集，将网盘已删/移走的孤儿文件安全移入 <STRM目录>/.trash/（绝不硬删）；系统每日 04:17 自动执行"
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

        <!-- 子卡 5：v2.9.0 三方差集对账（网盘缓存 ↔ STRM ↔ 外部媒体库） -->
        <ThreeWayReconcileCard v-if="strmSubTab === 'reconcile'" />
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

    <!-- CAS task dialog -->
    <Dl302CasTaskDialog
      :open="taskDialog.open"
      :account-id="taskDialog.accountId"
      :account-name="taskDialog.accountName"
      @close="taskDialog.open = false"
    />

    <!-- cloud139 fast compute confirm -->
    <AlertDialog :open="fastComputeDialog.open" @update:open="(v: boolean) => { if (!v) { fastComputeDialog.open = false; fastComputeDialog.account = null } }">
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>使用快速计算能力？</AlertDialogTitle>
          <AlertDialogDescription>
            启用后会优先通过云端目录列表返回的 SHA256(contentHash) 生成 CAS，显著减少下载 + 本地哈希；拿不到 hash 时会自动回退原流程。
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel @click="fastComputeDialog.open = false; fastComputeDialog.account = null">取消</AlertDialogCancel>
          <Button variant="outline" size="sm" @click="confirmFastCompute(false)">按原方式</Button>
          <Button size="sm" @click="confirmFastCompute(true)">使用快速计算</Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>

    <!-- v2.35.0: 单作品/指定文件 CAS 提交弹窗 -->
    <AlertDialog
      :open="scopedCasDialog.open"
      @update:open="(v: boolean) => { if (!v) { scopedCasDialog.open = false; scopedCasDialog.account = null } }"
    >
      <AlertDialogContent class="max-w-lg">
        <AlertDialogHeader>
          <AlertDialogTitle>单作品 / 指定路径生成 CAS · {{ scopedCasDialog.account?.account_name }}</AlertDialogTitle>
          <AlertDialogDescription>
            支持仅对单部作品目录或指定视频文件快速计算多哈希并写入 .cas 清单，避免扫描整库。路径须位于账号 STRM 扫描路径下（每行一条）。
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div class="space-y-3 py-2 text-xs">
          <div class="space-y-1">
            <label class="font-medium text-[hsl(var(--foreground))]">作品目录路径（dir_paths，可选）</label>
            <textarea
              v-model="scopedCasDialog.dirPathsText"
              rows="2"
              placeholder="例如：/媒体库/电视剧/韩剧/冬季 (2026)"
              class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
            />
          </div>
          <div class="space-y-1">
            <label class="font-medium text-[hsl(var(--foreground))]">指定视频文件路径（file_paths，可选）</label>
            <textarea
              v-model="scopedCasDialog.filePathsText"
              rows="2"
              placeholder="例如：/媒体库/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv"
              class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
            />
          </div>
          <label class="flex items-center gap-2 cursor-pointer select-none">
            <input v-model="scopedCasDialog.fastCompute" type="checkbox" class="rounded border-[hsl(var(--border))]" />
            <span>优先复用本地哈希缓存 / 云端快速哈希（fast_compute）</span>
          </label>
        </div>
        <AlertDialogFooter>
          <AlertDialogCancel @click="scopedCasDialog.open = false; scopedCasDialog.account = null">取消</AlertDialogCancel>
          <Button size="sm" @click="submitScopedCas">提交单作品 CAS 任务</Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </div>
</template>
