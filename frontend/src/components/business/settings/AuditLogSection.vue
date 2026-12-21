<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, onBeforeUnmount, reactive, ref } from 'vue'
import {
  RefreshCw,
  Search,
  X,
  FileText,
  Loader2,
  CheckCircle2,
  XCircle,
  ListFilter,
  PlayCircle,
  Wand2,
  Settings2,
} from 'lucide-vue-next'
import { fetchAuditLogs, fetchAuditLogDetail } from '@/api/audit'
import type { AuditLogItem, AuditOutcome } from '@/types/audit'
import { useToast } from '@/composables/useToast'
import { logTargetText } from '@/lib/operationLogLabels'

const { toast } = useToast()

const loading = ref(false)
const loadError = ref('')
let reqSeq = 0
onBeforeUnmount(() => { reqSeq++ })
const items = ref<AuditLogItem[]>([])
const total = ref(0)

// 四个视图：全部 / 任务运行 / 自动修改 / 管理操作
type ViewKey = 'all' | 'run' | 'auto' | 'manage'
const views = [
  { key: 'all', label: '全部', icon: ListFilter },
  { key: 'run', label: '任务运行', icon: PlayCircle },
  { key: 'auto', label: '自动修改', icon: Wand2 },
  { key: 'manage', label: '管理操作', icon: Settings2 },
] as const
const view = ref<ViewKey>('all')

const query = reactive({
  page: 1,
  page_size: 20,
  q: '',
  outcome: 'all' as 'all' | AuditOutcome,
})

const outcomeOptions = [
  { label: '全部', value: 'all' },
  { label: '成功', value: 'success' },
  { label: '已跳过', value: 'skipped' },
  { label: '失败', value: 'failed' },
] as const

function auditOutcome(row: AuditLogItem): AuditOutcome {
  if (row.outcome) return row.outcome
  if (row.success) return 'success'
  return !row.error_message && /跳过|无新增/.test(row.summary || '') ? 'skipped' : 'failed'
}

const totalPages = computed(() => Math.ceil(total.value / query.page_size))
const hasFilters = computed(() => !!query.q || query.outcome !== 'all')

function viewParams(): { action?: string; source?: string } {
  switch (view.value) {
    case 'run':
      return { action: 'task.run,sync_task.run' }
    case 'auto':
      return { action: 'task.shareurl_repair,task.shareurl_autoupdate' }
    case 'manage':
      return { source: 'none' }
    default:
      return {}
  }
}

async function loadData() {
  const seq = ++reqSeq
  loading.value = true
  loadError.value = ''
  try {
    const data = await fetchAuditLogs({
      page: query.page,
      page_size: query.page_size,
      q: query.q || undefined,
      outcome: query.outcome === 'all' ? undefined : query.outcome,
      success: query.outcome === 'success' ? true : undefined,
      ...viewParams(),
    })
    if (seq !== reqSeq) return
    items.value = (data.items || []).map(row => ({ ...row, outcome: auditOutcome(row) }))
    total.value = data.total || 0
  } catch {
    if (seq !== reqSeq) return
    items.value = []
    total.value = 0
    loadError.value = '审计日志加载失败，请稍后重试'
    toast.error(loadError.value)
  } finally {
    if (seq === reqSeq) loading.value = false
  }
}

function switchView(v: ViewKey) {
  if (view.value === v) return
  view.value = v
  query.page = 1
  loadData()
}

function resetFilters() {
  query.q = ''
  query.outcome = 'all'
  query.page = 1
  loadData()
}

function prevPage() {
  if (query.page > 1) {
    query.page--
    loadData()
  }
}

function nextPage() {
  if (query.page < totalPages.value) {
    query.page++
    loadData()
  }
}

import { parseServerDate } from '@/lib/datetime'

function formatTime(dt: string) {
  if (!dt) return '-'
  const d = parseServerDate(dt)
  if (!d) return dt
  return d.toLocaleString('zh-CN', { hour12: false })
}

const actionLabels = new Map([
  ['organize_hub.files.mkdir', '新建文件夹'],
  ['organize_hub.files.rename', '重命名文件或文件夹'],
  ['organize_hub.files.move', '移动文件或文件夹'],
  ['organize_hub.files.delete', '删除文件或文件夹'],
  ['organize_hub.files.copy', '复制文件或文件夹'],
  ['task.create', '创建任务'],
  ['task.update', '修改任务'],
  ['task.delete', '删除任务'],
  ['task.run', '运行任务'],
  ['task.run_all', '运行全部任务'],
  ['task.stop', '停止任务'],
  ['task.enable', '启用任务'],
  ['task.disable', '停用任务'],
  ['task.shareurl_repair', '修复任务分享链接'],
  ['task.shareurl_autoupdate', '自动更新任务分享链接'],
  ['sync_task.run', '运行同步任务'],
  ['drive_account.create', '添加网盘账号'],
  ['drive_account.update', '修改网盘账号'],
  ['drive_account.delete', '删除网盘账号'],
  ['drive_account.probe', '检测网盘账号'],
  ['drive_account.sign_in', '网盘签到'],
  ['drive_account.refresh_cache', '刷新网盘目录缓存'],
  ['drive_account.refresh_lsdir_cache', '刷新网盘目录缓存'],
  ['dl302.update', '更新播放设置'],
  ['dl302.config.update', '更新播放设置'],
  ['dl302.cas.update', '更新跨盘秒传设置'],
  ['dl302.strm.sync', '同步播放文件'],
  ['dl302.reconcile', '核对媒体库'],
])

function actionLabel(row: AuditLogItem) {
  const known = actionLabels.get(row.action)
  if (known) return known
  if (/\p{Script=Han}/u.test(row.action_label)) return row.action_label
  if (row.action.startsWith('task.')) return '任务操作'
  if (row.action.startsWith('drive_account.')) return '网盘账号操作'
  if (row.action.startsWith('dl302.')) return '播放设置操作'
  if (row.action.startsWith('organize_hub.')) return '文件整理操作'
  return '其他操作'
}

function auditText(text?: string | null) {
  return (text || '').replaceAll('<private_ip>', '内网地址')
}

function auditSummary(row: AuditLogItem) {
  const text = auditText(row.summary || row.target_name || (row.target_type === 'drive_account' ? row.target_type : ''))
  return logTargetText(row.action ? text.replaceAll(row.action, actionLabel(row)) : text)
}

function actorText(row: AuditLogItem) {
  if (row.actor_username) return row.actor_username
  if (row.actor_user_id) return `#${row.actor_user_id}`
  return row.actor_type === 'system' ? '系统' : '匿名'
}

// ---- 详情弹窗（懒加载 detail） ----
const detailOpen = ref(false)
const detailLoading = ref(false)
const detailRow = ref<AuditLogItem | null>(null)
const detailText = ref('')

async function openDetail(row: AuditLogItem) {
  detailRow.value = row
  detailText.value = ''
  detailOpen.value = true
  if (!row.has_detail) return
  detailLoading.value = true
  try {
    const data = await fetchAuditLogDetail(row.id)
    detailText.value = auditText(data.detail)
  } catch {
    toast.error('加载详情失败')
    detailOpen.value = false
  } finally {
    detailLoading.value = false
  }
}

function closeDetail() {
  detailOpen.value = false
  detailRow.value = null
  detailText.value = ''
}

// Initial load
loadData()
</script>

<template>
  <div>
    <!-- Header -->
    <div class="mb-5 flex items-center justify-between gap-3">
      <div>
        <h2 class="text-lg font-semibold text-[hsl(var(--foreground))]">📜 审计日志</h2>
        <p class="mt-0.5 text-sm text-[hsl(var(--muted-foreground))]">谁、何时、做了什么，结果如何</p>
      </div>
      <button
        class="inline-flex h-9 items-center gap-1.5 rounded-full border border-[hsl(var(--border)/.6)] bg-[hsl(var(--card)/.6)] px-3.5 text-sm font-medium text-[hsl(var(--foreground))] backdrop-blur transition-all hover:bg-[hsl(var(--muted)/.6)] active:scale-95 disabled:opacity-50"
        :disabled="loading"
        @click="loadData"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
        刷新
      </button>
    </div>

    <!-- Filter bar（视图筛选收敛至工具栏下拉框，消除三级嵌套 Tab） -->
    <div class="mb-4 flex flex-wrap items-center gap-2.5">
      <select
        :value="view"
        aria-label="按分类筛选审计日志"
        class="h-9 rounded-full border border-[hsl(var(--border)/.6)] bg-[hsl(var(--card)/.6)] px-3 text-xs font-medium text-[hsl(var(--foreground))] outline-none"
        @change="switchView(($event.target as HTMLSelectElement).value as any)"
      >
        <option v-for="v in views" :key="v.key" :value="v.key">{{ v.label }}</option>
      </select>

      <div class="relative w-full sm:w-64">
        <Search class="absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
        <input
          v-model="query.q"
          placeholder="搜索摘要 / 操作 / 用户 / 目标…"
          class="h-9 w-full rounded-full border border-[hsl(var(--border)/.6)] bg-[hsl(var(--card)/.6)] pl-9 pr-3 text-sm text-[hsl(var(--foreground))] outline-none backdrop-blur transition-all placeholder:text-[hsl(var(--muted-foreground))] focus:border-[hsl(var(--ring))] focus:ring-2 focus:ring-[hsl(var(--ring)/.25)]"
          @keyup.enter="() => { query.page = 1; loadData() }"
        />
      </div>

      <div class="inline-flex gap-1 rounded-full border border-[hsl(var(--border)/.6)] bg-[hsl(var(--muted))]/40 p-1 backdrop-blur">
        <button
          v-for="opt in outcomeOptions"
          :key="opt.value"
          class="rounded-full px-3 py-1 text-xs font-medium transition-all"
          :class="query.outcome === opt.value
            ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-sm'
            : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="() => { query.outcome = opt.value; query.page = 1; loadData() }"
        >
          {{ opt.label }}
        </button>
      </div>

      <button
        v-if="hasFilters"
        class="inline-flex h-8 items-center gap-1 rounded-full px-2.5 text-xs text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))]"
        @click="resetFilters"
      >
        <X class="h-3 w-3" />
        清除
      </button>
    </div>

    <!-- List (glass card) -->
    <div class="glass-card !p-0 overflow-hidden">
      <!-- Loading -->
      <div v-if="loading" class="flex items-center justify-center gap-2 py-16 text-sm text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" /> 加载中…
      </div>
      <div v-else-if="loadError" role="alert" class="flex flex-col items-center gap-3 py-12 text-sm">
        <span>{{ loadError }}</span>
        <button class="rounded-full border border-[hsl(var(--border))] px-4 py-1.5 hover:bg-[hsl(var(--muted))]" @click="loadData">
          重试
        </button>
      </div>
      <!-- Empty -->
      <div v-else-if="items.length === 0" class="flex flex-col items-center justify-center gap-2 py-16 text-[hsl(var(--muted-foreground))]">
        <FileText class="h-8 w-8 opacity-40" />
        <span class="text-sm">暂无日志记录</span>
      </div>
      <!-- Rows -->
      <ul v-else class="divide-y divide-[hsl(var(--border)/.5)]">
        <li
          v-for="row in items"
          :key="row.id"
          class="group flex items-start gap-3 px-4 py-3 transition-colors hover:bg-[hsl(var(--muted)/.45)]"
        >
          <!-- Status indicator -->
          <div class="mt-0.5 shrink-0">
            <CheckCircle2 v-if="row.outcome === 'success'" class="h-4 w-4 text-emerald-500" />
            <span v-else-if="row.outcome === 'skipped'" class="rounded-full bg-slate-500/10 px-2 py-0.5 text-xs text-slate-600 dark:text-slate-300">已跳过</span>
            <XCircle v-else class="h-4 w-4 text-[hsl(var(--destructive))]" />
          </div>

          <!-- Main -->
          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-2">
              <span class="truncate text-sm font-medium text-[hsl(var(--foreground))]">{{ auditSummary(row) }}</span>
            </div>
            <div class="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-[hsl(var(--muted-foreground))]">
              <span class="inline-flex items-center rounded-md bg-[hsl(var(--muted)/.7)] px-1.5 py-0.5 font-medium text-[hsl(var(--foreground)/.75)]">
                {{ actionLabel(row) }}
              </span>
              <span
                v-if="row.source_label"
                class="inline-flex items-center rounded-md bg-[hsl(var(--primary)/.1)] px-1.5 py-0.5 font-medium text-[hsl(var(--primary))]"
              >
                {{ logTargetText(row.source_label) }}
              </span>
              <span class="text-[hsl(var(--muted-foreground))]">{{ actorText(row) }}</span>
              <span class="text-[hsl(var(--border))]">·</span>
              <span>{{ formatTime(row.created_at) }}</span>
              <span v-if="row.ip" class="text-[hsl(var(--border))]">·</span>
              <span v-if="row.ip" class="font-mono">{{ auditText(row.ip) }}</span>
            </div>
            <div v-if="row.outcome === 'failed' && row.error_message" class="mt-1 text-xs text-[hsl(var(--destructive))]">
              {{ logTargetText(auditText(row.error_message)) }}
            </div>
          </div>

          <!-- Detail button -->
          <button
            v-if="row.has_detail"
            class="mt-0.5 inline-flex shrink-0 items-center gap-1 rounded-full border border-[hsl(var(--border)/.6)] px-2.5 py-1 text-xs text-[hsl(var(--muted-foreground))] opacity-0 transition-all hover:bg-[hsl(var(--muted)/.6)] hover:text-[hsl(var(--foreground))] group-hover:opacity-100"
            @click="openDetail(row)"
          >
            <FileText class="h-3 w-3" />
            详情
          </button>
        </li>
      </ul>
    </div>

    <!-- Pagination -->
    <div v-if="!loading" class="mt-4 flex items-center justify-between">
      <span class="text-xs text-[hsl(var(--muted-foreground))]">
        共 {{ total }} 条<span v-if="!loadError"> · 第 {{ query.page }}/{{ totalPages || 1 }} 页</span>
      </span>
      <div v-if="!loadError" class="flex items-center gap-2">
        <button
          class="inline-flex h-8 items-center rounded-full border border-[hsl(var(--border)/.6)] bg-[hsl(var(--card)/.6)] px-3.5 text-xs font-medium text-[hsl(var(--foreground))] backdrop-blur transition-all hover:bg-[hsl(var(--muted)/.6)] active:scale-95 disabled:opacity-40"
          :disabled="query.page <= 1"
          @click="prevPage"
        >
          上一页
        </button>
        <button
          class="inline-flex h-8 items-center rounded-full border border-[hsl(var(--border)/.6)] bg-[hsl(var(--card)/.6)] px-3.5 text-xs font-medium text-[hsl(var(--foreground))] backdrop-blur transition-all hover:bg-[hsl(var(--muted)/.6)] active:scale-95 disabled:opacity-40"
          :disabled="query.page >= totalPages"
          @click="nextPage"
        >
          下一页
        </button>
      </div>
    </div>

    <!-- Detail dialog -->
    <BaseModal
      :open="Boolean(detailOpen)"
      hide-header
      width="max-w-2xl"
      z-class="z-[90]"
      @close="closeDetail"
    >
            <div class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border)/.45)] px-5 py-4">
              <div class="min-w-0">
                <div class="flex items-center gap-2">
                  <CheckCircle2 v-if="detailRow?.outcome === 'success'" class="h-4 w-4 shrink-0 text-emerald-500" />
                  <span v-else-if="detailRow?.outcome === 'skipped'" class="shrink-0 rounded-full bg-slate-500/10 px-2 py-0.5 text-xs text-slate-600 dark:text-slate-300">已跳过</span>
                  <XCircle v-else class="h-4 w-4 shrink-0 text-[hsl(var(--destructive))]" />
                  <span class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ detailRow ? auditSummary(detailRow) : '' }}</span>
                </div>
                <div class="mt-1 flex flex-wrap items-center gap-x-2 text-xs text-[hsl(var(--muted-foreground))]">
                  <span>{{ detailRow ? formatTime(detailRow.created_at) : '' }}</span>
                  <span class="text-[hsl(var(--border))]">·</span>
                  <span>{{ detailRow ? actionLabel(detailRow) : '' }}</span>
                  <template v-if="detailRow?.source_label">
                    <span class="text-[hsl(var(--border))]">·</span>
                    <span>{{ logTargetText(detailRow?.source_label) }}</span>
                  </template>
                </div>
              </div>
              <button
                class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="closeDetail"
              >
                <X class="h-4 w-4" />
              </button>
            </div>
            <div class="flex-1 overflow-auto p-5">
              <div v-if="detailLoading" class="flex items-center justify-center gap-2 py-10 text-sm text-[hsl(var(--muted-foreground))]">
                <Loader2 class="h-4 w-4 animate-spin" /> 加载详情…
              </div>
              <pre
                v-else
                class="whitespace-pre-wrap break-words rounded-2xl border border-[hsl(var(--border)/.5)] bg-[hsl(var(--muted)/.5)] p-4 font-mono text-xs leading-relaxed text-[hsl(var(--foreground))]"
              >{{ detailText || '（无详情）' }}</pre>
            </div>
          </BaseModal>
  </div>
</template>
