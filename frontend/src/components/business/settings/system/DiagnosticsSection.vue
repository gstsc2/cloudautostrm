<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  Check,
  ClipboardCopy,
  Download,
  FileArchive,
  Info,
  Layers,
  Loader2,
  Lock,
  Network,
  RefreshCw,
  ShieldAlert,
  Stethoscope,
  Trash2,
} from 'lucide-vue-next'
import { SettingCard } from '@/components/ui/setting-card'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import {
  clearDiagnosticLogs,
  downloadDiagnosticBundle,
  fetchDiagnosticStatus,
  updateDiagnosticMode,
  type DiagnosticStatus,
} from '@/api/diagnostics'
import { useToast } from '@/composables/useToast'
import { AUDIT_READ, USER_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatBytes } from '@/lib/capacity'
import {
  copyTroubleshootingSummary,
  recentFailureCount,
} from '@/lib/troubleshootingSnapshot'
import { useAuthStore } from '@/stores/auth'

const { toast } = useToast()
const auth = useAuthStore()
const canReadAudit = computed(() => auth.permissions.includes(AUDIT_READ))
const canWriteUser = computed(() => auth.permissions.includes(USER_WRITE))

const loading = ref(true)
const refreshing = ref(false)
const lastUpdatedAt = ref('')
const toggling = ref(false)
const downloading = ref(false)
const copyingSummary = ref(false)
const copiedSummary = ref(false)
const clearing = ref(false)
const confirmClearOpen = ref(false)
const status = ref<DiagnosticStatus | null>(null)

const singleCapLabel = computed(() =>
  status.value ? formatBytes(status.value.single_file_cap_bytes) : '16 MB',
)
const diskCapLabel = computed(() =>
  status.value ? formatBytes(status.value.disk_cap_bytes) : '64 MB',
)
const bundleCapLabel = computed(() =>
  status.value ? formatBytes(status.value.bundle_logs_cap_bytes) : '128 MB',
)
const activeWrites = computed(() => status.value?.active_writes ?? [])
const bgJobs = computed(() => status.value?.background_jobs ?? null)
const postIngest = computed(() => status.value?.post_ingest ?? null)
const outboundProbes = computed(() => status.value?.outbound_probes ?? null)
const dl2Playback = computed(() => status.value?.dl2_playback ?? null)
const edgeGateway = computed(() => status.value?.edge_gateway ?? null)

const bgNamespaceEntries = computed(() => {
  const nsMap = bgJobs.value?.namespaces ?? {}
  return Object.entries(nsMap)
    .map(([key, item]) => ({ key, ...item }))
    .sort((a, b) => {
      const aActive = (a.running || 0) + (a.queued || 0)
      const bActive = (b.running || 0) + (b.queued || 0)
      if (bActive !== aActive) return bActive - aActive
      return (b.retained || 0) - (a.retained || 0)
    })
})

const OUTBOUND_DOMAIN_LABELS: Record<string, string> = {
  tmdb: 'TMDB 影视资料',
  tmdb_episode_groups: 'TMDB 剧集组分集',
  douban: '豆瓣影视榜单',
  search_provider: '网盘搜源',
  search_health: '搜索源连通检查',
  magnet_rss: '磁力/RSS 订阅',
  share_preview: '分享链接预览',
  license: '授权与规则校验',
  mediainfo_ff_cache: '视频画质云端缓存',
}

const OUTBOUND_SOURCE_LABELS: Record<string, string> = {
  pansou: 'PanSou 搜源',
  cloudsaver: 'CloudSaver 搜源',
  tg_user: 'Telegram 个人号搜源',
  tg_web: 'Telegram 公开频道',
  net: '内置聚合搜源',
  mikan: '蜜柑动漫',
  juying: '聚影搜源',
  re0: 'RE0 搜源',
  torznab: 'Torznab 磁力源',
  magnet_rss: '磁力 RSS',
  tmdb: 'TMDB 影视资料',
  ai_provider: 'AI 识别接口',
  douban_ranking: '豆瓣影视榜单',
  mediainfo_ff_cache: '视频画质云端缓存',
}

const SHARE_DRIVE_LABELS: Record<string, string> = {
  quark: '夸克',
  '115': '115 网盘',
  '123pan': '123 云盘',
  uc: 'UC 网盘',
  aliyun: '阿里云盘',
  baidu: '百度网盘',
  cloud189: '天翼云盘',
  cloud139: '移动云盘',
  xunlei: '迅雷云盘',
  guangya: '光鸭云盘',
}

const POST_INGEST_STAGE_LABELS: Record<string, string> = {
  strm: '生成 STRM',
  strm_sync: '生成 STRM',
  sidecar: '同步字幕与海报',
  subtitle: '同步字幕',
  nfo: '刮削影视资料',
  media_refresh: '刷新媒体库',
  cas: '登记秒传指纹',
  prewarm: '预热播放直链',
  notify: '发送通知',
  mediainfo: '读取画质音轨',
  mediainfo_preprobe: '预读视频画质音轨',
}

function logLevelLabel(level: string | null | undefined): string {
  const lv = String(level || 'INFO').trim().toUpperCase()
  if (lv === 'DEBUG') return '详细排查'
  if (lv === 'INFO') return '常规记录'
  if (lv === 'WARNING' || lv === 'WARN') return '仅警告'
  if (lv === 'ERROR' || lv === 'CRITICAL') return '仅错误'
  return lv
}

function outboundDomainLabel(domain: string): string {
  return OUTBOUND_DOMAIN_LABELS[domain] || domain
}

function outboundSourceLabel(sourceKey: string): string {
  const key = String(sourceKey || '').trim()
  if (OUTBOUND_SOURCE_LABELS[key]) return OUTBOUND_SOURCE_LABELS[key]
  if (key.startsWith('share:')) {
    const drive = key.slice(6).toLowerCase()
    return `分享链接预览 · ${SHARE_DRIVE_LABELS[drive] || drive}`
  }
  if (key.startsWith('mediainfo_ff_cache:')) return '视频画质云端缓存'
  if (key.startsWith('subscription:')) return '订阅源抓取'
  if (key.startsWith('pt_qb:')) return 'PT 订阅站点'
  if (key.startsWith('license_rules:')) return '社区规则包更新检查'
  if (key.startsWith('license')) return '授权状态校验'
  return key
}

function postIngestStageLabel(stage: string | null | undefined): string {
  const s = String(stage || '').trim()
  return POST_INGEST_STAGE_LABELS[s] || s
}

const outboundDomainEntries = computed(() => {
  const domMap = outboundProbes.value?.domains ?? {}
  return Object.entries(domMap).map(([domain, item]) => {
    const obj = item && typeof item === 'object' ? item : { active: 0, limit: 0 }
    return {
      domain,
      label: outboundDomainLabel(domain),
      active: Number((obj as any).active ?? 0),
      limit: Number((obj as any).limit ?? 0),
    }
  })
})

const outboundSourceEntries = computed(() => {
  const srcMap = outboundProbes.value?.sources ?? {}
  return Object.entries(srcMap)
    .filter(([, item]) => item && typeof item === 'object')
    .map(([key, item]) => ({
      ...item,
      source_key: String((item as any).source_key || key),
      total_calls: Number((item as any).total_calls ?? 0),
      total_failures: Number((item as any).total_failures ?? 0),
      fast_skips: Number((item as any).fast_skips ?? 0),
      cooldown_remaining_s: Number((item as any).cooldown_remaining_s ?? 0),
    }))
    .sort((a, b) => {
      const aOpen = a.state === 'open' || a.cooldown_remaining_s > 0 ? 1 : 0
      const bOpen = b.state === 'open' || b.cooldown_remaining_s > 0 ? 1 : 0
      if (bOpen !== aOpen) return bOpen - aOpen
      return b.total_failures - a.total_failures
    })
})

const openCircuitCount = computed(
  () =>
    outboundSourceEntries.value.filter(
      (s) => s.state === 'open' || Number(s.cooldown_remaining_s || 0) > 0,
    ).length,
)

function formatClockNow(): string {
  const d = new Date()
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

async function loadStatus(manual = false) {
  if (!canReadAudit.value) {
    loading.value = false
    return
  }
  if (refreshing.value) return
  refreshing.value = true
  loading.value = true
  const startedAt = Date.now()
  try {
    status.value = await fetchDiagnosticStatus()
    lastUpdatedAt.value = formatClockNow()
    if (manual) {
      const waitMs = Math.max(0, 320 - (Date.now() - startedAt))
      if (waitMs > 0) {
        await new Promise((resolve) => window.setTimeout(resolve, waitMs))
      }
      toast.success(`诊断状态已刷新（${lastUpdatedAt.value}）`)
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '获取诊断状态失败'))
  } finally {
    loading.value = false
    refreshing.value = false
  }
}

async function handleToggle(nextVal: boolean) {
  if (!canWriteUser.value || toggling.value) return
  toggling.value = true
  try {
    status.value = await updateDiagnosticMode(nextVal)
    toast.success(nextVal ? '诊断模式已开启（将开始记录详细排查日志）' : '诊断模式已关闭（已恢复常规日志记录）')
  } catch (err) {
    toast.error(extractErrorMessage(err, '切换诊断模式失败'))
    await loadStatus()
  } finally {
    toggling.value = false
  }
}

async function handleCopyLightweightSummary() {
  if (copyingSummary.value) return
  copyingSummary.value = true
  try {
    const ok = await copyTroubleshootingSummary({
      maxRecent: 20,
      unhandled5xx24h: status.value?.unhandled_5xx_24h,
    })
    if (ok) {
      copiedSummary.value = true
      toast.success('已复制轻量排障摘要（已脱敏，不含账号、令牌或文件名）')
      window.setTimeout(() => {
        copiedSummary.value = false
      }, 1800)
    } else {
      toast.error('复制失败，请检查浏览器剪贴板权限')
    }
  } finally {
    copyingSummary.value = false
  }
}

async function handleDownloadBundle() {
  if (!canWriteUser.value || downloading.value) return
  downloading.value = true
  try {
    const { blob, filename } = await downloadDiagnosticBundle()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 5000)
    toast.success(`诊断包已开始下载：${filename}`)
    await loadStatus()
  } catch (err) {
    toast.error(extractErrorMessage(err, '生成或下载诊断包失败'))
  } finally {
    downloading.value = false
  }
}

async function handleConfirmClear() {
  if (!canWriteUser.value || clearing.value) return
  clearing.value = true
  try {
    const res = await clearDiagnosticLogs()
    status.value = res.status
    confirmClearOpen.value = false
    toast.success(`已清理 ${res.deleted_files} 个诊断日志文件（释放 ${formatBytes(res.freed_bytes)}）`)
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理诊断日志失败'))
  } finally {
    clearing.value = false
  }
}

onMounted(() => {
  void loadStatus()
})
</script>

<template>
  <div class="w-full space-y-4">
    <!-- 卡片 1：诊断模式 -->
    <SettingCard
      title="诊断模式"
      :description="`开启后会把详细运行记录单独存成排查日志文件（单文件上限 ${singleCapLabel}，最多留 ${status?.backup_count ?? 3} 份，总占用不超过 ${diskCapLabel}），不会刷屏控制台；重启后保持当前开关状态。`"
      :icon="Stethoscope"
    >
      <template #actions>
        <div class="flex items-center gap-2">
          <span v-if="lastUpdatedAt" class="hidden text-[11px] font-mono text-[hsl(var(--muted-foreground))] sm:inline">
            更新于 {{ lastUpdatedAt }}
          </span>
          <Button variant="ghost" size="sm" class="h-7 px-2 text-xs cursor-pointer" :disabled="refreshing" @click="loadStatus(true)">
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="refreshing ? 'animate-spin' : ''" />
            {{ refreshing ? '刷新中...' : '刷新全部诊断' }}
          </Button>
        </div>
      </template>

      <div class="space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-4 py-3">
          <div class="flex items-center gap-3">
            <ToggleSwitch
              :model-value="Boolean(status?.enabled)"
              :disabled="!canWriteUser || loading || toggling"
              @update:model-value="handleToggle"
            />
            <div class="flex items-center gap-2">
              <span class="text-sm font-medium text-[hsl(var(--foreground))]">
                {{ status?.enabled ? '已开启（正在记录详细排查日志）' : '已关闭' }}
              </span>
              <Badge :variant="status?.enabled ? 'default' : 'outline'" class="text-[10px]">
                {{ logLevelLabel(status?.current_level) }}
              </Badge>
            </div>
          </div>

          <div class="text-xs text-[hsl(var(--muted-foreground))]">
            已采集体积：
            <strong class="text-[hsl(var(--foreground))]">
              {{ formatBytes(status?.collected_bytes || 0) }}
            </strong>
            （{{ status?.collected_files || 0 }} 个文件，磁盘上界 {{ diskCapLabel }}）
          </div>
        </div>

        <div class="grid gap-3 text-xs sm:grid-cols-3">
          <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.6)] px-3 py-2">
            <span class="text-[hsl(var(--muted-foreground))]">记录详细程度：</span>
            <code class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[11px] font-semibold text-[hsl(var(--foreground))]">
              {{ logLevelLabel(status?.current_level) }}
            </code>
            <span class="ml-1.5 text-[hsl(var(--muted-foreground))]">
              （关闭后恢复{{ logLevelLabel(status?.restore_level) }}）
            </span>
          </div>
          <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.6)] px-3 py-2">
            <span class="text-[hsl(var(--muted-foreground))]">近 24 小时程序异常：</span>
            <code
              class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[11px] font-semibold"
              :class="(status?.unhandled_5xx_24h ?? 0) > 0 ? 'text-rose-600 dark:text-rose-400' : 'text-emerald-600 dark:text-emerald-400'"
            >
              {{ status?.unhandled_5xx_24h ?? 0 }}
            </code>
            <span class="ml-1.5 text-[hsl(var(--muted-foreground))]">（不含临时繁忙）</span>
          </div>
          <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.6)] px-3 py-2 truncate">
            <span class="text-[hsl(var(--muted-foreground))]">日志存放位置：</span>
            <code class="font-mono text-[11px] text-[hsl(var(--foreground))]" :title="status?.logs_dir">
              {{ status?.logs_dir || '-' }}
            </code>
          </div>
        </div>

        <div class="flex items-start gap-2 rounded-xl border border-amber-500/30 bg-amber-500/8 px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
          <Info class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
          <span>
            开启详细排查会略微增加磁盘写入，但不会删除原有日志；排查偶发问题时请先打开开关再重现问题，排查完后建议关闭（关闭后已记录的日志仍可下载）。
          </span>
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 2：正在写入的云盘与目录 -->
    <SettingCard
      title="正在写入的云盘与目录"
      description="查看此刻有哪些任务正在往云盘或本地文件夹写文件，防止多个任务同时改动同一个目录。"
      :icon="Lock"
    >
      <template #actions>
        <Badge :variant="activeWrites.length > 0 ? 'default' : 'outline'" class="text-[10px]">
          {{ activeWrites.length > 0 ? `${activeWrites.length} 项写入中` : '空闲' }}
        </Badge>
      </template>

      <div v-if="activeWrites.length > 0" class="space-y-2">
        <div
          v-for="(lease, idx) in activeWrites"
          :key="`${lease.account_key}-${lease.owner}-${lease.thread_id}-${idx}`"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3.5 py-2.5 text-xs space-y-1.5"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-1.5 min-w-0">
              <Badge variant="default" class="text-[10px] font-mono">
                {{ lease.owner || '未知来源' }}
              </Badge>
              <span class="font-medium text-[hsl(var(--foreground))] break-all">
                {{ lease.account_key }}
              </span>
            </div>
            <span class="shrink-0 font-mono text-[11px] text-amber-600 dark:text-amber-400">
              已占用 {{ Math.max(0, Math.round(Number(lease.held_seconds || 0))) }} 秒
            </span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <code
              v-for="(p, pIdx) in lease.paths"
              :key="`${p}-${pIdx}`"
              class="rounded bg-[hsl(var(--background)/0.8)] border border-[hsl(var(--border)/0.7)] px-1.5 py-0.5 font-mono text-[11px] text-[hsl(var(--muted-foreground))] break-all"
            >
              {{ p }}
            </code>
          </div>
        </div>
      </div>

      <div
        v-else
        class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))]"
      >
        当前没有正在写入的任务（追剧转存、监控整理、手动整理、库内重整都处于空闲状态）
      </div>
    </SettingCard>

    <!-- 卡片 2.5：后台任务与入库收尾 -->
    <SettingCard
      title="后台任务与入库收尾"
      description="查看正在执行和排队中的后台任务，以及影片入库后的自动收尾进度（生成 STRM、字幕、刮削和刷新媒体库）。"
      :icon="Layers"
    >
      <template #actions>
        <Badge :variant="(bgJobs?.active_total ?? 0) > 0 ? 'default' : 'outline'" class="text-[10px]">
          {{
            (bgJobs?.active_total ?? 0) > 0
              ? `运行 ${bgJobs?.running_total ?? 0} · 排队 ${bgJobs?.queued_total ?? 0}`
              : '队列空闲'
          }}
        </Badge>
      </template>

      <div class="space-y-3 text-xs">
        <div class="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">正在执行 / 上限</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ bgJobs?.running_total ?? 0 }} / {{ bgJobs?.max_workers ?? 8 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">等待排队</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ bgJobs?.queued_total ?? 0 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">轻量快速任务</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ bgJobs?.ephemeral?.running ?? 0 }} / {{ bgJobs?.ephemeral?.max_workers ?? 4 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">轻量任务累计执行</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ bgJobs?.ephemeral?.submitted_total ?? 0 }}
            </div>
          </div>
        </div>

        <div class="space-y-1.5">
          <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">各功能后台任务状态</div>
          <div v-if="bgNamespaceEntries.length > 0" class="flex flex-wrap gap-1.5">
            <span
              v-for="ns in bgNamespaceEntries"
              :key="ns.key"
              class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px]"
              :class="
                ns.running > 0 || ns.queued > 0
                  ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                  : 'border-[hsl(var(--border)/0.8)] bg-[hsl(var(--background)/0.65)] text-[hsl(var(--muted-foreground))]'
              "
            >
              <span class="font-medium text-[hsl(var(--foreground))]">{{ ns.label || ns.key }}</span>
              <span class="font-mono">
                运行 {{ ns.running }} · 排队 {{ ns.queued }} · 上限 {{ ns.max_concurrency }}
              </span>
            </span>
          </div>
          <div
            v-else
            class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.2)] px-3 py-2 text-[hsl(var(--muted-foreground))]"
          >
            当前暂无运行或排队中的后台任务
          </div>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.22)] px-3.5 py-2.5 space-y-1.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-medium text-[hsl(var(--foreground))]">入库后自动收尾（自动合并重复刷库与通知）</span>
            <Badge
              :variant="postIngest?.running_stage ? 'default' : 'outline'"
              class="text-[10px] font-mono"
            >
              {{ postIngest?.running_stage ? `执行中：${postIngestStageLabel(postIngest.running_stage)}` : '空闲' }}
            </Badge>
          </div>
          <div class="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span>等待合并的任务：<strong class="font-mono text-[hsl(var(--foreground))]">{{ postIngest?.pending_count ?? 0 }}</strong></span>
            <span>已自动合并次数：<strong class="font-mono text-[hsl(var(--foreground))]">{{ postIngest?.merged_events ?? 0 }}</strong></span>
            <span>累计执行：<strong class="font-mono text-[hsl(var(--foreground))]">{{ postIngest?.total_runs ?? 0 }}</strong></span>
            <span>
              失败步骤：
              <strong
                class="font-mono"
                :class="(postIngest?.failed_stages ?? 0) > 0 ? 'text-rose-600 dark:text-rose-400' : 'text-[hsl(var(--foreground))]'"
              >
                {{ postIngest?.failed_stages ?? 0 }}
              </strong>
            </span>
          </div>
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 2.6：外部接口连接与暂避状态 -->
    <SettingCard
      title="外部接口连接与暂避状态"
      description="查看搜片网站、TMDB 资料和分享链接预览的连通情况；某个来源连续出错时会自动避让一小段时间，避免反复卡顿。"
      :icon="ShieldAlert"
    >
      <template #actions>
        <Badge
          :variant="openCircuitCount > 0 ? 'destructive' : 'outline'"
          class="text-[10px]"
        >
          {{ openCircuitCount > 0 ? `${openCircuitCount} 个来源暂时避让中` : '全部通道正常' }}
        </Badge>
      </template>

      <div class="space-y-3 text-xs">
        <div class="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">重复请求已合并</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ outboundProbes?.single_flight_hits ?? 0 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">故障暂避跳过</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ outboundProbes?.fast_skips_total ?? 0 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">正在请求中</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ outboundProbes?.inflight_count ?? 0 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">同时请求上限</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ outboundProbes?.max_workers ?? 8 }}
            </div>
          </div>
        </div>

        <div v-if="outboundDomainEntries.length > 0" class="flex flex-wrap items-center gap-1.5">
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">各通道占用：</span>
          <span
            v-for="dom in outboundDomainEntries"
            :key="dom.domain"
            class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--background)/0.65)] px-2.5 py-0.5 text-[11px] text-[hsl(var(--foreground))]"
          >
            <span>{{ dom.label }}</span>
            <span class="font-mono text-[hsl(var(--muted-foreground))]">{{ dom.active }}/{{ dom.limit }}</span>
          </span>
        </div>

        <div v-if="outboundSourceEntries.length > 0" class="space-y-1.5">
          <div
            v-for="src in outboundSourceEntries"
            :key="src.source_key"
            class="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2"
            :class="
              src.state === 'open' || Number(src.cooldown_remaining_s || 0) > 0
                ? 'border-rose-500/35 bg-rose-500/8'
                : src.state === 'half_open'
                  ? 'border-amber-500/35 bg-amber-500/8'
                  : 'border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)]'
            "
          >
            <div class="flex flex-wrap items-center gap-2 min-w-0">
              <span
                class="h-2 w-2 shrink-0 rounded-full"
                :class="
                  src.state === 'open' || Number(src.cooldown_remaining_s || 0) > 0
                    ? 'bg-rose-500'
                    : src.state === 'half_open'
                      ? 'bg-amber-500'
                      : 'bg-emerald-500'
                "
              />
              <span class="text-xs font-semibold text-[hsl(var(--foreground))]">
                {{ outboundSourceLabel(src.source_key) }}
              </span>
              <span
                v-if="src.state === 'open' || Number(src.cooldown_remaining_s || 0) > 0"
                class="rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300"
              >
                暂时避让中 · 剩余 {{ Math.max(1, Number(src.cooldown_remaining_s || 0)) }} 秒
              </span>
              <span
                v-else-if="src.state === 'half_open'"
                class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300"
              >
                恢复试探中
              </span>
              <span
                v-else
                class="rounded-full bg-emerald-500/12 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
              >
                正常
              </span>
              <span v-if="src.cooldown_reason || src.last_error" class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">
                {{ src.cooldown_reason || src.last_error }}
              </span>
            </div>
            <div class="shrink-0 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
              调用 {{ src.total_calls }} · 失败 {{ src.total_failures }} · 跳过 {{ src.fast_skips }}
            </div>
          </div>
        </div>
        <div
          v-else
          class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2.5 text-[hsl(var(--muted-foreground))]"
        >
          暂无外部请求记录（触发搜片、TMDB 查询或分享预览后会在这里显示各来源状态）
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 2.8：播放加速与直链状态 -->
    <SettingCard
      v-if="dl2Playback"
      title="播放加速与直链状态"
      description="查看视频播放时的直链缓存命中、失败拦截、异常回退与媒体库加速情况。"
      :icon="Stethoscope"
    >
      <template #actions>
        <Badge
          :variant="dl2Playback.source === 'unreachable' ? 'destructive' : 'outline'"
          class="text-[10px] font-mono"
        >
          {{
            dl2Playback.source === 'go_dataplane' || dl2Playback.source === 'playback_process'
              ? '高速播放引擎'
              : dl2Playback.source === 'local'
                ? '内置引擎运行中'
                : dl2Playback.source === 'absent'
                  ? '核心未安装'
                  : '播放引擎暂不可达'
          }}
        </Badge>
      </template>

      <div v-if="dl2Playback.source === 'unreachable'" class="rounded-xl border border-rose-500/35 bg-rose-500/8 px-3.5 py-2.5 text-xs text-rose-600 dark:text-rose-400">
        暂时连不上高速播放引擎：{{ dl2Playback.error || '本机连接超时' }}
      </div>
      <div v-else class="grid grid-cols-2 gap-2.5 text-xs sm:grid-cols-4">
        <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">直链缓存 / 命中率</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ dl2Playback.cache_size ?? 0 }} · {{ ((dl2Playback.hit_rate ?? 0) * 100).toFixed(1) }}%
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">短期失败缓存 / 拦截次数</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ dl2Playback.negative_cache?.size ?? 0 }} / {{ dl2Playback.negative_cache?.hits ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">播放异常 / 自动回退次数</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ dl2Playback.errors_total ?? 0 }} / {{ dl2Playback.proxy_cache?.head_fallbacks ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">媒体库直链加速 / 地址改写</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ dl2Playback.reverse_proxy?.metrics?.hijack_302_hits ?? 0 }} / {{ dl2Playback.reverse_proxy?.metrics?.playbackinfo_rewrites ?? 0 }}
          </div>
        </div>
      </div>
      <div
        v-if="dl2Playback.source !== 'unreachable' && dl2Playback.dataplane && Object.keys(dl2Playback.dataplane).length > 0"
        class="mt-2.5 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-xl border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--muted)/0.18)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]"
      >
        <span>播放响应中位耗时：<strong class="font-mono text-[hsl(var(--foreground))]">{{ Number(dl2Playback.dataplane.p50_ms ?? 0).toFixed(2) }} ms</strong></span>
        <span>累计请求：<strong class="font-mono text-[hsl(var(--foreground))]">{{ dl2Playback.dataplane.total_requests ?? 0 }}</strong></span>
        <span v-if="dl2Playback.dataplane.rss_bytes">内存占用：<strong class="font-mono text-[hsl(var(--foreground))]">{{ (Number(dl2Playback.dataplane.rss_bytes) / 1048576).toFixed(1) }} MB</strong></span>
        <span v-if="dl2Playback.dataplane.goroutines">引擎并发连接：<strong class="font-mono text-[hsl(var(--foreground))]">{{ dl2Playback.dataplane.goroutines }}</strong></span>
      </div>
    </SettingCard>

    <!-- 卡片 2.9：外置播放节点状态 -->
    <SettingCard
      v-if="edgeGateway"
      title="外置播放节点状态"
      description="查看外置播放节点的直链获取、在线汇报、安全校验和缓存刷新通知情况。"
      :icon="Network"
    >
      <template #actions>
        <Badge
          :variant="(edgeGateway.webhooks_failed ?? 0) > 0 || (edgeGateway.auth_failures ?? 0) > 0 ? 'destructive' : 'outline'"
          class="text-[10px] font-mono"
        >
          {{
            (edgeGateway.resolves_total ?? 0) + (edgeGateway.heartbeats_total ?? 0) + (edgeGateway.webhooks_sent ?? 0) > 0
              ? '已接入流量'
              : '待接入'
          }}
        </Badge>
      </template>

      <div class="space-y-2.5 text-xs">
        <div class="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">获取直链 / 失败 / 限流</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ edgeGateway.resolves_total ?? 0 }} /
              <span :class="(edgeGateway.resolves_failed ?? 0) > 0 ? 'text-rose-600 dark:text-rose-400' : ''">
                {{ edgeGateway.resolves_failed ?? 0 }}
              </span>
              <span :class="(edgeGateway.rate_limited_total ?? 0) > 0 ? 'text-amber-600 dark:text-amber-400' : ''">
                / {{ edgeGateway.rate_limited_total ?? 0 }}
              </span>
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">在线汇报 / 安全拦截</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ edgeGateway.heartbeats_total ?? 0 }} /
              <span :class="(edgeGateway.auth_failures ?? 0) > 0 ? 'text-amber-600 dark:text-amber-400' : ''">
                {{ edgeGateway.auth_failures ?? 0 }}
              </span>
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">缓存失效通知（成功 / 失败）</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ edgeGateway.webhooks_sent ?? 0 }} /
              <span :class="(edgeGateway.webhooks_failed ?? 0) > 0 ? 'text-rose-600 dark:text-rose-400' : ''">
                {{ edgeGateway.webhooks_failed ?? 0 }}
              </span>
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">安全校验记录 / 待配对码</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ edgeGateway.nonce_cache_size ?? 0 }} / {{ edgeGateway.active_pair_codes ?? 0 }}
            </div>
          </div>
        </div>
        <div
          v-if="edgeGateway.last_webhook_error"
          class="rounded-xl border border-rose-500/35 bg-rose-500/8 px-3 py-2 text-[11px] text-rose-600 dark:text-rose-400"
        >
          最近一次缓存通知失败：{{ edgeGateway.last_webhook_error }}
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 3：一键收集并下载诊断包 -->
    <SettingCard
      title="一键收集并下载诊断包"
      :description="`把排查日志、系统信息、近期失败记录和已隐藏密码的配置打包成 zip 下载；导出不会删日志，包内日志总量上限 ${bundleCapLabel}。`"
      :icon="FileArchive"
    >
      <div class="space-y-4">
        <ol class="list-decimal space-y-1 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
          <li>打开上方「诊断模式」开关；</li>
          <li>复现遇到的问题（等待问题出现即可）；</li>
          <li>点击下方按钮，保存下载到的 <code class="rounded bg-[hsl(var(--muted))] px-1">.zip</code> 诊断包用于排查或反馈。</li>
        </ol>

        <div class="flex flex-wrap items-center gap-2.5">
          <Button
            type="button"
            size="sm"
            :disabled="!canWriteUser || downloading"
            @click="handleDownloadBundle"
          >
            <Loader2 v-if="downloading" class="mr-1.5 h-4 w-4 animate-spin" />
            <Download v-else class="mr-1.5 h-4 w-4" />
            {{ downloading ? '正在打包下载...' : '一键收集并下载诊断包' }}
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            :disabled="copyingSummary"
            @click="handleCopyLightweightSummary"
          >
            <Check v-if="copiedSummary" class="mr-1.5 h-4 w-4 text-emerald-500" />
            <ClipboardCopy v-else class="mr-1.5 h-4 w-4" />
            {{ copiedSummary ? '已复制脱敏摘要' : '一键复制轻量排障摘要' }}
            <span
              v-if="recentFailureCount > 0"
              class="ml-1.5 rounded-full bg-rose-500/15 px-1.5 py-0.2 font-mono text-[10px] font-semibold text-rose-600 dark:text-rose-400"
            >
              {{ recentFailureCount }}
            </span>
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            class="text-rose-600 hover:bg-rose-500/10 hover:text-rose-600 dark:text-rose-400"
            :disabled="!canWriteUser || clearing || !(status?.collected_files)"
            @click="confirmClearOpen = true"
          >
            <Loader2 v-if="clearing" class="mr-1.5 h-4 w-4 animate-spin" />
            <Trash2 v-else class="mr-1.5 h-4 w-4" />
            清理日志
          </Button>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-3 space-y-1.5 text-xs">
          <div class="font-medium text-[hsl(var(--foreground))]">将包含的日志来源</div>
          <div v-if="status?.log_sources?.length" class="space-y-1 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
            <div v-for="src in status.log_sources" :key="src.rel_path" class="flex items-center justify-between gap-2">
              <span class="truncate">{{ src.rel_path }}</span>
              <span class="shrink-0">[{{ formatBytes(src.size_bytes) }}]</span>
            </div>
          </div>
          <div v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
            目前还没有保存下来的日志文件（仍可导出系统信息、近期失败记录和已隐藏密码的配置）。
          </div>
        </div>

        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          包内还包含：系统版本信息（<code class="rounded bg-[hsl(var(--muted))] px-1">system_info.json</code>）、近期失败记录（<code class="rounded bg-[hsl(var(--muted))] px-1">recent_failures.json</code>）与已隐藏密码的配置摘要（<code class="rounded bg-[hsl(var(--muted))] px-1">config_snapshot.json</code>）。所有网盘登录信息、密钥和密码都会自动隐藏，但日志里仍可能包含任务名和文件路径，请只发给信任的排查人员，不要公开发布。
        </p>
      </div>
    </SettingCard>

    <AlertDialog :open="confirmClearOpen" @update:open="(v: boolean) => { confirmClearOpen = v }">
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>确认清理已采集的诊断日志？</AlertDialogTitle>
          <AlertDialogDescription>
            将删除 <code class="font-mono">{{ status?.logs_dir }}</code> 下的 {{ status?.collected_files || 0 }} 个诊断日志文件（共 {{ formatBytes(status?.collected_bytes || 0) }}）。若当前仍开启诊断模式，清理后会自动新建空白日志继续采集。
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel :disabled="clearing">取消</AlertDialogCancel>
          <AlertDialogAction
            class="bg-rose-600 text-white hover:bg-rose-700"
            :disabled="clearing"
            @click.prevent="handleConfirmClear"
          >
            {{ clearing ? '清理中...' : '确认清理' }}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </div>
</template>
