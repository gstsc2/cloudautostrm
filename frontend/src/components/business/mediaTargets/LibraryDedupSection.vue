<script setup lang="ts">
import { driveTypeLabel } from '@/utils/driveType'
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import {
  AlertTriangle,
  CheckCircle2,
  CopyCheck,
  Loader2,
  Pause,
  ScanSearch,
  ShieldCheck,
  Trash2,
  X,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { fetchDriveAccounts } from '@/api/extensions'
import {
  executeLibraryDedup,
  fetchLibraryDedupJob,
  pauseLibraryDedupJob,
  scanLibraryDedup,
  type DedupKeepStrategy,
  type DedupMatchMode,
  type LibraryDedupJob,
  type LibraryDedupScanResult,
} from '@/api/libraryGovernance'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { DRIVE_ACCOUNT_READ, TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatBytes } from '@/lib/capacity'

const { toast } = useToast()
const route = useRoute()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canReadDriveAccounts = computed(() => auth.permissions.includes(DRIVE_ACCOUNT_READ))

interface SimpleAccount {
  id: number
  name: string
  drive_type: string
  enabled: boolean
}

const accounts = ref<SimpleAccount[]>([])
const scanning = ref(false)
const submitting = ref(false)
const pausing = ref(false)
const confirmOpen = ref(false)

const form = reactive({
  account_id: null as number | null,
  root_path: '/',
  mode: 'exact_hash' as DedupMatchMode,
  min_size_mb: 50,
  keep_strategy: 'canonical_path' as DedupKeepStrategy,
  sync_strm: true,
})

const matchDescriptions: Record<DedupMatchMode, string> = {
  exact_hash: '按同哈希 + 同体积筛查重复文件。',
  both: '优先匹配哈希和体积。缺少哈希时按同作品、同集和相同体积筛选，删除前请核对候选文件。',
  same_work_same_size: '仅按同作品、同集和相同体积筛选，不校验哈希。文件内容可能不同，删除前请逐一核对。',
}

const scanResult = ref<LibraryDedupScanResult | null>(null)
const selectedGroupIds = ref<Set<string>>(new Set())
const keepIdByGroup = reactive<Record<string, number>>({})
const activeJob = ref<LibraryDedupJob | null>(null)

const fromHealth = computed(() => route.query.from === 'health')
const requestedAccount = computed(() => {
  const id = route.query.account_id
  if (typeof id === 'string' && /^[1-9]\d*$/.test(id) && Number.isSafeInteger(Number(id))) return Number(id)
  // Older health reports may only include the display name.
  if (!fromHealth.value || !route.query.account_name) return null
  const matches = accounts.value.filter(a => a.name === route.query.account_name)
  return matches.length === 1 ? matches[0].id : null
})
watch([requestedAccount, () => route.query.dir], ([account, dir]) => {
  form.account_id = account
  form.root_path = typeof dir === 'string' && dir.trim() ? dir : '/'
}, { immediate: true })

let scopeRevision = 0
watch([() => form.account_id, () => form.root_path], () => {
  scopeRevision++
  scanResult.value = null
  confirmOpen.value = false
  selectedGroupIds.value.clear()
}, { flush: 'sync' })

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

onBeforeUnmount(() => {
  disposed = true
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
    // 忽略账号下拉静默异常
  }
}

async function loadLatestJob() {
  try {
    const res = await fetchLibraryDedupJob('latest')
    if (disposed) return
    activeJob.value = res.job || null
    if (activeJob.value && !activeJob.value.finished) {
      pollAttempts = 0
      schedulePoll(activeJob.value.job_id)
    }
  } catch {
    // 忽略首次无任务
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
    toast.info('去重任务执行较久，已暂停自动轮询，稍后刷新页面可查看最新进度')
    return
  }
  pollAttempts += 1
  pollInFlight = true
  const controller = new AbortController()
  pollAbort = controller
  try {
    const res = await fetchLibraryDedupJob(jobId, controller.signal)
    if (disposed) return
    if (res.job) {
      activeJob.value = res.job
      if (res.job.finished) {
        stopPoll()
        if (res.job.status === 'completed') toast.success(res.job.message || '网盘重复去重完成')
        else if (res.job.status === 'paused') toast.info(res.job.message || '去重任务已安全暂停')
        else toast.info(res.job.message || '去重任务已结束（部分失败）')
        // 清理完成后自动刷新扫描结果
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
  const revision = scopeRevision
  scanning.value = true
  try {
    const res = await scanLibraryDedup({
      account_id: form.account_id,
      root_path: form.root_path.trim() || '/',
      mode: form.mode,
      min_size_mb: Math.max(1, Number(form.min_size_mb) || 50),
      keep_strategy: form.keep_strategy,
      limit_groups: 200,
    })
    if (revision !== scopeRevision || disposed) return
    scanResult.value = res
    const nextSel = new Set<string>()
    for (const k of Object.keys(keepIdByGroup)) delete keepIdByGroup[k]
    for (const g of res.groups) {
      nextSel.add(g.group_id)
      keepIdByGroup[g.group_id] = g.recommended_keep_id
    }
    selectedGroupIds.value = nextSel
    if (!silent) toast.success(res.message)
  } catch (e) {
    toast.error(extractErrorMessage(e, '扫描网盘重复媒体失败'))
  } finally {
    scanning.value = false
  }
}

function toggleGroup(groupId: string) {
  const next = new Set(selectedGroupIds.value)
  if (next.has(groupId)) next.delete(groupId)
  else next.add(groupId)
  selectedGroupIds.value = next
}

function selectAllGroups() {
  if (!scanResult.value) return
  selectedGroupIds.value = new Set(scanResult.value.groups.map((g) => g.group_id))
}

function clearSelectedGroups() {
  selectedGroupIds.value = new Set()
}

function setKeepForGroup(groupId: string, itemId: number) {
  keepIdByGroup[groupId] = itemId
}

const plannedExecution = computed(() => {
  const res = scanResult.value
  if (!res) return { groupsPayload: [], deleteCount: 0, reclaimBytes: 0, groupCount: 0 }
  const groupsPayload: Array<{ account_id: number; keep_id: number; delete_ids: number[] }> = []
  let deleteCount = 0
  let reclaimBytes = 0
  for (const g of res.groups) {
    if (!selectedGroupIds.value.has(g.group_id)) continue
    const keepId = keepIdByGroup[g.group_id] || g.recommended_keep_id
    const delItems = g.items.filter((it) => it.id !== keepId)
    if (!delItems.length) continue
    groupsPayload.push({
      account_id: g.account_id,
      keep_id: keepId,
      delete_ids: delItems.map((it) => it.id),
    })
    deleteCount += delItems.length
    reclaimBytes += delItems.reduce((acc, it) => acc + Number(it.size || 0), 0)
  }
  return { groupsPayload, deleteCount, reclaimBytes, groupCount: groupsPayload.length }
})

const isJobRunning = computed(() => Boolean(activeJob.value && !activeJob.value.finished))

async function handleConfirmExecute() {
  if (!canWrite.value || submitting.value || plannedExecution.value.deleteCount === 0) return
  submitting.value = true
  try {
    const res = await executeLibraryDedup({
      groups: plannedExecution.value.groupsPayload,
      sync_strm: form.sync_strm,
    })
    confirmOpen.value = false
    activeJob.value = res.job
    toast.success(res.message || '已启动后台网盘去重任务')
    schedulePoll(res.job_id)
  } catch (e) {
    toast.error(extractErrorMessage(e, '启动网盘重复去重失败'))
  } finally {
    submitting.value = false
  }
}

async function handlePause() {
  if (!activeJob.value || pausing.value) return
  pausing.value = true
  try {
    const res = await pauseLibraryDedupJob(activeJob.value.job_id)
    activeJob.value = res.job
    toast.info(res.message || '已发送安全暂停信号')
  } catch (e) {
    toast.error(extractErrorMessage(e, '暂停去重任务失败'))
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
    <!-- 顶部筛选与扫描主卡 -->
    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 sm:p-5 space-y-4">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div class="space-y-1">
          <div class="flex items-center gap-2">
            <CopyCheck class="h-4.5 w-4.5 text-emerald-600 dark:text-emerald-400" />
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">网盘媒体库重复文件去重</h3>
          </div>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            {{ matchDescriptions[form.mode] }}扫描使用本地目录缓存，每组至少保留 1 份。
          </p>
        </div>
        <Button size="sm" :disabled="scanning || isJobRunning" @click="handleScan(false)">
          <Loader2 v-if="scanning" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <ScanSearch v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ scanning ? '扫描缓存中...' : '扫描重复文件' }}
        </Button>
      </div>

      <div v-if="fromHealth" class="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-xs leading-relaxed text-amber-800 dark:text-amber-300">
        来自健康巡检的重复文件。当前去重模式都要求文件大小相同，同一集的不同大小版本请手动比较画质和内容后再决定保留哪一份。
        <span v-if="form.account_id == null">请在扫描前确认网盘账号范围。</span>
      </div>

      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5 text-xs">
        <div class="space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">网盘账号范围</label>
          <select
            v-model="form.account_id"
            class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option :value="null">全部已启用网盘账号</option>
            <option v-if="form.account_id != null && !accounts.some(a => a.id === form.account_id)" :value="form.account_id">
              账号 #{{ form.account_id }}
            </option>
            <option v-for="a in accounts" :key="a.id" :value="a.id">{{ a.name }}（{{ driveTypeLabel(a.drive_type) }}）</option>
          </select>
        </div>

        <div class="space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">目录范围前缀</label>
          <Input v-model="form.root_path" placeholder="/" class="h-9 text-xs" />
        </div>

        <div class="space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">去重匹配精度</label>
          <select
            v-model="form.mode"
            class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="exact_hash">精确哈希 + 同体积（推荐）</option>
            <option value="both">精确哈希优先 + 无哈希走同作品同体积</option>
            <option value="same_work_same_size">仅同作品同集 + 精确同体积</option>
          </select>
        </div>

        <div class="space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">自动保留策略</label>
          <select
            v-model="form.keep_strategy"
            class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="canonical_path">正式媒体库 + 已有 NFO 优先</option>
            <option value="oldest">最早入库版本优先</option>
            <option value="newest">最新入库版本优先</option>
          </select>
        </div>

        <div class="space-y-1">
          <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">最小体积过滤（MB）</label>
          <Input v-model.number="form.min_size_mb" type="number" min="1" max="102400" class="h-9 text-xs" />
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.6)] pt-3 text-xs">
        <label class="inline-flex items-center gap-2 cursor-pointer text-[hsl(var(--foreground))]">
          <input v-model="form.sync_strm" type="checkbox" class="rounded" />
          <span>删除云端重复副本后 0 秒同步清理本地 .strm、伴随与单版本空目录并局部刷新 Emby</span>
        </label>
        <span class="inline-flex items-center gap-1 text-[11px] text-[hsl(var(--muted-foreground))]">
          <ShieldCheck class="h-3.5 w-3.5 text-emerald-500" />
          安全走回收站 / 30天隔离区，自动排除 BDMV 原盘内部与 /_回收
        </span>
      </div>
    </div>

    <!-- 后台任务实时进度条 -->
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

    <!-- 扫描结果汇总与批量操作条 -->
    <template v-if="scanResult">
      <div class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-4 py-3 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <span class="rounded-full bg-[hsl(var(--muted))] px-2.5 py-1 tabular-nums">
            已扫媒体 <strong>{{ scanResult.scanned_files }}</strong>（含哈希 {{ scanResult.hashed_files }}）
          </span>
          <span class="rounded-full bg-rose-500/12 px-2.5 py-1 font-semibold text-rose-700 dark:text-rose-300 tabular-nums">
            重复组 {{ scanResult.total_groups }}
          </span>
          <span class="rounded-full bg-amber-500/12 px-2.5 py-1 font-semibold text-amber-700 dark:text-amber-300 tabular-nums">
            冗余文件 {{ scanResult.total_redundant_files }} 个
          </span>
          <span class="rounded-full bg-emerald-500/12 px-2.5 py-1 font-semibold text-emerald-700 dark:text-emerald-300 tabular-nums">
            预计释放 {{ formatBytes(scanResult.total_reclaimable_bytes) }}
          </span>
        </div>

        <div v-if="scanResult.groups.length" class="flex flex-wrap items-center gap-2">
          <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" @click="selectAllGroups">全选</Button>
          <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" @click="clearSelectedGroups">取消全选</Button>
          <Button
            v-if="canWrite"
            size="sm"
            variant="destructive"
            class="h-7 px-3 text-xs"
            :disabled="isJobRunning || plannedExecution.deleteCount === 0"
            @click="confirmOpen = true"
          >
            <Trash2 class="mr-1 h-3.5 w-3.5" />
            清理已选 {{ plannedExecution.deleteCount }} 个副本（{{ formatBytes(plannedExecution.reclaimBytes) }}）
          </Button>
        </div>
      </div>

      <div
        v-if="scanResult.hint"
        class="rounded-2xl border border-amber-500/35 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-800 dark:text-amber-200"
      >
        {{ scanResult.hint }}
      </div>

      <div
        v-if="!scanResult.groups.length"
        class="rounded-2xl border border-dashed border-[hsl(var(--border))] py-12 text-center text-xs text-[hsl(var(--muted-foreground))]"
      >
        太干净了！在当前筛选范围内未发现重复媒体文件。
      </div>

      <!-- 重复组列表 -->
      <div v-else class="space-y-3">
        <div
          v-for="g in scanResult.groups"
          :key="g.group_id"
          class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5 space-y-2.5"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <label class="flex items-center gap-2 cursor-pointer min-w-0">
              <input
                type="checkbox"
                class="rounded"
                :checked="selectedGroupIds.has(g.group_id)"
                @change="toggleGroup(g.group_id)"
              />
              <span class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">{{ g.title }}</span>
              <span class="shrink-0 rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] text-[hsl(var(--muted-foreground))]">
                {{ g.account_name }}
              </span>
              <span
                class="shrink-0 rounded-full px-2 py-0.5 text-[10.5px] font-medium"
                :class="
                  g.match_kind === 'exact_hash'
                    ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                    : 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                "
              >
                {{ g.match_kind === 'exact_hash' ? '同哈希精确一致' : '同作品同体积' }}
              </span>
            </label>
            <div class="flex items-center gap-2 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
              <span>单份 {{ formatBytes(g.size_bytes) }}</span>
              <span>·</span>
              <span class="font-semibold text-emerald-600 dark:text-emerald-400">可释放 {{ formatBytes(g.reclaimable_bytes) }}</span>
            </div>
          </div>

          <div class="divide-y divide-[hsl(var(--border)/0.5)] rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.18)]">
            <div
              v-for="it in g.items"
              :key="it.id"
              class="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs"
            >
              <div class="flex items-center gap-2 min-w-0 flex-1">
                <button
                  type="button"
                  class="shrink-0 rounded-full px-2 py-0.5 text-[10.5px] font-semibold transition cursor-pointer"
                  :class="
                    (keepIdByGroup[g.group_id] || g.recommended_keep_id) === it.id
                      ? 'bg-emerald-500 text-white'
                      : 'bg-rose-500/12 text-rose-700 dark:text-rose-300 hover:bg-emerald-500/20'
                  "
                  @click="setKeepForGroup(g.group_id, it.id)"
                >
                  {{ (keepIdByGroup[g.group_id] || g.recommended_keep_id) === it.id ? '保留此份' : '待移入回收站' }}
                </button>
                <span class="truncate font-mono text-[11px] text-[hsl(var(--foreground))]" :title="it.full_path">
                  {{ it.full_path }}
                </span>
              </div>
              <div class="flex items-center gap-1.5 shrink-0 text-[10.5px]">
                <span
                  v-if="it.has_local_nfo"
                  class="rounded-full bg-sky-500/15 px-2 py-0.5 text-sky-700 dark:text-sky-300"
                >
                  已有本地 NFO
                </span>
                <span
                  v-if="it.content_hash"
                  class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 font-mono text-[hsl(var(--muted-foreground))]"
                  :title="it.content_hash"
                >
                  #{{ it.content_hash.slice(0, 8) }}
                </span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </template>

    <!-- 居中毛玻璃二次确认弹窗 -->
    <BaseModal
      :open="Boolean(confirmOpen)"
      hide-header
      width="max-w-lg"
      z-class="z-50"
      content-class="border border-[hsl(var(--border))]"
      @close="confirmOpen = false"
    >
          <div class="modal-header flex items-center justify-between gap-3 px-5 py-4">
            <div class="flex items-center gap-2.5">
              <div class="flex h-9 w-9 items-center justify-center rounded-2xl bg-rose-500/12 text-rose-600 dark:text-rose-400">
                <Trash2 class="h-4.5 w-4.5" />
              </div>
              <div>
                <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">确认执行网盘重复去重</h3>
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">安全移入回收站，每组严格保留您选定的 1 个版本</p>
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
              <div>涉及重复组：<strong>{{ plannedExecution.groupCount }}</strong> 组（每组保留 1 份）</div>
              <div>待移入回收站副本：<strong class="text-rose-600 dark:text-rose-400">{{ plannedExecution.deleteCount }}</strong> 个文件</div>
              <div>预计释放云端空间：<strong class="text-emerald-600 dark:text-emerald-400">{{ formatBytes(plannedExecution.reclaimBytes) }}</strong></div>
              <div>
                本地 STRM 联动：
                <strong>{{ form.sync_strm ? '0 秒同步删除对应 .strm / 单版本空目录 + 局部刷新 Emby' : '暂不联动清理 .strm' }}</strong>
              </div>
            </div>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))] leading-relaxed">
              所有云端删除均通过网盘回收站（115/夸克/UC 原生回收站，无回收站类网盘移入 <code>/_回收/</code> 30 天隔离区），支持随时还原；执行期间可随时点击「安全暂停」。
            </p>
          </div>
          <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5">
            <Button size="sm" variant="outline" @click="confirmOpen = false">取消</Button>
            <Button size="sm" variant="destructive" :disabled="submitting" @click="handleConfirmExecute">
              <Loader2 v-if="submitting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <Trash2 v-else class="mr-1.5 h-3.5 w-3.5" />
              {{ submitting ? '提交中...' : '确认移入回收站并去重' }}
            </Button>
          </div>
        </BaseModal>
  </div>
</template>
