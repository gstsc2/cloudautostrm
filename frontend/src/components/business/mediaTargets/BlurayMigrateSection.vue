<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  Disc3,
  FolderInput,
  Loader2,
  Pause,
  ScanSearch,
  ShieldCheck,
  X,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { fetchDriveAccounts } from '@/api/extensions'
import {
  executeBlurayMigrate,
  fetchBlurayMigrateJob,
  pauseBlurayMigrateJob,
  scanBlurayDiscs,
  type BlurayMigrateJob,
  type BlurayScanResult,
} from '@/api/libraryGovernance'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { DRIVE_ACCOUNT_READ, TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatBytes } from '@/lib/capacity'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canReadDriveAccounts = computed(() => auth.permissions.includes(DRIVE_ACCOUNT_READ))

interface SimpleAccount {
  id: number
  name: string
  drive_type: string
  enabled: boolean
}

const DEFAULT_VIDEO_KEYWORDS = 'Remux,BDRemux,BluRay,Blu-Ray,UHD,蓝光原盘,4K原盘,原盘'
const TARGET_PRESETS = ['/媒体库/蓝光原盘', '/video/蓝光原盘', '/Emby/蓝光原盘', '/影视/蓝光原盘', '/蓝光原盘']

const accounts = ref<SimpleAccount[]>([])
const scanning = ref(false)
const submitting = ref(false)
const pausing = ref(false)
const confirmOpen = ref(false)

const form = reactive({
  account_id: null as number | null,
  source_root: '/',
  target_dir: '/媒体库/蓝光原盘',
  include_bdmv: true,
  include_iso: true,
  include_remux_video: true,
  min_iso_size_mb: 1024,
  min_video_size_gb: 20,
  video_keywords: DEFAULT_VIDEO_KEYWORDS,
  move_matching_sidecars: true,
  sync_strm: true,
})

const scanResult = ref<BlurayScanResult | null>(null)
const selectedKeys = ref<Set<string>>(new Set())
const activeJob = ref<BlurayMigrateJob | null>(null)

let pollTimer: ReturnType<typeof setTimeout> | null = null
let pollInFlight = false
let pollAbort: AbortController | null = null
let pollAttempts = 0
let disposed = false

function stopPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
  if (pollAbort) {
    pollAbort.abort()
    pollAbort = null
  }
  pollAttempts = 0
}

function handleConfirmKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && confirmOpen.value && !submitting.value) {
    e.preventDefault()
    confirmOpen.value = false
  }
}

onMounted(() => {
  window.addEventListener('keydown', handleConfirmKeydown)
})

onBeforeUnmount(() => {
  disposed = true
  window.removeEventListener('keydown', handleConfirmKeydown)
  stopPoll()
})

async function loadAccounts() {
  if (!canReadDriveAccounts.value) return
  try {
    const res = await fetchDriveAccounts()
    const list = Array.isArray(res) ? res : (res as any)?.items || []
    accounts.value = list
      .filter((a: any) => a && a.enabled)
      .map((a: any) => ({
        id: Number(a.id),
        name: String(a.name || `账号-${a.id}`),
        drive_type: String(a.drive_type || ''),
        enabled: Boolean(a.enabled),
      }))
  } catch {
    // 忽略静默异常
  }
}

async function loadLatestJob() {
  try {
    const res = await fetchBlurayMigrateJob('latest')
    if (disposed) return
    activeJob.value = res.job || null
    if (activeJob.value && !activeJob.value.finished) {
      pollAttempts = 0
      schedulePoll(activeJob.value.job_id)
    }
  } catch {
    // 忽略无历史任务
  }
}

function schedulePoll(jobId: string) {
  if (disposed) return
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
  pollTimer = setTimeout(() => void pollJobOnce(jobId), 1500)
}

async function pollJobOnce(jobId: string) {
  if (disposed || pollInFlight) return
  if (pollAttempts >= 1800) {
    stopPoll()
    toast.info('蓝光归集任务执行较久，已暂停自动轮询，稍后刷新页面可查看最新进度')
    return
  }
  pollAttempts += 1
  pollInFlight = true
  const controller = new AbortController()
  pollAbort = controller
  try {
    const res = await fetchBlurayMigrateJob(jobId, controller.signal)
    if (disposed) return
    if (res.job) {
      activeJob.value = res.job
      if (res.job.finished) {
        stopPoll()
        if (res.job.status === 'completed') toast.success(res.job.message || '蓝光原盘归集完成')
        else if (res.job.status === 'paused') toast.info(res.job.message || '蓝光原盘归集已安全暂停')
        else toast.info(res.job.message || '蓝光原盘归集结束（部分失败）')
        if (scanResult.value) void handleScan(true)
        return
      }
      schedulePoll(jobId)
    }
  } catch (e: any) {
    if (disposed || controller.signal.aborted || e?.code === 'ERR_CANCELED') return
    stopPoll()
  } finally {
    if (pollAbort === controller) pollAbort = null
    pollInFlight = false
  }
}

async function handleScan(silent = false) {
  if (scanning.value) return
  if (!form.include_bdmv && !form.include_iso && !form.include_remux_video) {
    toast.error('请至少勾选一种蓝光原盘类型（BDMV 文件夹、.iso 镜像 或 4K/蓝光封装电影）')
    return
  }
  scanning.value = true
  try {
    const res = await scanBlurayDiscs({
      account_id: form.account_id,
      source_root: form.source_root.trim() || '/',
      target_dir: form.target_dir.trim() || '/媒体库/蓝光原盘',
      include_bdmv: form.include_bdmv,
      include_iso: form.include_iso,
      include_remux_video: form.include_remux_video,
      min_iso_size_mb: Math.max(50, Number(form.min_iso_size_mb) || 1024),
      min_video_size_gb: Math.max(1, Math.min(500, Number(form.min_video_size_gb) || 20)),
      video_keywords: form.video_keywords.trim(),
      move_matching_sidecars: form.move_matching_sidecars,
      limit: 300,
    })
    scanResult.value = res
    // 默认仅勾选支持移动且无目标冲突的原盘（单文件分离至已有作品目录仍可按需勾选）
    selectedKeys.value = new Set(res.items.filter((it) => it.supports_move && !it.conflict).map((it) => it.item_key))
    if (!silent) toast.success(res.message)
  } catch (e) {
    toast.error(extractErrorMessage(e, '扫描蓝光原盘失败'))
  } finally {
    scanning.value = false
  }
}

function toggleItem(key: string, disabled: boolean) {
  if (disabled) return
  const next = new Set(selectedKeys.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  selectedKeys.value = next
}

function selectAllMovable() {
  if (!scanResult.value) return
  selectedKeys.value = new Set(scanResult.value.items.filter((it) => it.supports_move && !it.conflict).map((it) => it.item_key))
}

function clearSelection() {
  selectedKeys.value = new Set()
}

const selectedItems = computed(() => {
  const res = scanResult.value
  if (!res) return []
  return res.items.filter((it) => selectedKeys.value.has(it.item_key) && it.supports_move)
})

const selectedTotalBytes = computed(() => selectedItems.value.reduce((acc, it) => acc + Number(it.size_bytes || 0), 0))
const isJobRunning = computed(() => Boolean(activeJob.value && !activeJob.value.finished))

async function handleConfirmExecute() {
  if (!canWrite.value || submitting.value || selectedItems.value.length === 0) return
  submitting.value = true
  try {
    const res = await executeBlurayMigrate({
      target_dir: scanResult.value?.target_dir || form.target_dir.trim() || '/媒体库/蓝光原盘',
      items: selectedItems.value.map((it) => ({
        account_id: it.account_id,
        source_path: it.source_path,
        source_fid: it.source_fid,
        move_unit: it.move_unit,
        dest_parent_dir: it.dest_parent_dir,
        size_bytes: it.size_bytes,
      })),
      conflict_policy: 'skip',
      sync_strm: form.sync_strm,
      move_matching_sidecars: form.move_matching_sidecars,
    })
    confirmOpen.value = false
    activeJob.value = res.job
    toast.success(res.message || '已启动蓝光原盘一键归集任务')
    schedulePoll(res.job_id)
  } catch (e) {
    toast.error(extractErrorMessage(e, '启动蓝光原盘归集失败'))
  } finally {
    submitting.value = false
  }
}

async function handlePause() {
  if (!activeJob.value || pausing.value) return
  pausing.value = true
  try {
    const res = await pauseBlurayMigrateJob(activeJob.value.job_id)
    activeJob.value = res.job
    toast.info(res.message || '已发送安全暂停信号')
  } catch (e) {
    toast.error(extractErrorMessage(e, '暂停蓝光归集任务失败'))
  } finally {
    pausing.value = false
  }
}

onMounted(() => {
  void loadAccounts()
  void loadLatestJob()
})
</script>

<template>
  <div class="space-y-4">
    <!-- 顶部扫描配置主卡 -->
    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 sm:p-5 space-y-4">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div class="space-y-1">
          <div class="flex items-center gap-2">
            <Disc3 class="h-4.5 w-4.5 text-sky-600 dark:text-sky-400" />
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">蓝光原盘（BDMV / .iso / 封装电影 .mkv·.mp4）自动识别与一键归集</h3>
          </div>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            自动识别混放在普通电影目录中的 BDMV 原盘、.iso 镜像与 4K/蓝光封装电影（仅限电影，自动排除剧集）；多版本目录仅分离原盘版本并保留原作品文件夹名，不动同目录 1080P/普通 4K，并同步更新 .strm 与局部刷新 Emby
          </p>
        </div>
        <Button size="sm" :disabled="scanning || isJobRunning" @click="handleScan(false)">
          <Loader2 v-if="scanning" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <ScanSearch v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ scanning ? '扫描原盘中...' : '扫描蓝光原盘' }}
        </Button>
      </div>

      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4 text-xs">
        <div class="space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">网盘账号范围</label>
          <select
            v-model="form.account_id"
            class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option :value="null">全部已启用网盘账号</option>
            <option v-for="a in accounts" :key="a.id" :value="a.id">{{ a.name }}（{{ a.drive_type }}）</option>
          </select>
        </div>

        <div class="space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">源扫描目录（如 /媒体库/电影）</label>
          <Input v-model="form.source_root" placeholder="/" class="h-9 text-xs" />
        </div>

        <div class="space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">目标蓝光原盘目录</label>
          <Input v-model="form.target_dir" placeholder="/媒体库/蓝光原盘" class="h-9 text-xs" />
        </div>

        <div class="space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">ISO 最小体积阈值（MB）</label>
          <Input v-model.number="form.min_iso_size_mb" type="number" min="50" max="102400" class="h-9 text-xs" />
        </div>
      </div>

      <!-- 目标目录快捷预设 + 选项 -->
      <div class="flex flex-wrap items-center gap-2 text-[11px]">
        <span class="text-[hsl(var(--muted-foreground))]">快捷目标目录：</span>
        <button
          v-for="preset in TARGET_PRESETS"
          :key="preset"
          type="button"
          class="rounded-full border border-[hsl(var(--border))] px-2.5 py-0.5 transition hover:border-sky-500/60 hover:text-sky-600 dark:hover:text-sky-400 cursor-pointer"
          :class="form.target_dir === preset ? 'border-sky-500 bg-sky-500/12 font-medium text-sky-700 dark:text-sky-300' : 'text-[hsl(var(--muted-foreground))]'"
          @click="form.target_dir = preset"
        >
          {{ preset }}
        </button>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.6)] pt-3 text-xs">
        <div class="flex flex-wrap items-center gap-4">
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="form.include_bdmv" type="checkbox" class="rounded" />
            <span>识别 BDMV 文件夹原盘</span>
          </label>
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="form.include_iso" type="checkbox" class="rounded" />
            <span>识别 .iso 蓝光镜像</span>
          </label>
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="form.include_remux_video" type="checkbox" class="rounded" />
            <span>识别 4K/蓝光封装电影（.mkv / .mp4，仅电影）</span>
          </label>
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="form.move_matching_sidecars" type="checkbox" class="rounded" />
            <span>分离单文件时顺带移走专属外挂字幕 / .nfo（保留共享海报）</span>
          </label>
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="form.sync_strm" type="checkbox" class="rounded" />
            <span>迁移后自动同步更新 .strm 与局部刷新 Emby</span>
          </label>
        </div>
        <span class="inline-flex items-center gap-1 text-[11px] text-[hsl(var(--muted-foreground))]">
          <ShieldCheck class="h-3.5 w-3.5 text-sky-500" />
          原生支持 115 / 123 / 夸克 / UC / 阿里 / 天翼云端原子移动
        </span>
      </div>

      <!-- 封装版 4K/蓝光电影（.mkv/.mp4）自定义过滤规则 -->
      <div
        v-if="form.include_remux_video"
        class="grid grid-cols-1 gap-3 sm:grid-cols-12 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.2)] p-3 text-xs"
      >
        <div class="sm:col-span-8 space-y-1">
          <div class="flex items-center justify-between gap-2">
            <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
              封装电影匹配关键词（逗号分隔，留空则纯按最小体积匹配电影）
            </label>
            <button
              type="button"
              class="text-[11px] text-sky-600 dark:text-sky-400 hover:underline cursor-pointer"
              @click="form.video_keywords = DEFAULT_VIDEO_KEYWORDS"
            >
              恢复默认
            </button>
          </div>
          <Input
            v-model="form.video_keywords"
            placeholder="Remux,BDRemux,BluRay,Blu-Ray,UHD,蓝光原盘,4K原盘,原盘"
            class="h-8 text-xs font-mono"
          />
        </div>
        <div class="sm:col-span-4 space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
            封装电影最小体积阈值（GB）
          </label>
          <Input v-model.number="form.min_video_size_gb" type="number" min="1" max="500" class="h-8 text-xs" />
        </div>
      </div>
    </div>

    <!-- 后台任务实时进度 -->
    <div
      v-if="activeJob"
      class="rounded-2xl border p-4 space-y-2.5 text-xs"
      :class="
        activeJob.finished
          ? activeJob.failed > 0
            ? 'border-amber-500/40 bg-amber-500/[0.06]'
            : 'border-emerald-500/40 bg-emerald-500/[0.06]'
          : 'border-sky-500/40 bg-sky-500/[0.06]'
      "
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2 font-semibold">
          <Loader2 v-if="!activeJob.finished" class="h-4 w-4 animate-spin text-sky-500" />
          <CheckCircle2 v-else-if="activeJob.failed === 0" class="h-4 w-4 text-emerald-500" />
          <AlertTriangle v-else class="h-4 w-4 text-amber-500" />
          <span>{{ activeJob.message }}</span>
        </div>
        <div class="flex items-center gap-2">
          <span class="font-mono tabular-nums">{{ activeJob.percent }}%</span>
          <Button
            v-if="!activeJob.finished && canWrite"
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-xs"
            :disabled="pausing"
            @click="handlePause"
          >
            <Pause class="mr-1 h-3 w-3" />
            安全暂停
          </Button>
        </div>
      </div>
      <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
        <div
          class="h-full rounded-full transition-all duration-300"
          :class="activeJob.finished ? (activeJob.failed > 0 ? 'bg-amber-500' : 'bg-emerald-500') : 'bg-sky-500'"
          :style="{ width: `${Math.max(4, Math.min(100, activeJob.percent || 0))}%` }"
        />
      </div>
      <div v-if="activeJob.errors?.length" class="rounded-xl bg-rose-500/10 p-2.5 text-[11px] text-rose-700 dark:text-rose-300 space-y-0.5">
        <div v-for="(err, i) in activeJob.errors.slice(0, 5)" :key="i">• {{ err }}</div>
      </div>
    </div>

    <!-- 扫描结果汇总与操作条 -->
    <template v-if="scanResult">
      <div class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-4 py-3 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <span class="rounded-full bg-sky-500/12 px-2.5 py-1 font-semibold text-sky-700 dark:text-sky-300 tabular-nums">
            发现蓝光原盘 {{ scanResult.total_found }} 部
          </span>
          <span class="rounded-full bg-[hsl(var(--muted))] px-2.5 py-1 tabular-nums">
            BDMV {{ scanResult.bdmv_count }} · ISO {{ scanResult.iso_count }} · 封装电影 {{ scanResult.remux_video_count ?? 0 }}
          </span>
          <span class="rounded-full bg-[hsl(var(--muted))] px-2.5 py-1 tabular-nums">
            总计 {{ formatBytes(scanResult.total_bytes) }}
          </span>
          <span v-if="scanResult.skipped_already_in_target > 0" class="rounded-full bg-emerald-500/12 px-2.5 py-1 text-emerald-700 dark:text-emerald-300 tabular-nums">
            已在蓝光目录跳过 {{ scanResult.skipped_already_in_target }}
          </span>
        </div>

        <div v-if="scanResult.items.length" class="flex flex-wrap items-center gap-2">
          <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" @click="selectAllMovable">全选可迁移</Button>
          <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" @click="clearSelection">取消全选</Button>
          <Button
            v-if="canWrite"
            size="sm"
            class="h-7 px-3 text-xs"
            :disabled="isJobRunning || selectedItems.length === 0"
            @click="confirmOpen = true"
          >
            <FolderInput class="mr-1 h-3.5 w-3.5" />
            一键迁移已选 {{ selectedItems.length }} 部（{{ formatBytes(selectedTotalBytes) }}）
          </Button>
        </div>
      </div>

      <div
        v-if="!scanResult.items.length"
        class="rounded-2xl border border-dashed border-[hsl(var(--border))] py-12 text-center text-xs text-[hsl(var(--muted-foreground))]"
      >
        当前范围内未发现混放在普通目录的蓝光原盘（已位于 {{ scanResult.target_dir }} 下的原盘已自动忽略）。
      </div>

      <!-- 候选蓝光原盘列表 -->
      <div v-else class="space-y-2.5">
        <div
          v-for="it in scanResult.items"
          :key="it.item_key"
          class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5 space-y-2"
          :class="!it.supports_move || it.conflict ? 'opacity-75' : ''"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <label class="flex items-center gap-2 cursor-pointer min-w-0">
              <input
                type="checkbox"
                class="rounded"
                :disabled="!it.supports_move"
                :checked="selectedKeys.has(it.item_key)"
                @change="toggleItem(it.item_key, !it.supports_move)"
              />
              <span class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">{{ it.title }}</span>
              <span class="shrink-0 rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] text-[hsl(var(--muted-foreground))]">
                {{ it.account_name }}
              </span>
              <span
                class="shrink-0 rounded-full px-2 py-0.5 text-[10.5px] font-medium"
                :class="
                  it.kind === 'bdmv_dir'
                    ? 'bg-violet-500/15 text-violet-700 dark:text-violet-300'
                    : it.kind === 'remux_file' || it.kind === 'remux_dir'
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                      : 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                "
              >
                {{ it.kind_label }}
              </span>
            </label>
            <div class="flex items-center gap-2 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
              <span v-if="it.file_count > 1">{{ it.file_count }} 个文件</span>
              <span class="font-semibold text-[hsl(var(--foreground))]">{{ formatBytes(it.size_bytes) }}</span>
            </div>
          </div>

          <div class="flex flex-col gap-1 rounded-xl bg-[hsl(var(--muted)/0.25)] px-3 py-2 font-mono text-[11px]">
            <div class="truncate text-[hsl(var(--muted-foreground))]" :title="it.source_path">源：{{ it.source_path }}</div>
            <div class="flex items-center gap-1.5 text-sky-700 dark:text-sky-300">
              <ArrowRight class="h-3 w-3 shrink-0" />
              <span class="truncate" :title="it.dest_path">目标：{{ it.dest_path }}</span>
            </div>
          </div>

          <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
            <span class="text-[hsl(var(--muted-foreground))]">{{ it.move_unit_label }}</span>
            <span v-if="!it.supports_move" class="text-amber-600 dark:text-amber-400">
              当前网盘（{{ it.drive_type }}）暂不支持云端移动，仅预览
            </span>
            <span v-else-if="it.conflict" class="text-amber-600 dark:text-amber-400">
              {{ it.conflict_note }}
            </span>
          </div>
        </div>
      </div>
    </template>

    <!-- 居中毛玻璃二次确认弹窗 -->
    <Teleport to="body">
      <div
        v-if="confirmOpen"
        class="modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5"
        role="dialog"
        aria-modal="true"
        aria-label="确认一键迁移蓝光原盘"
        @click.self="confirmOpen = false"
      >
        <div class="modal-surface flex max-h-[85dvh] w-full max-w-lg flex-col overflow-hidden rounded-[24px] sm:rounded-[28px] border border-[hsl(var(--border))] shadow-2xl">
          <div class="modal-header flex items-center justify-between gap-3 px-5 py-4">
            <div class="flex items-center gap-2.5">
              <div class="flex h-9 w-9 items-center justify-center rounded-2xl bg-sky-500/12 text-sky-600 dark:text-sky-400">
                <FolderInput class="h-4.5 w-4.5" />
              </div>
              <div>
                <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">确认迁移蓝光原盘至目标目录</h3>
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">仅云端原子移动（零删除），目标重名自动跳过</p>
              </div>
            </div>
            <button
              type="button"
              class="rounded-full p-1.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] cursor-pointer"
              @click="confirmOpen = false"
            >
              <X class="h-4 w-4" />
            </button>
          </div>
          <div class="px-5 py-4 space-y-3 text-xs">
            <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3.5 space-y-1.5">
              <div>待迁移原盘数量：<strong class="text-sky-600 dark:text-sky-400">{{ selectedItems.length }}</strong> 部</div>
              <div>总计体积：<strong>{{ formatBytes(selectedTotalBytes) }}</strong>（云端秒级移动，不消耗本地流量）</div>
              <div>目标蓝光目录：<code class="font-mono">{{ scanResult?.target_dir || form.target_dir }}</code></div>
              <div>
                多版本伴随字幕：
                <strong>{{ form.move_matching_sidecars ? '顺带移走同前缀外挂字幕/伴随（保留通用海报与 NFO）' : '仅移动视频本身' }}</strong>
              </div>
              <div>
                本地 STRM 联动：
                <strong>{{ form.sync_strm ? '自动同步迁移 .strm 并局部刷新 Emby' : '暂不联动更新 .strm' }}</strong>
              </div>
            </div>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))] leading-relaxed">
              BDMV 原盘与独占作品目录将整文件夹原子移动；多版本混放电影目录仅分离所选原盘视频（及可选同前缀外挂字幕）到目标同名作品文件夹，绝不触碰原目录的 1080P/普通 4K 版本。移动完成后实时校验落盘并同步更新本地缓存。
            </p>
          </div>
          <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5">
            <Button size="sm" variant="outline" @click="confirmOpen = false">取消</Button>
            <Button size="sm" :disabled="submitting" @click="handleConfirmExecute">
              <Loader2 v-if="submitting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <FolderInput v-else class="mr-1.5 h-3.5 w-3.5" />
              {{ submitting ? '提交中...' : '确认迁移至蓝光原盘目录' }}
            </Button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
