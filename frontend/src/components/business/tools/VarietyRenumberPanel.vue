<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { CheckCircle2, ListOrdered, Loader2, Play, RefreshCw, Search, TriangleAlert } from 'lucide-vue-next'

import {
  cancelRenumberJob,
  fetchRenumberJob,
  fetchRenumberState,
  submitRenumberVarietyJob,
} from '@/api/monitorOrganize'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useLongJob } from '@/composables/useLongJob'
import { useToast } from '@/composables/useToast'
import { DRIVE_ACCOUNT_READ, TASK_WRITE } from '@/constants/permissions'
import { useDriveAccountsQuery } from '@/hooks/queries/extensions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { hasPermission } from '@/lib/permission'
import { useAuthStore } from '@/stores/auth'
import type {
  RenumberJobStatus,
  RenumberResult,
  RenumberResultItem,
  RenumberStrategy,
  VarietyExtraPolicy,
} from '@/types/monitorOrganize'

const auth = useAuthStore()
const canWrite = computed(() => hasPermission(TASK_WRITE, auth.permissions))
const { toast } = useToast()
const { data: accountsData } = useDriveAccountsQuery(() => hasPermission(DRIVE_ACCOUNT_READ, auth.permissions))
const accounts = computed(() => (accountsData.value || []).filter((a) => a.enabled))

const form = reactive({
  account_name: '',
  root: '/媒体库',
  strategy: 'date_seq' as RenumberStrategy,
  extra_policy: 'same_season' as VarietyExtraPolicy,
  extra_keywords_text: '',
  title_override: '',
  season_override: '' as string | number,
  max_depth: 5,
  stop_after: 0,
})

function parseKeywordsInput(raw: string): string[] | null {
  const items = String(raw || '')
    .replace(/，/g, ',')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)
  return items.length > 0 ? items : null
}

const EXTRA_POLICY_LABELS: Record<VarietyExtraPolicy, string> = {
  same_season: '同季保留（按策略分配集号/槽位）',
  season00: '独立归入 Season 00（特别篇 S00E...）',
  exclude: '排除跳过（保留原位置不改名）',
}

const STRATEGY_INFO: Record<
  RenumberStrategy,
  { title: string; summary: string; example: string; note: string }
> = {
  date_seq: {
    title: '按发布时间顺序独立编集（date_seq · 推荐原始综艺散文件）',
    summary: '原生兼容未带 SxxExx 的「2026-10-10 第1期上 / 先导片 / 加更 / 还有加更 / 超前彩蛋」原始散文件，按发布日期 → 期号 → 上/下 → 版本顺序编为独立集号，绝不折叠多版本。',
    example: '2026-10-01 先导片上 → 作品.S04E01.2026-10-01.先导片.上.mp4 · 2026-10-10 第1期上/下/加更/还有加更 → S04E03 / E04 / E05 / E06',
    note: '自动从目录名提取作品名与 Season 季号，也可在下方手动指定作品名/季号；重复运行幂等。',
  },
  slot: {
    title: 'Emby 槽位编号（slot · 乱序补发零漂移）',
    summary: '按「期号 × 100 + 档位偏移」生成固定 4 位集号（支持原始日期/期号散文件），乱序补发下集/加更/还有加更不漂移。',
    example: '先导片上/下 → S04E0001/0010 · 第1期上/下 → S04E0101/0110 · 加更 → S04E0140 · 还有加更 → S04E0145 · 超前彩蛋 → S04E0158',
    note: '普通电视剧（无期号/分段/版本词）会自动跳过保持原样；重复运行幂等跳过。',
  },
  sequential: {
    title: '历史连续编号（sequential · S01E01..E0N）',
    summary: '将同目录同季的所有版本按「期号 → 日期 → 上/下 → 版本」依次顺延编为 S01E01、E02、E03…，兼容老库习惯。',
    example: '第1期上/下/加更 → S01E01 / S01E02 / S01E03',
    note: '支持已有 SxxExx 及原始综艺散文件；重复运行保持幂等。',
  },
}

const currentStrategyInfo = computed(() => STRATEGY_INFO[form.strategy])

const STAGE_LABELS: Record<string, string> = {
  init: '初始化',
  scan: '扫描目录',
  rename: '执行重命名',
  done: '已完成',
}

function stageText(st: string) {
  return STAGE_LABELS[String(st || '').toLowerCase()] || st || '运行中'
}

const result = ref<RenumberResult | null>(null)
const liveStats = reactive({
  dirs_scanned: 0,
  files_seen: 0,
  changed: 0,
  skipped: 0,
  failed: 0,
  recent_items: [] as RenumberResultItem[],
})
const confirmApplyOpen = ref(false)
const remoteRunning = ref(false)
let statePollTimer: ReturnType<typeof setInterval> | null = null
let statePollInFlight = false
let statePollAbort: AbortController | null = null
let componentDisposed = false

async function pollRenumberAdapter(jobId: string) {
  const j: RenumberJobStatus = await fetchRenumberJob(jobId)
  liveStats.dirs_scanned = j.dirs_scanned || 0
  liveStats.files_seen = j.files_seen || 0
  liveStats.changed = j.changed || 0
  liveStats.skipped = j.skipped || 0
  liveStats.failed = j.failed || 0
  if (Array.isArray(j.recent_items) && j.recent_items.length > 0) {
    liveStats.recent_items = j.recent_items
  }
  return {
    finished: Boolean(j.finished),
    status: j.status,
    stage: j.stage,
    done: j.done,
    total: j.total,
    currentFile: j.current_file,
    message: j.message,
    result: j.result ?? undefined,
    error: j.error,
    cancelRequested: j.cancel_requested,
  }
}

const previewJob = useLongJob<RenumberResult>({
  storageKey: 'variety-renumber-preview',
  label: '存量综艺重编预览',
  pollIntervalMs: 600,
  pollJob: (id) => pollRenumberAdapter(id),
  onCancel: async (id) => {
    if (id) await cancelRenumberJob(id)
  },
  onFinish: (res) => {
    result.value = res
    confirmApplyOpen.value = false
    toast.success(`预览完成：扫描 ${res.dirs_scanned} 个目录 / ${res.files_seen} 个文件，待改 ${res.changed} 个`)
    void refreshState()
  },
  onError: (msg) => {
    toast.error(msg || '存量综艺重编预览失败')
    void refreshState()
  },
})

const applyJob = useLongJob<RenumberResult>({
  storageKey: 'variety-renumber-apply',
  label: '存量综艺重编执行',
  pollIntervalMs: 500,
  pollJob: (id) => pollRenumberAdapter(id),
  onCancel: async (id) => {
    if (id) await cancelRenumberJob(id)
  },
  onFinish: (res) => {
    result.value = res
    confirmApplyOpen.value = false
    if (res.cancelled) {
      toast.info(`已安全停止：已改名 ${res.changed}，跳过 ${res.skipped}，失败 ${res.failed}`)
    } else if (res.failed > 0) {
      toast.error(`重编号完成（存在失败）：成功 ${res.changed}，跳过 ${res.skipped}，失败 ${res.failed}`)
    } else {
      toast.success(`重编号完成：已改名 ${res.changed}，跳过 ${res.skipped}`)
    }
    void refreshState()
  },
  onError: (msg) => {
    toast.error(msg || '执行存量综艺重编号失败')
    void refreshState()
  },
})

const activeJob = computed(() => (applyJob.running.value ? applyJob : previewJob.running.value ? previewJob : null))
const isBusy = computed(() => previewJob.running.value || applyJob.running.value || remoteRunning.value)

async function refreshState() {
  if (componentDisposed || statePollInFlight) return
  statePollInFlight = true
  const controller = new AbortController()
  statePollAbort = controller
  try {
    const st = await fetchRenumberState(controller.signal)
    if (componentDisposed) return
    remoteRunning.value = Boolean(st?.running)
    const jobs = Array.isArray(st?.active_jobs) ? st.active_jobs : []
    for (const j of jobs) {
      const startedMs = j.started_at ? Date.parse(j.started_at) : Date.now()
      const meta = {
        startedAtMs: Number.isFinite(startedMs) ? startedMs : Date.now(),
        stage: j.stage,
        done: j.done,
        total: j.total,
        message: j.message,
      }
      if (j.action === 'preview' && !previewJob.running.value) {
        previewJob.attachJob(j.job_id, meta)
      } else if (j.action === 'apply' && !applyJob.running.value) {
        applyJob.attachJob(j.job_id, meta)
      }
    }
  } catch {
    // 忽略瞬时轮询抖动或卸载中止
  } finally {
    if (statePollAbort === controller) statePollAbort = null
    statePollInFlight = false
  }
}

function resetLiveStats() {
  liveStats.dirs_scanned = 0
  liveStats.files_seen = 0
  liveStats.changed = 0
  liveStats.skipped = 0
  liveStats.failed = 0
  liveStats.recent_items = []
}

async function handlePreview() {
  const root = form.root.trim()
  if (!root) {
    toast.error('请填写要重编号的网盘目录路径')
    return
  }
  confirmApplyOpen.value = false
  result.value = null
  resetLiveStats()
  try {
    await previewJob.run(() =>
      submitRenumberVarietyJob({
        root,
        account_name: form.account_name.trim() || null,
        dry_run: true,
        strategy: form.strategy,
        extra_policy: form.extra_policy,
        extra_keywords: parseKeywordsInput(form.extra_keywords_text),
        title_override: form.title_override.trim() || null,
        season_override: form.season_override !== '' && form.season_override !== null ? Number(form.season_override) : null,
        max_depth: form.max_depth,
        stop_after: form.stop_after,
        async_mode: true,
      }) as Promise<any>,
    )
  } catch (error) {
    toast.error(extractErrorMessage(error, '提交重编号预览失败'))
  }
}

function requestApply() {
  if (!result.value || result.value.changed === 0) return
  confirmApplyOpen.value = true
}

async function confirmAndStartApply() {
  const root = form.root.trim()
  if (!root) return
  confirmApplyOpen.value = false
  resetLiveStats()
  try {
    await applyJob.run(() =>
      submitRenumberVarietyJob({
        root,
        account_name: form.account_name.trim() || null,
        dry_run: false,
        strategy: form.strategy,
        extra_policy: form.extra_policy,
        extra_keywords: parseKeywordsInput(form.extra_keywords_text),
        title_override: form.title_override.trim() || null,
        season_override: form.season_override !== '' && form.season_override !== null ? Number(form.season_override) : null,
        max_depth: form.max_depth,
        stop_after: form.stop_after,
        async_mode: true,
      }) as Promise<any>,
    )
  } catch (error) {
    toast.error(extractErrorMessage(error, '提交真实重编号失败'))
  }
}

onMounted(() => {
  previewJob.restoreIfActive()
  applyJob.restoreIfActive()
  void refreshState()
  statePollTimer = setInterval(() => void refreshState(), 6000)
})

onBeforeUnmount(() => {
  componentDisposed = true
  if (statePollTimer !== null) {
    clearInterval(statePollTimer)
    statePollTimer = null
  }
  if (statePollAbort) {
    statePollAbort.abort()
    statePollAbort = null
  }
})
</script>

<template>
  <div class="space-y-4">
    <!-- 实时进度条（后台异步执行，展示当前阶段、done/total、正在改的文件、ETA 与安全停止） -->
    <div
      v-if="activeJob"
      class="rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--primary)/0.08)] p-4 text-xs space-y-2.5"
    >
      <div class="flex flex-wrap items-center justify-between gap-2 font-medium">
        <span class="flex items-center gap-2 min-w-0">
          <Loader2 class="h-4 w-4 shrink-0 animate-spin text-[hsl(var(--primary))]" />
          <span class="shrink-0 rounded bg-[hsl(var(--primary)/0.15)] px-1.5 py-0.5 text-[10px] font-semibold text-[hsl(var(--primary))]">
            {{ stageText(activeJob.stage.value) }}
          </span>
          <span class="truncate text-[hsl(var(--foreground))]">
            {{ activeJob.message.value || '正在处理中...' }}
          </span>
        </span>
        <div class="flex shrink-0 items-center gap-2.5 text-[11px] text-[hsl(var(--muted-foreground))]">
          <span v-if="activeJob.total.value > 0" class="font-mono font-semibold text-[hsl(var(--foreground))]">
            {{ activeJob.done.value }}/{{ activeJob.total.value }}
          </span>
          <span v-if="activeJob.percent.value !== null" class="font-mono font-semibold text-[hsl(var(--primary))]">
            {{ activeJob.percent.value }}%
          </span>
          <span>已用 {{ activeJob.elapsedSec.value }}s</span>
          <span v-if="activeJob.etaSec.value">预计剩余 {{ activeJob.etaSec.value }}s</span>
          <button
            type="button"
            class="rounded-md border border-rose-500/40 bg-rose-500/10 px-2 py-0.5 text-[11px] font-medium text-rose-600 hover:bg-rose-500/20 disabled:opacity-50 dark:text-rose-400 cursor-pointer"
            :disabled="activeJob.cancelRequested.value"
            @click="activeJob.cancel()"
          >
            {{ activeJob.cancelRequested.value ? '正在停止...' : '安全停止' }}
          </button>
        </div>
      </div>

      <div class="h-2 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
        <div
          v-if="activeJob.percent.value !== null"
          class="h-full rounded-full bg-[hsl(var(--primary))] transition-all duration-300"
          :style="{ width: `${activeJob.percent.value}%` }"
        />
        <div v-else class="h-full w-2/5 animate-pulse rounded-full bg-[hsl(var(--primary)/0.75)]" />
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
        <span v-if="activeJob.currentFile.value" class="truncate font-mono text-[hsl(var(--foreground))]">
          当前：{{ activeJob.currentFile.value }}
        </span>
        <div class="flex flex-wrap items-center gap-3">
          <span>目录：{{ liveStats.dirs_scanned }}</span>
          <span>文件：{{ liveStats.files_seen }}</span>
          <span class="text-emerald-600 dark:text-emerald-400">已改：{{ liveStats.changed }}</span>
          <span>跳过：{{ liveStats.skipped }}</span>
          <span v-if="liveStats.failed" class="text-rose-600 dark:text-rose-400">失败：{{ liveStats.failed }}</span>
        </div>
      </div>

      <!-- 执行中的实时最近改名流水 -->
      <div
        v-if="applyJob.running.value && liveStats.recent_items.length > 0"
        class="max-h-36 overflow-y-auto rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.85)] p-2 font-mono text-[11px] space-y-1"
      >
        <div
          v-for="(it, idx) in [...liveStats.recent_items].reverse().slice(0, 12)"
          :key="`${it.fid}-${idx}`"
          class="flex items-center justify-between gap-2 truncate"
        >
          <span class="truncate text-[hsl(var(--muted-foreground))]">{{ it.old }}</span>
          <span class="shrink-0">→</span>
          <span :class="it.error ? 'truncate text-rose-500' : 'truncate text-emerald-600 dark:text-emerald-400'">
            {{ it.error ? `${it.new} (${it.error})` : it.new }}
          </span>
        </div>
      </div>
    </div>

    <!-- 1. 参数配置卡片 -->
    <div class="mp-card p-4 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 class="flex items-center gap-1.5 text-sm font-semibold text-[hsl(var(--foreground))]">
            <ListOrdered class="h-4 w-4 text-[hsl(var(--primary))]" />
            存量综艺一键重编号（Emby 槽位 / 连续编号）
          </h3>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            专用于整理已入库的存量综艺目录（仅改名不搬移、不删文件、重复执行幂等）；普通剧集库请切换到「常规库内重整」。
          </p>
        </div>
        <Button size="sm" variant="ghost" @click="refreshState">
          <RefreshCw class="mr-1 h-3.5 w-3.5" />
          刷新状态
        </Button>
      </div>

      <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">网盘账号</label>
          <select
            v-model="form.account_name"
            class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="">默认可用账号</option>
            <option v-for="acc in accounts" :key="acc.id" :value="acc.name">
              {{ acc.name }}（{{ acc.drive_type }}）
            </option>
          </select>
        </div>
        <div class="space-y-1 sm:col-span-2">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">网盘目录路径</label>
          <Input v-model="form.root" placeholder="例如：/媒体库/电视剧/综艺/后会友期" class="h-9 text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">重编策略</label>
          <select
            v-model="form.strategy"
            class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="date_seq">按发布时间顺序 (date_seq · 推荐)</option>
            <option value="slot">Emby 槽位编号 (slot)</option>
            <option value="sequential">历史连续编号 (sequential)</option>
          </select>
        </div>
      </div>

      <!-- Issue #4：加更版 / 衍生版处理策略 -->
      <div class="grid gap-3 sm:grid-cols-2">
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">加更/衍生版处理策略（Issue #4）</label>
          <select
            v-model="form.extra_policy"
            class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="same_season">同季保留（按策略分配集号/槽位）</option>
            <option value="season00">归入 Season 00 特别篇（自动改 S00E... 并移入 Season 00）</option>
            <option value="exclude">排除跳过（保留加更/花絮原文件不动）</option>
          </select>
        </div>
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">附加衍生关键词（可选，逗号分隔，追加到内置词表）</label>
          <Input
            v-model="form.extra_keywords_text"
            placeholder="默认已内置：加更,还有加更,超前彩蛋,先导片,花絮,纯享,彩蛋,番外等"
            class="h-9 text-xs"
          />
        </div>
      </div>

      <!-- 原始散文件（无 SxxExx）可选覆写作品名与季号 -->
      <div class="grid gap-3 sm:grid-cols-2">
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">指定作品名（可选，留空自动从目录名提取）</label>
          <Input
            v-model="form.title_override"
            placeholder="例如：现在就出发（仅用于无 SxxExx 的原始散文件）"
            class="h-9 text-xs"
          />
        </div>
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">指定季号（可选，留空自动从 Season XX 或同目录推导）</label>
          <Input
            v-model="form.season_override"
            type="number"
            min="0"
            max="99"
            placeholder="例如：4（生成 S04E01..，不填默认推导或 S01）"
            class="h-9 text-xs"
          />
        </div>
      </div>

      <!-- 动态策略说明卡片 -->
      <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5 text-xs space-y-1">
        <div class="font-medium text-[hsl(var(--foreground))]">{{ currentStrategyInfo.title }}</div>
        <p class="text-[hsl(var(--muted-foreground))]">{{ currentStrategyInfo.summary }}</p>
        <p class="font-mono text-[11px] text-[hsl(var(--primary))]">示例：{{ currentStrategyInfo.example }}</p>
        <p class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ currentStrategyInfo.note }}</p>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-3 pt-1">
        <div class="flex flex-wrap items-center gap-3 text-xs text-[hsl(var(--muted-foreground))]">
          <label class="inline-flex items-center gap-1.5">
            <span>最大扫描深度</span>
            <Input v-model.number="form.max_depth" type="number" min="1" max="8" class="h-8 w-16 text-xs" />
          </label>
          <label class="inline-flex items-center gap-1.5" title="0 表示不限制；可先填 5~10 小步试跑">
            <span>最多处理条数（0=不限）</span>
            <Input v-model.number="form.stop_after" type="number" min="0" max="5000" class="h-8 w-20 text-xs" />
          </label>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" :disabled="isBusy" @click="handlePreview">
            <Loader2 v-if="previewJob.running.value" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Search v-else class="mr-1.5 h-3.5 w-3.5" />
            {{ previewJob.running.value ? '预览扫描中...' : '试运行预览' }}
          </Button>
          <Button
            size="sm"
            :disabled="!canWrite || isBusy || !result || !result.dry_run || result.changed === 0"
            @click="requestApply"
          >
            <Loader2 v-if="applyJob.running.value" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Play v-else class="mr-1.5 h-3.5 w-3.5" />
            {{ applyJob.running.value ? '重编号执行中...' : '执行真实重编号' }}
          </Button>
        </div>
      </div>

      <!-- 内联安全二次确认条（彻底杜绝多层模态弹窗遮挡假死） -->
      <div
        v-if="confirmApplyOpen && result"
        class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-500/45 bg-amber-500/10 px-4 py-3 text-xs"
      >
        <div class="flex items-start gap-2 text-amber-800 dark:text-amber-200">
          <TriangleAlert class="mt-0.5 h-4 w-4 shrink-0" />
          <div>
            <div class="font-semibold">
              确认对目录「{{ form.root }}」真实重命名 {{ result.changed }} 个文件？
            </div>
            <p class="mt-0.5 opacity-90">
              策略：{{ form.strategy === 'slot' ? 'Emby 槽位编号 (slot)' : '连续编号 (sequential)' }} · 加更策略：{{ EXTRA_POLICY_LABELS[form.extra_policy] }}，执行过程中会实时展示进度条与当前文件，可随时点「安全停止」。
            </p>
          </div>
        </div>
        <div class="flex items-center gap-2">
          <Button size="sm" variant="outline" @click="confirmApplyOpen = false">取消</Button>
          <Button size="sm" variant="destructive" @click="confirmAndStartApply">确认开始重命名</Button>
        </div>
      </div>
    </div>

    <!-- 2. 预览/执行结果明细 -->
    <div v-if="result" class="mp-card overflow-hidden">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-4 py-3 text-xs">
        <div class="flex flex-wrap items-center gap-3 text-[hsl(var(--muted-foreground))]">
          <span class="inline-flex items-center gap-1 font-medium text-[hsl(var(--foreground))]">
            <CheckCircle2 v-if="!result.dry_run && result.failed === 0" class="h-3.5 w-3.5 text-emerald-500" />
            模式：{{ result.dry_run ? '预览（未改动网盘）' : result.cancelled ? '已安全停止' : '已真实执行' }}
          </span>
          <span>账号：<strong class="text-[hsl(var(--foreground))]">{{ result.account_name || '默认' }}</strong></span>
          <span>扫描目录：{{ result.dirs_scanned }}</span>
          <span>扫描文件：{{ result.files_seen }}</span>
          <span class="font-medium text-emerald-600 dark:text-emerald-400">
            {{ result.dry_run ? '待改' : '已改' }}：{{ result.changed }}
          </span>
          <span v-if="result.moved_to_specials" class="font-medium text-sky-600 dark:text-sky-400">
            归入 Season 00：{{ result.moved_to_specials }}
          </span>
          <span v-if="result.excluded" class="font-medium text-amber-600 dark:text-amber-400">
            已排除：{{ result.excluded }}
          </span>
          <span>跳过：{{ result.skipped }}</span>
          <span v-if="result.failed" class="font-medium text-rose-600 dark:text-rose-400">失败：{{ result.failed }}</span>
        </div>
        <span v-if="!result.dry_run" class="text-[11px] text-[hsl(var(--muted-foreground))]">
          提示：重编号后在 Emby 对该综艺点「刷新元数据 → 替换所有元数据」即可生效
        </span>
      </div>

      <div v-if="!result.items.length" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
        当前目录下没有需要改名的文件（均已符合目标命名规范）。
      </div>
      <div v-else class="max-h-[460px] overflow-auto">
        <table class="w-full text-xs">
          <thead class="sticky top-0 bg-[hsl(var(--muted)/0.8)] text-left text-[hsl(var(--muted-foreground))] backdrop-blur">
            <tr>
              <th class="px-3 py-2 font-medium w-10">#</th>
              <th class="px-3 py-2 font-medium">所在目录</th>
              <th class="px-3 py-2 font-medium">原文件名</th>
              <th class="px-3 py-2 font-medium">新文件名</th>
              <th class="px-3 py-2 font-medium w-24">状态</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(it, idx) in result.items" :key="`${it.fid}-${idx}`" class="border-t border-[hsl(var(--border)/0.7)] hover:bg-[hsl(var(--muted)/0.2)]">
              <td class="px-3 py-2 font-mono text-[hsl(var(--muted-foreground))]">{{ idx + 1 }}</td>
              <td class="px-3 py-2 text-[hsl(var(--muted-foreground))] max-w-[200px] truncate" :title="it.dir">{{ it.dir }}</td>
              <td class="px-3 py-2 font-mono text-[hsl(var(--muted-foreground))]">{{ it.old }}</td>
              <td class="px-3 py-2 font-mono text-emerald-700 dark:text-emerald-300">
                <div>{{ it.new }}</div>
                <div v-if="it.move_to_specials && it.dst_dir" class="text-[10px] text-sky-600 dark:text-sky-400">
                  → {{ it.dst_dir }}
                </div>
              </td>
              <td class="px-3 py-2">
                <span v-if="it.error" class="text-rose-600 dark:text-rose-400" :title="it.error">失败：{{ it.error }}</span>
                <span v-else-if="it.action === 'excluded' || it.action === 'exclude'" class="text-amber-600 dark:text-amber-400">已排除</span>
                <span v-else-if="it.move_to_specials && result.dry_run" class="text-sky-600 dark:text-sky-400">待移 Season 00</span>
                <span v-else-if="it.move_to_specials" class="text-sky-600 dark:text-sky-400">已移 Season 00</span>
                <span v-else-if="result.dry_run" class="text-[hsl(var(--muted-foreground))]">待改</span>
                <span v-else class="text-emerald-600 dark:text-emerald-400">已改名</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>
