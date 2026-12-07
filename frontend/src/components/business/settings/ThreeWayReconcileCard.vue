<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  GitCompareArrows,
  RefreshCw,
  FolderPlus,
  Trash2,
  Tv,
  CheckCircle2,
  AlertTriangle,
  Download,
  HardDrive,
  ChevronLeft,
  ChevronRight,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  downloadThreeWayReconcileExport,
  fetchThreeWayReconcile,
  fetchThreeWayReconcileJob,
  repairThreeWayReconcile,
  startThreeWayDriveScan,
  type ThreeWayReconcileResult,
} from '@/api/opsCenter'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { formatTime } from '@/lib/monitorOrganize'
import { formatBytes } from '@/lib/capacity'

const props = withDefaults(
  defineProps<{
    embedded?: boolean
  }>(),
  { embedded: false },
)

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const scanningDrive = ref(false)
const includeDriveScan = ref(false)
const activeJobId = ref<string | null>(null)
const jobStatusText = ref('')
const exporting = ref(false)
const repairingAction = ref<string | null>(null)
const data = ref<ThreeWayReconcileResult | null>(null)

type DiffTabKey = 'drive_missing' | 'drive_extra' | 'size_mismatch' | 'missing_strm' | 'orphan_strm'
const activeDiffTab = ref<DiffTabKey>('drive_missing')
const page = ref(1)
const PAGE_SIZE = 50

let pollTimer: ReturnType<typeof setTimeout> | null = null

function stopPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

onBeforeUnmount(() => stopPoll())

async function pollJob(jobId: string) {
  stopPoll()
  try {
    const state = await fetchThreeWayReconcileJob(jobId)
    if (state.status === 'completed' && state.report) {
      data.value = state.report
      scanningDrive.value = false
      jobStatusText.value = ''
      toast.success('含网盘实时扫描的三方对账已完成')
      return
    }
    if (state.status === 'failed') {
      scanningDrive.value = false
      jobStatusText.value = ''
      toast.error(state.error || '网盘实时对账失败')
      return
    }
    jobStatusText.value = state.status === 'running' ? '正在扫描网盘目录（只读不删）...' : '排队中...'
    pollTimer = setTimeout(() => void pollJob(jobId), 2000)
  } catch (e: any) {
    scanningDrive.value = false
    jobStatusText.value = ''
    toast.error(e?.message || '轮询对账任务状态失败')
  }
}

async function loadReconcile() {
  page.value = 1
  if (includeDriveScan.value) {
    scanningDrive.value = true
    jobStatusText.value = '正在提交后台网盘扫描任务...'
    try {
      const queued = await startThreeWayDriveScan(500)
      activeJobId.value = queued.job_id
      toast.info('已启动后台三方对账（含网盘实时扫描）')
      void pollJob(queued.job_id)
    } catch (e: any) {
      scanningDrive.value = false
      jobStatusText.value = ''
      toast.error(e?.message || '启动含网盘扫描的三方对账失败')
    }
    return
  }

  loading.value = true
  activeJobId.value = null
  try {
    data.value = await fetchThreeWayReconcile(500)
  } catch (e: any) {
    toast.error(e?.message || '获取三方差集对账失败')
  } finally {
    loading.value = false
  }
}

async function handleExportCsv() {
  exporting.value = true
  try {
    const blob = await downloadThreeWayReconcileExport({
      format: 'csv',
      include_drive_scan: includeDriveScan.value || Boolean(data.value?.drive_scan?.enabled),
      job_id: activeJobId.value,
    })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `reconcile-report-${new Date().toISOString().slice(0, 10)}.csv`
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
    toast.success('对账报告 CSV 已导出')
  } catch (e: any) {
    toast.error(e?.message || '导出对账 CSV 失败')
  } finally {
    exporting.value = false
  }
}

async function handleRepair(action: 'generate_missing_strm' | 'trash_orphans' | 'refresh_targets') {
  repairingAction.value = action
  try {
    const res = await repairThreeWayReconcile(action)
    if (res.ok) {
      toast.success('修复操作完成', { description: res.message })
    } else {
      toast.info(res.message || '未触发修复')
    }
    includeDriveScan.value = false
    await loadReconcile()
  } catch (e: any) {
    toast.error(e?.message || '执行修复失败')
  } finally {
    repairingAction.value = null
  }
}

const fiveCards = computed(() => {
  const s = data.value?.summary
  return [
    { key: 'drive_missing' as DiffTabKey, label: '网盘缺失', fullLabel: '网盘缺失（缓存有/网盘无）', count: s?.drive_missing_count ?? 0, tone: 'text-rose-600 dark:text-rose-400' },
    { key: 'drive_extra' as DiffTabKey, label: '网盘新增', fullLabel: '网盘新增（网盘有/缓存无）', count: s?.drive_extra_count ?? 0, tone: 'text-indigo-600 dark:text-indigo-400' },
    { key: 'size_mismatch' as DiffTabKey, label: '大小不一致', fullLabel: '文件大小不一致', count: s?.size_mismatch_count ?? 0, tone: 'text-orange-600 dark:text-orange-400' },
    { key: 'missing_strm' as DiffTabKey, label: '缺 STRM', fullLabel: '缺 STRM（缓存有/磁盘无）', count: s?.missing_strm_count ?? 0, tone: 'text-sky-600 dark:text-sky-400' },
    { key: 'orphan_strm' as DiffTabKey, label: '孤儿 STRM', fullLabel: '孤儿 STRM（磁盘多余）', count: s?.orphan_strm_count ?? 0, tone: 'text-amber-600 dark:text-amber-400' },
  ]
})

const currentRows = computed<Array<{ path: string; sizeDb?: number | null; sizeDrive?: number | null; detail: string }>>(() => {
  if (!data.value) return []
  switch (activeDiffTab.value) {
    case 'drive_missing':
      return (data.value.drive_missing || []).map((x) => ({
        path: x.path,
        sizeDb: x.size,
        sizeDrive: null,
        detail: `${x.account_name ? `[${x.account_name}] ` : ''}缓存存在但网盘未找到（只报告不删）`,
      }))
    case 'drive_extra':
      return (data.value.drive_extra || []).map((x) => ({
        path: x.path,
        sizeDb: null,
        sizeDrive: x.size,
        detail: `${x.account_name ? `[${x.account_name}] ` : ''}网盘存在但尚未入目录缓存`,
      }))
    case 'size_mismatch':
      return (data.value.size_mismatch || []).map((x) => ({
        path: x.path,
        sizeDb: x.db_size,
        sizeDrive: x.drive_size,
        detail: `${x.account_name ? `[${x.account_name}] ` : ''}差值 ${x.delta > 0 ? '+' : ''}${x.delta} B`,
      }))
    case 'missing_strm':
      return (data.value.missing_strm || []).map((p) => ({
        path: p,
        detail: '缓存应有但本地缺 .strm',
      }))
    case 'orphan_strm':
      return (data.value.orphan_strm || []).map((p) => ({
        path: p,
        detail: '本地多余孤儿 .strm',
      }))
  }
})

const totalPages = computed(() => Math.max(1, Math.ceil(currentRows.value.length / PAGE_SIZE)))
const pagedRows = computed(() => {
  const start = (page.value - 1) * PAGE_SIZE
  return currentRows.value.slice(start, start + PAGE_SIZE)
})

function switchDiffTab(key: DiffTabKey) {
  activeDiffTab.value = key
  page.value = 1
}

onMounted(() => {
  void loadReconcile()
})
</script>

<template>
  <div
    :class="
      props.embedded
        ? 'space-y-2.5'
        : 'rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-2xs space-y-3'
    "
  >
    <div v-if="!props.embedded" class="flex items-center gap-2.5">
      <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--muted)/0.65)] text-[hsl(var(--foreground))]">
        <GitCompareArrows class="h-4 w-4" />
      </span>
      <div class="min-w-0">
        <div class="text-sm font-semibold text-[hsl(var(--foreground))]">网盘缓存 ↔ 本地 STRM ↔ 外部媒体库三方差集对账</div>
        <p class="text-[11px] text-[hsl(var(--muted-foreground))]">只读报告，绝不自动删文件；开启网盘实扫可核对实时差集</p>
      </div>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
      <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
        根目录：<span class="font-mono text-[hsl(var(--foreground))]">{{ data?.strm_root_dir || '/strm' }}</span>
        <span v-if="data?.generated_at" class="ml-1.5">· {{ formatTime(data.generated_at) }}</span>
        <span v-if="data?.drive_scan?.enabled" class="ml-1.5 text-emerald-600 dark:text-emerald-400">
          · 实扫 {{ data.drive_scan.account_count }} 号 / {{ data.drive_scan.scanned_files }} 文件（{{ (data.drive_scan.duration_ms / 1000).toFixed(1) }}s）
        </span>
      </div>
      <div class="flex flex-wrap items-center gap-1.5">
        <label class="inline-flex items-center gap-1.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 px-2 py-1 text-[11px]">
          <HardDrive class="h-3 w-3 text-[hsl(var(--muted-foreground))]" />
          <span>含网盘实扫</span>
          <ToggleSwitch v-model="includeDriveScan" :disabled="scanningDrive" />
        </label>
        <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="loading || scanningDrive" @click="loadReconcile">
          <RefreshCw class="mr-1 h-3 w-3" :class="loading || scanningDrive ? 'animate-spin' : ''" />
          {{ scanningDrive ? '扫描中...' : (includeDriveScan ? '三方实扫' : '重新对账') }}
        </Button>
        <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="exporting || !data" @click="handleExportCsv">
          <Download class="mr-1 h-3 w-3" />
          CSV
        </Button>
      </div>
    </div>

    <div v-if="scanningDrive" class="rounded-lg border border-sky-500/30 bg-sky-500/10 px-2.5 py-1.5 text-[11px] text-sky-700 dark:text-sky-300">
      {{ jobStatusText || '后台正在执行只读网盘扫描...' }}
    </div>

    <div v-if="data?.warnings?.length" class="rounded-lg border border-rose-500/35 bg-rose-500/10 px-2.5 py-1.5 text-[11px] text-rose-700 dark:text-rose-300">
      <div class="font-semibold">对账告警：</div>
      <div v-for="(w, idx) in data.warnings" :key="idx">· {{ w }}</div>
    </div>

    <div v-if="data?.drive_scan?.skipped_accounts?.length" class="rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-700 dark:text-amber-300">
      已跳过：
      <span v-for="(sk, idx) in data.drive_scan.skipped_accounts" :key="idx" class="mr-2 font-mono">
        {{ sk.account_name }}({{ sk.reason }})
      </span>
    </div>

    <div v-if="data" class="space-y-2.5">
      <!-- 紧凑 5 项差集胶囊行 -->
      <div class="grid grid-cols-2 gap-1.5 sm:grid-cols-5">
        <button
          v-for="card in fiveCards"
          :key="card.key"
          type="button"
          class="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-left transition cursor-pointer"
          :class="
            activeDiffTab === card.key
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/8'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.6)] hover:bg-[hsl(var(--muted))]/35'
          "
          :title="card.fullLabel"
          @click="switchDiffTab(card.key)"
        >
          <span class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ card.label }}</span>
          <span class="text-sm font-bold tabular-nums shrink-0" :class="card.count > 0 ? card.tone : 'text-emerald-600 dark:text-emerald-400'">
            {{ card.count }}
          </span>
        </button>
      </div>

      <!-- 差集明细（无差异时仅占单行，不撑大空白框） -->
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/18 px-2.5 py-2 space-y-2 text-xs">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 text-[11px]">
            <CheckCircle2 v-if="!pagedRows.length" class="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400 shrink-0" />
            <span class="font-medium text-[hsl(var(--foreground))]">
              {{ fiveCards.find((c) => c.key === activeDiffTab)?.fullLabel }}（{{ currentRows.length }}）
            </span>
            <span
              v-if="!pagedRows.length"
              class="text-[hsl(var(--muted-foreground))]"
            >
              — {{ !data.drive_scan?.enabled && ['drive_missing', 'drive_extra', 'size_mismatch'].includes(activeDiffTab) ? '需开启「含网盘实扫」核对' : '无差异' }}
            </span>
          </div>
          <div class="flex items-center gap-1.5">
            <Button
              v-if="activeDiffTab === 'missing_strm' && data.summary.missing_strm_count > 0"
              size="sm"
              variant="outline"
              class="h-6 px-2 text-[11px]"
              :disabled="!canWrite || Boolean(repairingAction)"
              @click="handleRepair('generate_missing_strm')"
            >
              <FolderPlus class="mr-1 h-3 w-3" />
              {{ repairingAction === 'generate_missing_strm' ? '补生成中...' : '一键补生成' }}
            </Button>
            <Button
              v-if="activeDiffTab === 'orphan_strm' && data.summary.orphan_strm_count > 0"
              size="sm"
              variant="outline"
              class="h-6 px-2 text-[11px]"
              :disabled="!canWrite || Boolean(repairingAction)"
              @click="handleRepair('trash_orphans')"
            >
              <Trash2 class="mr-1 h-3 w-3" />
              {{ repairingAction === 'trash_orphans' ? '移入中...' : '移入 .trash/' }}
            </Button>
          </div>
        </div>

        <div v-if="pagedRows.length" class="max-h-56 overflow-auto rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <table class="w-full text-left text-[11px]">
            <thead class="sticky top-0 bg-[hsl(var(--muted))]/80 text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-2.5 py-1.5">路径</th>
                <th class="px-2.5 py-1.5 whitespace-nowrap">缓存 / 网盘大小</th>
                <th class="px-2.5 py-1.5">说明</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(r, i) in pagedRows" :key="`${r.path}-${i}`" class="border-t border-[hsl(var(--border))]">
                <td class="max-w-[360px] truncate px-2.5 py-1 font-mono" :title="r.path">{{ r.path }}</td>
                <td class="px-2.5 py-1 whitespace-nowrap font-mono text-[10.5px]">
                  {{ r.sizeDb != null ? formatBytes(r.sizeDb) : '—' }} / {{ r.sizeDrive != null ? formatBytes(r.sizeDrive) : '—' }}
                </td>
                <td class="px-2.5 py-1 text-[hsl(var(--muted-foreground))]">{{ r.detail }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="totalPages > 1" class="flex items-center justify-end gap-1.5 text-[11px]">
          <Button size="sm" variant="outline" class="h-6 w-6 p-0" :disabled="page <= 1" @click="page -= 1">
            <ChevronLeft class="h-3 w-3" />
          </Button>
          <span>{{ page }} / {{ totalPages }}</span>
          <Button size="sm" variant="outline" class="h-6 w-6 p-0" :disabled="page >= totalPages" @click="page += 1">
            <ChevronRight class="h-3 w-3" />
          </Button>
        </div>
      </div>

      <!-- 外部媒体库水位：单行紧凑排布 -->
      <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/18 px-2.5 py-1.5 text-[11px]">
        <div class="flex flex-wrap items-center gap-2 min-w-0">
          <span class="font-medium text-violet-600 dark:text-violet-400 shrink-0">
            媒体库水位（已对齐 {{ data.summary.synced_count }}/{{ data.summary.drive_cache_count }}）
          </span>
          <span v-if="!data.targets.length" class="inline-flex items-center gap-1 text-[hsl(var(--muted-foreground))]">
            <AlertTriangle class="h-3 w-3 text-amber-500" />
            未启用外部媒体库
          </span>
          <span
            v-for="t in data.targets"
            :key="t.id"
            class="inline-flex items-center gap-1.5 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2 py-0.5"
            :title="`上次刷新：${t.last_refreshed_at ? formatTime(t.last_refreshed_at) : '从未刷新'}`"
          >
            <span class="font-medium text-[hsl(var(--foreground))]">{{ t.name }}</span>
            <span class="text-[10px] text-[hsl(var(--muted-foreground))]">({{ t.kind }})</span>
            <span
              class="rounded-full px-1.5 py-0 text-[10px] font-semibold"
              :class="t.pending_count > 0 ? 'bg-amber-500/15 text-amber-600 dark:text-amber-300' : 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'"
            >
              {{ t.pending_count > 0 ? `待刷 ${t.pending_count}` : '已同步' }}
            </span>
          </span>
        </div>
        <Button
          v-if="data.targets.length > 0"
          size="sm"
          variant="outline"
          class="h-6 px-2 text-[11px] shrink-0"
          :disabled="!canWrite || Boolean(repairingAction)"
          @click="handleRepair('refresh_targets')"
        >
          <Tv class="mr-1 h-3 w-3" />
          {{ repairingAction === 'refresh_targets' ? '刷新中...' : '全部刷新' }}
        </Button>
      </div>
    </div>
  </div>
</template>
