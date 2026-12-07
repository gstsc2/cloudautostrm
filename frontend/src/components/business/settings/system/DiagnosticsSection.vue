<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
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

const outboundDomainEntries = computed(() => {
  const domMap = outboundProbes.value?.domains ?? {}
  return Object.entries(domMap).map(([domain, item]) => ({ domain, ...item }))
})

const outboundSourceEntries = computed(() => {
  const srcMap = outboundProbes.value?.sources ?? {}
  return Object.values(srcMap).sort((a, b) => {
    const aOpen = a.state === 'open' || (a.cooldown_remaining_s || 0) > 0 ? 1 : 0
    const bOpen = b.state === 'open' || (b.cooldown_remaining_s || 0) > 0 ? 1 : 0
    if (bOpen !== aOpen) return bOpen - aOpen
    return (b.total_failures || 0) - (a.total_failures || 0)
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
    toast.success(nextVal ? '诊断模式已开启（DEBUG 日志将镜像写入诊断文件）' : '诊断模式已关闭（日志级别已恢复默认）')
  } catch (err) {
    toast.error(extractErrorMessage(err, '切换诊断模式失败'))
    await loadStatus()
  } finally {
    toggling.value = false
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
      :description="`开启后应用会把日志镜像写入数据目录（logs/diagnostic.log，单文件 ${singleCapLabel}，保留 ${status?.backup_count ?? 3} 个备份，磁盘上界 ${diskCapLabel}），同时将日志级别提升为 DEBUG；DEBUG 明细只写入诊断文件，不刷屏终端。开关状态持久化，进程重启后自动恢复。`"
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
                {{ status?.enabled ? '已开启（正在镜像采集 DEBUG 日志）' : '已关闭' }}
              </span>
              <Badge :variant="status?.enabled ? 'default' : 'outline'" class="text-[10px]">
                {{ status?.current_level || 'INFO' }}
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

        <div class="grid gap-3 text-xs sm:grid-cols-2">
          <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.6)] px-3 py-2">
            <span class="text-[hsl(var(--muted-foreground))]">当前日志级别：</span>
            <code class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[11px] font-semibold text-[hsl(var(--foreground))]">
              {{ status?.current_level || 'INFO' }}
            </code>
            <span class="ml-1.5 text-[hsl(var(--muted-foreground))]">
              （关闭后恢复 {{ status?.restore_level || 'INFO' }}）
            </span>
          </div>
          <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.6)] px-3 py-2 truncate">
            <span class="text-[hsl(var(--muted-foreground))]">落盘目录：</span>
            <code class="font-mono text-[11px] text-[hsl(var(--foreground))]" :title="status?.logs_dir">
              {{ status?.logs_dir || '-' }}
            </code>
          </div>
        </div>

        <div class="flex items-start gap-2 rounded-xl border border-amber-500/30 bg-amber-500/8 px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
          <Info class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
          <span>
            开启 DEBUG 会略微增加磁盘写入，但不会清理历史日志；Docker 部署下开启前的终端输出无法倒推抓取，排查偶发问题时请先开启诊断模式再复现，排查完毕后建议关闭（关闭仅停止采集并降级，已采集的日志仍可下载）。
          </span>
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 2：实时账号/目录写协调锁 -->
    <SettingCard
      title="实时写入协调锁"
      description="实时查看当前正在写入云盘或本地目录的后台任务，排查并发写入冲突时可快速定位占用来源与目录。"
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
                {{ lease.owner || 'unknown' }}
              </Badge>
              <span class="font-medium text-[hsl(var(--foreground))] break-all">
                {{ lease.account_key }}
              </span>
            </div>
            <span class="shrink-0 font-mono text-[11px] text-amber-600 dark:text-amber-400">
              已持有 {{ Math.max(0, Math.round(Number(lease.held_seconds || 0))) }}s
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
        当前无活跃写入锁（追剧转存 / 监控整理 / 手动整理 / 库内重整均空闲）
      </div>
    </SettingCard>

    <!-- 卡片 2.5：P1 后台异步作业与后处理队列 -->
    <SettingCard
      title="后台异步作业与后处理队列"
      description="统一查看全局后台任务池、各模块并发占用与入库后处理流水线（STRM / 字幕 / NFO / 刷库）的实时运行状态。"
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
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">全局运行 / 上限</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ bgJobs?.running_total ?? 0 }} / {{ bgJobs?.max_workers ?? 8 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">全局排队</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ bgJobs?.queued_total ?? 0 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">轻任务短池</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ bgJobs?.ephemeral?.running ?? 0 }} / {{ bgJobs?.ephemeral?.max_workers ?? 4 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">短池累计派发</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ bgJobs?.ephemeral?.submitted_total ?? 0 }}
            </div>
          </div>
        </div>

        <div class="space-y-1.5">
          <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">命名空间队列配额</div>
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
            暂无已注册后台命名空间作业
          </div>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.22)] px-3.5 py-2.5 space-y-1.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-medium text-[hsl(var(--foreground))]">入库后处理流水线（6 阶段自动防抖）</span>
            <Badge
              :variant="postIngest?.running_stage ? 'default' : 'outline'"
              class="text-[10px] font-mono"
            >
              {{ postIngest?.running_stage ? `执行中: ${postIngest.running_stage}` : '空闲' }}
            </Badge>
          </div>
          <div class="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span>待合并批次：<strong class="font-mono text-[hsl(var(--foreground))]">{{ postIngest?.pending_count ?? 0 }}</strong></span>
            <span>防抖合并事件：<strong class="font-mono text-[hsl(var(--foreground))]">{{ postIngest?.merged_events ?? 0 }}</strong></span>
            <span>累计执行：<strong class="font-mono text-[hsl(var(--foreground))]">{{ postIngest?.total_runs ?? 0 }}</strong></span>
            <span>
              失败阶段：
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

    <!-- 卡片 2.6：P2 外部探测与熔断冷却 -->
    <SettingCard
      title="外部探测与熔断冷却"
      description="统一展示外部搜源/TMDB 请求的同参合并去重命中、分域并发限流与各外部源熔断冷却状态。"
      :icon="ShieldAlert"
    >
      <template #actions>
        <Badge
          :variant="openCircuitCount > 0 ? 'destructive' : 'outline'"
          class="text-[10px]"
        >
          {{ openCircuitCount > 0 ? `${openCircuitCount} 源熔断冷却中` : '全部通道正常' }}
        </Badge>
      </template>

      <div class="space-y-3 text-xs">
        <div class="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">同请求去重命中</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ outboundProbes?.single_flight_hits ?? 0 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">熔断快速跳过</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ outboundProbes?.fast_skips_total ?? 0 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">在途探测</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ outboundProbes?.inflight_count ?? 0 }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">探测池上限</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ outboundProbes?.max_workers ?? 8 }}
            </div>
          </div>
        </div>

        <div v-if="outboundDomainEntries.length > 0" class="flex flex-wrap items-center gap-1.5">
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">分域并发：</span>
          <span
            v-for="dom in outboundDomainEntries"
            :key="dom.domain"
            class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--background)/0.65)] px-2.5 py-0.5 font-mono text-[11px] text-[hsl(var(--foreground))]"
          >
            <span>{{ dom.domain }}</span>
            <span class="text-[hsl(var(--muted-foreground))]">{{ dom.active }}/{{ dom.limit }}</span>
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
              <code class="font-mono text-xs font-semibold text-[hsl(var(--foreground))]">
                {{ src.source_key }}
              </code>
              <span
                v-if="src.state === 'open' || Number(src.cooldown_remaining_s || 0) > 0"
                class="rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] font-semibold text-rose-700 dark:text-rose-300"
              >
                熔断冷却中 · 剩余 {{ Math.max(1, Number(src.cooldown_remaining_s || 0)) }}s
              </span>
              <span
                v-else-if="src.state === 'half_open'"
                class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300"
              >
                半开试探中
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
          暂无外部源探测记录（触发搜索、TMDB 查询或分享预览后将实时展示各源状态）
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 2.8：播放与 302 运行时指标（支持双进程 :8001 回环实时聚合） -->
    <SettingCard
      v-if="dl2Playback"
      title="播放与 302 运行时指标"
      description="实时汇总播放进程的直链缓存命中率、短期负缓存、流式反代上游错误与 302 反代劫持计数（双进程模式下自动从 :8001 播放进程回环拉取）。"
      :icon="Stethoscope"
    >
      <template #actions>
        <Badge
          :variant="dl2Playback.source === 'unreachable' ? 'destructive' : 'outline'"
          class="text-[10px] font-mono"
        >
          {{
            dl2Playback.source === 'playback_process'
              ? ':8001 独立播放进程'
              : dl2Playback.source === 'local'
                ? '单进程本地'
                : '播放进程不可达'
          }}
        </Badge>
      </template>

      <div v-if="dl2Playback.source === 'unreachable'" class="rounded-xl border border-rose-500/35 bg-rose-500/8 px-3.5 py-2.5 text-xs text-rose-600 dark:text-rose-400">
        无法连接独立播放进程 :8001 获取运行指标：{{ dl2Playback.error || '回环超时' }}
      </div>
      <div v-else class="grid grid-cols-2 gap-2.5 text-xs sm:grid-cols-4">
        <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">直链缓存 / 命中率</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ dl2Playback.cache_size ?? 0 }} · {{ ((dl2Playback.hit_rate ?? 0) * 100).toFixed(1) }}%
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">负缓存 / 拦 404</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ dl2Playback.negative_cache?.size ?? 0 }} / {{ dl2Playback.negative_cache?.hits ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">总异常 / HEAD 回退</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ dl2Playback.errors_total ?? 0 }} / {{ dl2Playback.proxy_cache?.head_fallbacks ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">反代 302 劫持 / 改写</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ dl2Playback.reverse_proxy?.metrics?.hijack_302_hits ?? 0 }} / {{ dl2Playback.reverse_proxy?.metrics?.playbackinfo_rewrites ?? 0 }}
          </div>
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 2.9：外部边缘网关实时遥测（支持双进程 :8000 / :8001 自动聚合） -->
    <SettingCard
      v-if="edgeGateway"
      title="外部边缘网关运行时遥测"
      description="实时汇总外部边缘节点的直链解析、心跳上报、签名鉴权拦截、防重放缓存与失效通知投递统计。"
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
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">直链解析 / 失败 / 限流</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ edgeGateway.resolves_total ?? 0 }} /
              <span :class="(edgeGateway.resolves_failed ?? 0) > 0 ? 'text-rose-600 dark:text-rose-400' : ''">
                {{ edgeGateway.resolves_failed ?? 0 }}
              </span>
              <span
                v-if="(edgeGateway.rate_limited_total ?? 0) > 0"
                class="text-amber-600 dark:text-amber-400"
              >
                / {{ edgeGateway.rate_limited_total }}
              </span>
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">心跳上报 / 鉴权拦截</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ edgeGateway.heartbeats_total ?? 0 }} /
              <span :class="(edgeGateway.auth_failures ?? 0) > 0 ? 'text-amber-600 dark:text-amber-400' : ''">
                {{ edgeGateway.auth_failures ?? 0 }}
              </span>
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">Webhook 成功 / 失败</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ edgeGateway.webhooks_sent ?? 0 }} /
              <span :class="(edgeGateway.webhooks_failed ?? 0) > 0 ? 'text-rose-600 dark:text-rose-400' : ''">
                {{ edgeGateway.webhooks_failed ?? 0 }}
              </span>
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">防重放缓存 / 活跃配对码</div>
            <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ edgeGateway.nonce_cache_size ?? 0 }} / {{ edgeGateway.active_pair_codes ?? 0 }}
            </div>
          </div>
        </div>
        <div
          v-if="edgeGateway.last_webhook_error"
          class="rounded-xl border border-rose-500/35 bg-rose-500/8 px-3 py-2 text-[11px] text-rose-600 dark:text-rose-400"
        >
          最近 Webhook 失败摘要：{{ edgeGateway.last_webhook_error }}
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 3：一键收集并下载诊断包 -->
    <SettingCard
      title="一键收集并下载诊断包"
      :description="`收集本机诊断日志、系统与运行摘要、近期失败任务/审计记录及已脱敏配置快照，打包为 zip 直接下载；导出不会清理日志，下载中断可直接重下。包内日志来源总量上限 ${bundleCapLabel}。`"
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
            当前暂无落盘日志文件（仍可导出系统信息、失败任务摘要与脱敏配置快照）。
          </div>
        </div>

        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          包内还包含：系统与版本信息（<code class="rounded bg-[hsl(var(--muted))] px-1">system_info.json</code>）、最近失败的追剧/同步/操作/审计摘要（<code class="rounded bg-[hsl(var(--muted))] px-1">recent_failures.json</code>）与已脱敏的配置/账号摘要（<code class="rounded bg-[hsl(var(--muted))] px-1">config_snapshot.json</code>）。所有 Cookie、Token、API Key 与密码均自动脱敏，但诊断日志仍可能包含任务名/文件路径等信息，请仅发给可信排查人员，不要公开传播。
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
