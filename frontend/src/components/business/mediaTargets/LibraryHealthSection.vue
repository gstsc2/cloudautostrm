<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  Activity,
  CheckCircle2,
  Download,
  Eye,
  FileVideo,
  Loader2,
  RefreshCw,
  ScanSearch,
  Sparkles,
  TrendingUp,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import {
  downloadLibraryHealthExport,
  fetchLibraryHealthJob,
  fetchLibraryHealthLatest,
  startLibraryHealthScan,
  syncLibraryMediainfo,
  type LibraryHealthCounts,
  type LibraryHealthLatestResult,
  type LibraryMediainfoSyncResult,
} from '@/api/opsCenter'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { formatTime } from '@/lib/monitorOrganize'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatBytes } from '@/lib/capacity'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const scanning = ref(false)
const syncingMediainfo = ref(false)
const previewingMediainfo = ref(false)
const probingMediainfo = ref(false)
const overwriteMediainfo = ref(false)
const exporting = ref(false)
const data = ref<LibraryHealthLatestResult | null>(null)
const scanRoot = ref('/')
const scanRootTouched = ref(false)
const lastMediainfoSync = ref<LibraryMediainfoSyncResult | null>(null)
const activeCategory = ref<keyof LibraryHealthCounts>('duplicate')

const availableRoots = computed<string[]>(() => {
  const raw = data.value?.available_roots
  if (Array.isArray(raw) && raw.length > 0) return raw
  return ['/']
})

function effectiveScanRoot(): string {
  const cleaned = String(scanRoot.value || '').trim()
  return cleaned || '/'
}

let pollTimer: ReturnType<typeof setTimeout> | null = null

function stopPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

onBeforeUnmount(() => stopPoll())

const CATEGORY_META: Array<{ key: keyof LibraryHealthCounts; label: string; desc: string; tone: string }> = [
  { key: 'duplicate', label: '重复文件', desc: '同作品同季集 >=2 或同体积高相似', tone: 'text-rose-600 dark:text-rose-400' },
  { key: 'low_bitrate', label: '低码率', desc: '按分辨率分档（FHD 8/4，SD 3/2 Mbps）', tone: 'text-amber-600 dark:text-amber-400' },
  { key: 'quality_unknown', label: '质量未知', desc: '缺 mediainfo，可点上方「补齐 MediaInfo」同步', tone: 'text-slate-600 dark:text-slate-300' },
  { key: 'no_subtitle', label: '无字幕', desc: '已检 mediainfo 确认无外挂/内嵌字幕', tone: 'text-sky-600 dark:text-sky-400' },
  { key: 'unknown_subtitle', label: '字幕未知', desc: '缺 mediainfo，可点上方「补齐 MediaInfo」同步', tone: 'text-slate-600 dark:text-slate-300' },
  { key: 'no_poster', label: '无封面', desc: '缺 poster/folder/fanart/<名>.jpg', tone: 'text-violet-600 dark:text-violet-400' },
  { key: 'bad_naming', label: '命名不规范', desc: '不符合 SxxExx / .YYYY. 规范', tone: 'text-orange-600 dark:text-orange-400' },
]

async function loadLatest() {
  loading.value = true
  try {
    data.value = await fetchLibraryHealthLatest(8)
    if (!scanRootTouched.value) {
      const latestRoot = String(data.value?.latest?.root || '').trim()
      const candidates = data.value?.available_roots || []
      if (latestRoot && (candidates.length === 0 || candidates.includes(latestRoot))) {
        scanRoot.value = latestRoot
      } else {
        scanRoot.value = '/'
      }
    }
    scanning.value = Boolean(data.value.running)
    if (data.value.running && data.value.job_id) {
      void pollScanJob(data.value.job_id)
    } else if (data.value.running) {
      stopPoll()
      pollTimer = setTimeout(() => void loadLatest(), 3000)
    }
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '加载媒体库健康报告失败'))
  } finally {
    loading.value = false
  }
}

async function pollScanJob(jobId: string) {
  stopPoll()
  try {
    const job = await fetchLibraryHealthJob(jobId)
    if (job.status === 'completed') {
      scanning.value = false
      toast.success('媒体库健康扫描已完成')
      await loadLatest()
      return
    }
    if (job.status === 'failed') {
      scanning.value = false
      toast.error(job.error || '媒体库健康扫描失败')
      return
    }
    pollTimer = setTimeout(() => void pollScanJob(jobId), 2000)
  } catch (e: any) {
    scanning.value = false
    toast.error(e?.message || '查询扫描进度失败')
  }
}

async function handleScanNow() {
  scanning.value = true
  try {
    const res = await startLibraryHealthScan({ root: effectiveScanRoot(), send_notify: false })
    toast.info(`已启动后台只读健康扫描（目录：${effectiveScanRoot()}）`)
    void pollScanJob(res.job_id)
  } catch (e: any) {
    scanning.value = false
    toast.error(extractErrorMessage(e, '启动库健康扫描失败'))
  }
}

async function handleSyncMediainfo(probeMissing = false, dryRun = false) {
  if (syncingMediainfo.value || previewingMediainfo.value || probingMediainfo.value) return
  if (dryRun) previewingMediainfo.value = true
  else if (probeMissing) probingMediainfo.value = true
  else syncingMediainfo.value = true
  try {
    const res = await syncLibraryMediainfo({
      root: effectiveScanRoot(),
      overwrite: overwriteMediainfo.value,
      probe_missing: dryRun ? false : probeMissing,
      max_probe: 15,
      rescan_health: !dryRun,
      dry_run: dryRun,
    })
    lastMediainfoSync.value = res
    if (res.ok) {
      if (dryRun) {
        toast.info(res.message)
      } else {
        toast.success(res.message)
        await loadLatest()
      }
    } else {
      toast.error(res.message || '同步 MediaInfo 失败')
    }
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '同步 MediaInfo 失败')
  } finally {
    syncingMediainfo.value = false
    previewingMediainfo.value = false
    probingMediainfo.value = false
  }
}

function formatPlannedAction(action: string): string {
  if (action === 'create') return '新建'
  if (action === 'merge') return '按字段补全'
  if (action === 'overwrite') return '强制覆盖'
  return action
}

async function handleExportCsv() {
  exporting.value = true
  try {
    const blob = await downloadLibraryHealthExport('csv', effectiveScanRoot())
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `library-health-${new Date().toISOString().slice(0, 10)}.csv`
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
    toast.success('库健康明细 CSV 已导出')
  } catch (e: any) {
    toast.error(e?.message || '导出库健康明细失败')
  } finally {
    exporting.value = false
  }
}

const currentSamples = computed(() => {
  const latest = data.value?.latest
  if (!latest) return []
  return latest.samples?.[activeCategory.value] || []
})

onMounted(() => {
  void loadLatest()
})
</script>

<template>
  <div class="space-y-4">
    <!-- 顶部控制栏 -->
    <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4">
      <div class="space-y-0.5">
        <div class="flex items-center gap-2 text-sm font-semibold">
          <Activity class="h-4 w-4 text-emerald-500" />
          <span>媒体库健康周报（每周一 08:07 自动扫描并通知）</span>
        </div>
        <p class="text-xs text-[hsl(var(--muted-foreground))]">
          只读巡检重复文件、缺集断层、缺 NFO/海报与缺 MediaInfo 等 5 类问题；「预演补齐 / 补齐 MediaInfo」仅补写视频编码时长元数据，不改动原视频。
        </p>
        <div class="text-xs text-[hsl(var(--muted-foreground))]">
          <template v-if="data?.latest">
            最近扫描：{{ formatTime(data.latest.scanned_at) }} · 目录 <code class="font-mono">{{ data.latest.root }}</code>
            · 视频 {{ data.latest.total_videos }} 个 / 作品 {{ data.latest.total_works }} 部
            <template v-if="data.latest.ignored_count"> · 忽略 {{ data.latest.ignored_count }} 个</template>
            <template v-if="data.latest.severe_total !== undefined">
              · <span :class="data.latest.severe_total > 0 ? 'font-medium text-rose-600 dark:text-rose-400' : 'font-medium text-emerald-600 dark:text-emerald-400'">需处理 {{ data.latest.severe_total }} 项</span>
              / 仅提示 {{ data.latest.info_total ?? 0 }} 项
            </template>
            · 耗时 {{ (data.latest.duration_ms / 1000).toFixed(1) }}s（严格只读，不删不改）
          </template>
          <template v-else>
            尚无健康扫描记录，点击右侧「立即扫描」生成首份报告。
          </template>
        </div>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <div
          class="inline-flex items-center gap-1.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 py-1 text-xs"
          title="选择或输入要扫描的网盘/STRM 根目录（默认 / 全量扫描）"
        >
          <span class="shrink-0 text-[hsl(var(--muted-foreground))]">目录</span>
          <input
            v-model="scanRoot"
            list="library-health-root-options"
            type="text"
            placeholder="/"
            class="w-28 bg-transparent font-mono text-xs text-[hsl(var(--foreground))] outline-none sm:w-36"
            :disabled="scanning || syncingMediainfo || previewingMediainfo || probingMediainfo"
            @input="scanRootTouched = true"
          />
          <datalist id="library-health-root-options">
            <option v-for="cand in availableRoots" :key="cand" :value="cand" />
          </datalist>
        </div>
        <Button variant="outline" size="sm" :disabled="loading" @click="loadLatest">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
        <label
          v-if="canWrite"
          class="inline-flex cursor-pointer select-none items-center gap-1.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/35 px-2.5 py-1.5 text-xs text-[hsl(var(--foreground))]"
          title="默认关闭：完整侧车直接跳过，缺码率侧车按字段合并补全；开启后强制用 Emby 最新数据覆写全部已匹配侧车"
        >
          <input
            v-model="overwriteMediainfo"
            type="checkbox"
            class="h-3.5 w-3.5 rounded accent-[hsl(var(--primary))]"
            :disabled="syncingMediainfo || previewingMediainfo || probingMediainfo || scanning"
          />
          <span>强制覆盖</span>
        </label>
        <Button
          variant="outline"
          size="sm"
          :disabled="!canWrite || syncingMediainfo || previewingMediainfo || probingMediainfo || scanning"
          title="只读预演（dry_run）：统计预计新建、按字段补全与覆盖数量，不落盘、不触发 Emby 探测"
          @click="handleSyncMediainfo(false, true)"
        >
          <Loader2 v-if="previewingMediainfo" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Eye v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ previewingMediainfo ? '预演中...' : '预演补齐' }}
        </Button>
        <Button
          variant="outline"
          size="sm"
          :disabled="!canWrite || syncingMediainfo || previewingMediainfo || probingMediainfo || scanning"
          title="从已启用的 Emby 媒体库同步分辨率、码率与内嵌字幕信息并写入 *-mediainfo.json（默认零网盘请求，已有不完整侧车自动按字段补全）"
          @click="handleSyncMediainfo(false, false)"
        >
          <Loader2 v-if="syncingMediainfo" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <FileVideo v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ syncingMediainfo ? '同步中...' : '补齐 MediaInfo' }}
        </Button>
        <Button size="sm" :disabled="!canWrite || scanning || syncingMediainfo || previewingMediainfo || probingMediainfo" @click="handleScanNow">
          <ScanSearch class="mr-1.5 h-3.5 w-3.5" :class="scanning ? 'animate-pulse' : ''" />
          {{ scanning ? '后台扫描中...' : '立即扫描' }}
        </Button>
        <Button variant="outline" size="sm" :disabled="exporting || !data?.has_report" @click="handleExportCsv">
          <Download class="mr-1.5 h-3.5 w-3.5" />
          导出 CSV
        </Button>
      </div>
    </div>

    <!-- MediaInfo 同步结果与按需低频探测引导 -->
    <div
      v-if="lastMediainfoSync"
      class="space-y-2 rounded-xl border px-4 py-2.5 text-xs"
      :class="
        !lastMediainfoSync.ok
          ? 'border-rose-500/35 bg-rose-500/5 text-rose-700 dark:text-rose-300'
          : lastMediainfoSync.dry_run
            ? 'border-sky-500/35 bg-sky-500/5 text-[hsl(var(--foreground))]'
            : 'border-emerald-500/30 bg-emerald-500/5 text-[hsl(var(--foreground))]'
      "
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="space-y-0.5">
          <div class="flex flex-wrap items-center gap-2 font-medium">
            <span
              v-if="lastMediainfoSync.dry_run"
              class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-sky-700 dark:text-sky-300"
            >
              预演模式 · 未落盘
            </span>
            <span>{{ lastMediainfoSync.message }}</span>
          </div>
          <div
            v-if="lastMediainfoSync.ok && lastMediainfoSync.dry_run"
            class="flex flex-wrap items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            <span>预计新建：{{ lastMediainfoSync.would_create ?? 0 }}</span>
            <span>预计按字段补全：{{ lastMediainfoSync.would_merge ?? 0 }}</span>
            <span>预计覆盖：{{ lastMediainfoSync.would_overwrite ?? 0 }}</span>
            <span>跳过完整侧车：{{ lastMediainfoSync.skipped_existing }}</span>
            <span>不完整侧车：{{ lastMediainfoSync.incomplete_existing ?? 0 }}</span>
          </div>
          <div
            v-if="lastMediainfoSync.ok && (lastMediainfoSync.unprobed_in_emby > 0 || (lastMediainfoSync.incomplete_existing ?? 0) > 0)"
            class="text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            有 {{ lastMediainfoSync.unprobed_in_emby }} 项尚未在 Emby 中提取码率/媒体流信息；可点击右侧按 1.5s 间隔让 Emby 低频探测缺失项并自动按字段补全（每次最多 15 项，避免触发网盘限流）。
          </div>
        </div>
        <div class="flex shrink-0 items-center gap-2">
          <Button
            v-if="canWrite && lastMediainfoSync.ok && lastMediainfoSync.dry_run && ((lastMediainfoSync.would_create ?? 0) + (lastMediainfoSync.would_merge ?? 0) + (lastMediainfoSync.would_overwrite ?? 0)) > 0"
            size="sm"
            class="h-7 text-xs"
            :disabled="syncingMediainfo || previewingMediainfo || probingMediainfo"
            @click="handleSyncMediainfo(false, false)"
          >
            <Loader2 v-if="syncingMediainfo" class="mr-1.5 h-3 w-3 animate-spin" />
            <FileVideo v-else class="mr-1.5 h-3 w-3" />
            确认执行写入
          </Button>
          <Button
            v-if="canWrite && lastMediainfoSync.ok && (lastMediainfoSync.unprobed_in_emby > 0 || (lastMediainfoSync.incomplete_existing ?? 0) > 0)"
            size="sm"
            variant="outline"
            class="h-7 text-xs"
            :disabled="probingMediainfo || syncingMediainfo || previewingMediainfo"
            @click="handleSyncMediainfo(true, false)"
          >
            <Loader2 v-if="probingMediainfo" class="mr-1.5 h-3 w-3 animate-spin" />
            <Sparkles v-else class="mr-1.5 h-3 w-3" />
            {{ probingMediainfo ? '低频探测中...' : '让 Emby 低频探测缺失项（限 15 项）' }}
          </Button>
        </div>
      </div>

      <div
        v-if="lastMediainfoSync.ok && lastMediainfoSync.planned_samples && lastMediainfoSync.planned_samples.length > 0"
        class="rounded-lg border border-[hsl(var(--border))]/70 bg-[hsl(var(--card))]/70 p-2.5"
      >
        <div class="mb-1.5 text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
          {{ lastMediainfoSync.dry_run ? '预演拟变更样例' : '本次变更样例' }}（最多展示前 {{ lastMediainfoSync.planned_samples.length }} 条）
        </div>
        <div class="max-h-40 space-y-1 overflow-y-auto font-mono text-[11px]">
          <div
            v-for="(item, idx) in lastMediainfoSync.planned_samples"
            :key="`${item.path}-${idx}`"
            class="flex flex-wrap items-center gap-2"
          >
            <span
              class="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-sans font-medium"
              :class="
                item.action === 'overwrite'
                  ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                  : item.action === 'merge'
                    ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                    : 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
              "
            >
              {{ formatPlannedAction(item.action) }}
            </span>
            <span class="min-w-0 flex-1 truncate text-[hsl(var(--foreground))]">{{ item.path }}</span>
            <span v-if="item.filled_fields?.length" class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">
              补全: {{ item.filled_fields.join(', ') }}
            </span>
          </div>
        </div>
      </div>
    </div>

    <div v-if="loading && !data" class="grid grid-cols-2 gap-3 lg:grid-cols-5">
      <Skeleton v-for="i in 5" :key="i" class="h-24 rounded-xl" />
    </div>

    <template v-else-if="data?.latest">
      <!-- 七类汇总卡（含质量未知与字幕未知分桶） -->
      <div class="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-7">
        <button
          v-for="cat in CATEGORY_META"
          :key="cat.key"
          type="button"
          class="rounded-xl border p-3.5 text-left transition-all"
          :class="
            activeCategory === cat.key
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/8 shadow-xs'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted))]/35'
          "
          @click="activeCategory = cat.key"
        >
          <div class="text-xs font-medium text-[hsl(var(--muted-foreground))]">{{ cat.label }}</div>
          <div
            class="mt-1 text-2xl font-bold tabular-nums"
            :class="(data.latest.counts[cat.key] || 0) > 0 ? cat.tone : 'text-emerald-600 dark:text-emerald-400'"
          >
            {{ data.latest.counts[cat.key] || 0 }}
          </div>
          <div class="mt-1 text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ cat.desc }}</div>
        </button>
      </div>

      <!-- 明细表 -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-3">
        <div class="flex items-center justify-between text-xs">
          <span class="font-semibold">
            {{ CATEGORY_META.find((c) => c.key === activeCategory)?.label }} 明细样本（展示前 {{ currentSamples.length }} 条，完整明细可导出 CSV）
          </span>
        </div>

        <div v-if="!currentSamples.length" class="flex items-center justify-center gap-1.5 py-8 text-xs text-emerald-600 dark:text-emerald-400">
          <CheckCircle2 class="h-4 w-4" />
          当前类别健康良好，无异常项
        </div>
        <div v-else class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
          <table class="w-full text-left text-xs">
            <thead class="bg-[hsl(var(--muted))]/50 text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">路径</th>
                <th class="px-3 py-2 whitespace-nowrap">账号</th>
                <th class="px-3 py-2 whitespace-nowrap">大小</th>
                <th class="px-3 py-2">判据说明</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(item, idx) in currentSamples" :key="`${item.path}-${idx}`" class="border-t border-[hsl(var(--border))]">
                <td class="max-w-[440px] truncate px-3 py-2 font-mono" :title="item.path">{{ item.path }}</td>
                <td class="px-3 py-2 whitespace-nowrap text-[hsl(var(--muted-foreground))]">{{ item.account_name || '—' }}</td>
                <td class="px-3 py-2 whitespace-nowrap font-mono">{{ item.size != null ? formatBytes(item.size) : '—' }}</td>
                <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">
                  <span
                    v-if="item.severity === 'severe'"
                    class="mr-1.5 inline-block rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-300"
                  >需处理</span>
                  <span
                    v-else-if="item.severity === 'info'"
                    class="mr-1.5 inline-block rounded bg-slate-500/15 px-1.5 py-0.5 text-[10px] font-medium text-slate-600 dark:text-slate-300"
                  >仅提示</span>
                  {{ item.detail || item.reason || '—' }}
                  <span v-if="item.estimated" class="ml-1 rounded bg-amber-500/15 px-1 py-0.5 text-[10px] text-amber-600 dark:text-amber-300">粗判</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- 最近 8 周趋势 -->
      <div v-if="data.trend.length" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-3">
        <div class="flex items-center gap-2 text-xs font-semibold">
          <TrendingUp class="h-4 w-4 text-sky-500" />
          <span>最近 {{ data.trend.length }} 次扫描趋势（来自运行日志）</span>
        </div>
        <div class="overflow-x-auto">
          <table class="w-full text-left text-xs">
            <thead class="bg-[hsl(var(--muted))]/50 text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">扫描时间</th>
                <th class="px-3 py-2">触发</th>
                <th class="px-3 py-2">视频 / 作品</th>
                <th class="px-3 py-2">重复</th>
                <th class="px-3 py-2">低码率</th>
                <th class="px-3 py-2">无字幕</th>
                <th class="px-3 py-2">字幕未知</th>
                <th class="px-3 py-2">无封面</th>
                <th class="px-3 py-2">命名不规范</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="pt in data.trend" :key="pt.log_id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-1.5">{{ formatTime(pt.scanned_at) }}</td>
                <td class="px-3 py-1.5 text-[hsl(var(--muted-foreground))]">{{ pt.action === 'weekly' ? '每周自动' : '手动' }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.total_videos }} / {{ pt.total_works }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.duplicate }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.low_bitrate }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.no_subtitle }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.unknown_subtitle ?? 0 }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.no_poster }}</td>
                <td class="px-3 py-1.5 font-mono">{{ pt.counts.bad_naming }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>
  </div>
</template>
