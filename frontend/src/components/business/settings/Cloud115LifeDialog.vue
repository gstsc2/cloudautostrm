<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  Activity,
  CheckCircle2,
  Clock,
  Folder,
  FileVideo,
  RefreshCw,
  Settings2,
  ShieldAlert,
  Stethoscope,
  X,
  XCircle,
  Zap,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  checkDriveAccount115LifeHealth,
  fetchDriveAccount115LifeStatus,
  triggerDriveAccount115LifeDelta,
  type Drive115LifeCheckResult,
  type Drive115LifeStatus,
} from '@/api/extensions'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'

const props = defineProps<{
  open: boolean
  accountId: number | null
  accountName: string
  canWrite: boolean
}>()

const emit = defineEmits<{
  (e: 'update:open', value: boolean): void
  (e: 'synced'): void
  (e: 'open-edit'): void
}>()

const { toast } = useToast()

const loading = ref(false)
const loadError = ref('')
const checking = ref(false)
const syncing = ref(false)
const resettingCursor = ref(false)
const lookbackHours = ref(24)
const status = ref<Drive115LifeStatus | null>(null)
const checkResult = ref<Drive115LifeCheckResult | null>(null)
const activeTab = ref<'recent' | 'sample'>('recent')

const ACTION_LABELS: Record<string, { label: string; cls: string }> = {
  created_direct: { label: '直接入库', cls: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' },
  created_dir: { label: '新建目录', cls: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' },
  moved: { label: '迁移路径', cls: 'border-sky-500/30 bg-sky-500/10 text-sky-700 dark:text-sky-300' },
  moved_in_direct: { label: '移入入库', cls: 'border-sky-500/30 bg-sky-500/10 text-sky-700 dark:text-sky-300' },
  moved_out_removed: { label: '移出清理', cls: 'border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300' },
  renamed: { label: '原地改名', cls: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-700 dark:text-indigo-300' },
  deleted: { label: '精准删除', cls: 'border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300' },
  queued_parent_refresh: { label: '刷新父目录', cls: 'border-slate-500/30 bg-slate-500/10 text-slate-600 dark:text-slate-300' },
  queued_move_refresh: { label: '同步新子树', cls: 'border-sky-500/30 bg-sky-500/10 text-sky-700 dark:text-sky-300' },
  queued_dir_refresh: { label: '刷新目录', cls: 'border-slate-500/30 bg-slate-500/10 text-slate-600 dark:text-slate-300' },
  skipped_outside: { label: '范围外跳过', cls: 'border-slate-400/30 bg-slate-500/5 text-[hsl(var(--muted-foreground))]' },
  skipped_unknown: { label: '未缓存跳过', cls: 'border-slate-400/30 bg-slate-500/5 text-[hsl(var(--muted-foreground))]' },
  skipped_unresolved_dst: { label: '反查失败已护栏跳过', cls: 'border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300' },
  skipped_unresolved: { label: '反查失败跳过', cls: 'border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300' },
}

function sampleEventBadgeClass(btype: number): string {
  if ([1, 2, 14, 17, 18, 23].includes(btype)) return 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
  if ([5, 6].includes(btype)) return 'border-sky-500/30 bg-sky-500/10 text-sky-700 dark:text-sky-300'
  if ([20, 24].includes(btype)) return 'border-indigo-500/30 bg-indigo-500/10 text-indigo-700 dark:text-indigo-300'
  if (btype === 22) return 'border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300'
  return 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))]'
}

function formatUnix(ts?: number | null): string {
  if (!ts || ts <= 0) return '尚未记录'
  const d = new Date(ts * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

function formatShortUnix(ts?: number | null): string {
  if (!ts || ts <= 0) return '—'
  return formatUnix(ts).slice(5)
}

const channelBadge = computed(() => {
  if (!status.value) return { label: 'ProAPI', cls: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' }
  if (status.value.in_web_fallback) {
    return {
      label: 'WebAPI 24h 兜底中',
      cls: 'border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300',
    }
  }
  return status.value.active_channel === 'webapi'
    ? { label: 'WebAPI', cls: 'border-sky-500/30 bg-sky-500/10 text-sky-700 dark:text-sky-300' }
    : { label: 'ProAPI (iOS)', cls: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' }
})

async function loadStatus() {
  if (!props.accountId) return
  loading.value = true
  loadError.value = ''
  try {
    status.value = await fetchDriveAccount115LifeStatus(props.accountId)
  } catch (e) {
    const msg = extractErrorMessage(e, '加载 115 生活事件状态失败')
    loadError.value = msg
    toast.error(msg)
  } finally {
    loading.value = false
  }
}

async function handleCheck() {
  if (!props.accountId || checking.value) return
  checking.value = true
  try {
    const res = await checkDriveAccount115LifeHealth(props.accountId, {
      lookback_hours: lookbackHours.value,
      ensure_enable: true,
    })
    checkResult.value = res
    activeTab.value = 'sample'
    if (res.ok) {
      toast.success('115 生活事件体检通过', { description: res.message })
    } else {
      toast.error('115 生活事件体检发现异常', { description: res.message })
    }
    await loadStatus()
  } catch (e) {
    toast.error(extractErrorMessage(e, '执行 115 生活事件体检失败'))
  } finally {
    checking.value = false
  }
}

async function handleSyncNow(mode: 'normal' | 'lookback' | 'reset' = 'normal') {
  if (!props.accountId || syncing.value || resettingCursor.value) return
  if (mode === 'reset') resettingCursor.value = true
  else syncing.value = true
  try {
    const payload =
      mode === 'lookback'
        ? { lookback_hours: lookbackHours.value, trigger_strm: true }
        : mode === 'reset'
          ? { reset_cursor: true, trigger_strm: true }
          : { trigger_strm: true }
    const res = await triggerDriveAccount115LifeDelta(props.accountId, payload)
    if (res.ok) {
      const label =
        mode === 'lookback'
          ? `已按最近 ${lookbackHours.value}h 回溯补同步`
          : mode === 'reset'
            ? '游标已重置并完成增量同步'
            : '115 秒级增量同步完成'
      toast.success(label, { description: res.message })
      emit('synced')
    } else {
      toast.error('115 秒级增量同步存在异常', { description: res.message })
    }
    activeTab.value = 'recent'
    await loadStatus()
  } catch (e) {
    toast.error(extractErrorMessage(e, '触发 115 秒级增量同步失败'))
  } finally {
    syncing.value = false
    resettingCursor.value = false
  }
}

function close() {
  emit('update:open', false)
}

function handleKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.open) {
    close()
  }
}

onMounted(() => window.addEventListener('keydown', handleKeydown))
onBeforeUnmount(() => window.removeEventListener('keydown', handleKeydown))

watch(
  () => [props.open, props.accountId],
  ([isOpen, accId]) => {
    if (isOpen && accId) {
      checkResult.value = null
      activeTab.value = 'recent'
      void loadStatus()
    }
  },
)
</script>

<template>
  <Teleport to="body">
    <Transition
      enter-active-class="transition duration-200 ease-out"
      enter-from-class="opacity-0"
      enter-to-class="opacity-100"
      leave-active-class="transition duration-150 ease-in"
      leave-from-class="opacity-100"
      leave-to-class="opacity-0"
    >
      <div
        v-if="open"
        class="modal-backdrop fixed inset-0 z-[70] flex items-center justify-center p-3 sm:p-6"
        @click.self="close"
      >
        <div
          class="modal-surface flex max-h-[88dvh] w-full max-w-3xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]"
        >
          <!-- Header -->
          <div class="modal-header flex items-start justify-between gap-3 px-5 py-4 sm:px-6">
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <Activity class="h-4 w-4 text-emerald-500" />
                <h3 class="truncate text-base font-semibold text-[hsl(var(--foreground))]">
                  115 生活事件诊断与增量流水 · {{ accountName }}
                </h3>
                <Badge variant="outline" :class="channelBadge.cls" class="text-[11px]">
                  {{ channelBadge.label }}
                </Badge>
                <Badge
                  v-if="status"
                  variant="outline"
                  class="text-[11px]"
                  :class="status.life_realtime_enabled ? 'border-emerald-500/35 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300' : status.life_delta_enabled ? 'border-sky-500/30 bg-sky-500/10 text-sky-700 dark:text-sky-300' : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))]'"
                >
                  {{
                    status.life_realtime_enabled
                      ? `实时监听每 ${status.life_realtime_interval_seconds ?? 20}s`
                      : status.life_delta_enabled
                        ? `定时增量每 ${status.life_delta_interval_minutes} 分钟`
                        : '定时增量未开启'
                  }}
                </Badge>
                <Badge
                  v-if="status"
                  variant="outline"
                  class="text-[11px]"
                  :class="status.life_option_enabled ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' : 'border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300'"
                >
                  {{ status.life_option_enabled ? '最近操作已开启' : '最近操作待体检开启' }}
                </Badge>
                <Badge
                  v-if="status?.life_realtime_enabled && status?.realtime_daemon?.running"
                  variant="outline"
                  class="border-emerald-500/40 bg-emerald-500/12 text-[11px] text-emerald-700 dark:text-emerald-300"
                >
                  <span class="mr-1 inline-block h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse" />
                  守护在线（累计 {{ status.realtime_daemon.total_polls }} 轮）
                </Badge>
                <Badge
                  v-if="status?.fast_flat_scan_enabled"
                  variant="outline"
                  class="border-indigo-500/30 bg-indigo-500/10 text-[11px] text-indigo-700 dark:text-indigo-300"
                >
                  扁平全量极速已开
                </Badge>
              </div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                对接 115 官方 <code>behavior/detail</code>（ProAPI 主通道 + WebAPI 405 自动容灾）与 <code>calendar/setoption</code>，支持增/移/改/删分类语义落库与 O(1) 直写 STRM（删除同步 STRM：{{ status?.life_delete_sync_strm ? '开' : '关' }}）。
              </p>
            </div>
            <div class="flex shrink-0 items-center gap-1.5">
              <Button
                v-if="canWrite"
                variant="outline"
                size="sm"
                class="h-7 px-2.5 text-[11px]"
                title="打开该 115 账号编辑弹窗，配置高频实时监听 / 扁平快扫 / 删除同步 STRM"
                @click="emit('open-edit')"
              >
                <Settings2 class="mr-1 h-3 w-3" />
                编辑监听开关
              </Button>
              <button
                type="button"
                class="rounded-full p-1.5 text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="close"
              >
                <X class="h-4 w-4" />
              </button>
            </div>
          </div>

          <!-- Body -->
          <div class="flex-1 space-y-4 overflow-y-auto px-5 py-4 sm:px-6">
            <!-- Disabled / missing cookie / load error alerts -->
            <div
              v-if="loadError"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-rose-500/35 bg-rose-500/10 px-3.5 py-2.5 text-xs text-rose-700 dark:text-rose-300"
            >
              <span>状态加载失败：{{ loadError }}</span>
              <Button size="sm" variant="outline" class="h-7 text-xs" @click="loadStatus">重试</Button>
            </div>
            <div
              v-if="status && status.enabled === false"
              class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200"
            >
              当前 115 账号处于「已禁用」状态，无法执行生活事件增量同步，请先在网盘账号卡片启用该账号。
            </div>
            <div
              v-else-if="status && !status.has_cookie"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200"
            >
              <span>未检测到有效 115 网页 Cookie（仅配置 OpenAPI Token 无法调用生活事件接口），请补充扫码 Cookie。</span>
              <Button v-if="canWrite" size="sm" variant="outline" class="h-7 text-xs" @click="emit('open-edit')">前往补充 Cookie</Button>
            </div>

            <!-- Loading skeleton -->
            <div v-if="loading && !status" class="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
              <div v-for="i in 4" :key="i" class="h-16 animate-pulse rounded-xl bg-[hsl(var(--muted)/0.5)]" />
            </div>

            <!-- KPI cards -->
            <div v-else class="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
              <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">最近事件游标</div>
                <div class="mt-1 text-xs font-semibold text-[hsl(var(--foreground))]">
                  {{ formatUnix(status?.last_event_ts) }}
                </div>
              </div>
              <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">最新事件 ID</div>
                <div class="mt-1 truncate font-mono text-xs font-semibold text-[hsl(var(--foreground))]">
                  {{ status?.last_event_id ? String(status.last_event_id) : '—' }}
                </div>
              </div>
              <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">上次同步 / O(1) STRM</div>
                <div class="mt-1 text-xs font-semibold text-[hsl(var(--foreground))]">
                  库 {{ status?.last_direct_ops ?? 0 }} / 刷 {{ status?.last_refreshed_dirs ?? 0 }} 目录 · STRM +{{ status?.last_strm_ops?.added ?? 0 }} ~{{ status?.last_strm_ops?.updated ?? 0 }} -{{ status?.last_strm_ops?.removed ?? 0 }}
                </div>
              </div>
              <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">405 容灾状态</div>
                <div class="mt-1 text-xs font-semibold text-[hsl(var(--foreground))]">
                  <template v-if="status?.in_web_fallback && status.web_fallback_until">
                    兜底至 {{ formatShortUnix(status.web_fallback_until).slice(0, 11) }}
                  </template>
                  <template v-else>
                    正常（405 计数 {{ status?.proapi_405_count ?? 0 }}/3）
                  </template>
                </div>
              </div>
            </div>

            <!-- Action toolbar -->
            <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))/0.6] px-3.5 py-2.5">
              <div class="flex flex-wrap items-center gap-2 text-xs">
                <span class="text-[hsl(var(--muted-foreground))]">体检 / 补同步回溯窗口</span>
                <select
                  v-model.number="lookbackHours"
                  class="h-8 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-xs"
                >
                  <option :value="1">最近 1 小时</option>
                  <option :value="6">最近 6 小时</option>
                  <option :value="24">最近 24 小时</option>
                  <option :value="72">最近 3 天</option>
                </select>
              </div>
              <div class="flex flex-wrap items-center gap-2">
                <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="loading" @click="loadStatus">
                  <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
                  刷新状态
                </Button>
                <Button
                  v-if="canWrite"
                  variant="outline"
                  size="sm"
                  class="h-8 text-xs"
                  :disabled="checking || status?.has_cookie === false"
                  @click="handleCheck"
                >
                  <Stethoscope class="mr-1.5 h-3.5 w-3.5" :class="{ 'animate-pulse': checking }" />
                  {{ checking ? '体检中...' : '开启最近操作并体检' }}
                </Button>
                <Button
                  v-if="canWrite"
                  variant="outline"
                  size="sm"
                  class="h-8 text-xs"
                  :disabled="syncing || resettingCursor || status?.enabled === false || status?.has_cookie === false"
                  title="忽略旧游标，按左侧所选回溯窗口重新拉取并补同步遗漏事件"
                  @click="handleSyncNow('lookback')"
                >
                  <Clock class="mr-1.5 h-3.5 w-3.5" />
                  按回溯窗口补同步
                </Button>
                <Button
                  v-if="canWrite"
                  variant="ghost"
                  size="sm"
                  class="h-8 px-2 text-xs text-[hsl(var(--muted-foreground))]"
                  :disabled="syncing || resettingCursor || status?.enabled === false || status?.has_cookie === false"
                  title="清空旧事件 ID/时间游标并从默认回溯窗口重新起跑"
                  @click="handleSyncNow('reset')"
                >
                  {{ resettingCursor ? '重置中...' : '重置游标' }}
                </Button>
                <Button
                  v-if="canWrite"
                  size="sm"
                  class="h-8 text-xs"
                  :disabled="syncing || resettingCursor || status?.enabled === false || status?.has_cookie === false"
                  @click="handleSyncNow('normal')"
                >
                  <Zap class="mr-1.5 h-3.5 w-3.5" :class="{ 'animate-pulse': syncing }" />
                  {{ syncing ? '同步中...' : '立即秒级增量' }}
                </Button>
              </div>
            </div>

            <!-- Diagnostic check steps -->
            <div
              v-if="checkResult"
              class="space-y-2 rounded-xl border px-3.5 py-3"
              :class="checkResult.ok ? 'border-emerald-500/30 bg-emerald-500/5' : 'border-amber-500/35 bg-amber-500/5'"
            >
              <div class="flex items-center justify-between text-xs font-semibold">
                <span class="inline-flex items-center gap-1.5">
                  <CheckCircle2 v-if="checkResult.ok" class="h-4 w-4 text-emerald-500" />
                  <ShieldAlert v-else class="h-4 w-4 text-amber-500" />
                  {{ checkResult.message }}
                </span>
              </div>
              <div class="space-y-1.5">
                <div
                  v-for="s in checkResult.steps"
                  :key="s.step"
                  class="flex items-start gap-2 rounded-lg bg-[hsl(var(--background))/0.65] px-2.5 py-1.5 text-xs"
                >
                  <CheckCircle2 v-if="s.ok" class="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-500" />
                  <XCircle v-else class="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-500" />
                  <div class="min-w-0 flex-1">
                    <span class="font-medium text-[hsl(var(--foreground))]">{{ s.label }}：</span>
                    <span class="text-[hsl(var(--muted-foreground))]">{{ s.detail }}</span>
                  </div>
                </div>
              </div>
            </div>

            <!-- Tabs: recent vs sample -->
            <div class="space-y-2">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="inline-flex rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))/0.4] p-0.5 text-xs">
                  <button
                    type="button"
                    class="rounded-md px-3 py-1 font-medium transition cursor-pointer"
                    :class="activeTab === 'recent' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                    @click="activeTab = 'recent'"
                  >
                    已处理事件流水 ({{ status?.recent_events?.length ?? 0 }})
                  </button>
                  <button
                    type="button"
                    class="rounded-md px-3 py-1 font-medium transition cursor-pointer"
                    :class="activeTab === 'sample' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                    @click="activeTab = 'sample'"
                  >
                    本次体检样本 ({{ checkResult?.sample_events?.length ?? 0 }})
                  </button>
                </div>
                <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  注：115 回收站还原无独立事件，系统已由每 6h 兜底对账覆盖
                </span>
              </div>

              <!-- Event list -->
              <div class="max-h-72 overflow-y-auto rounded-xl border border-[hsl(var(--border))]">
                <template v-if="activeTab === 'recent'">
                  <div
                    v-if="!status?.recent_events?.length"
                    class="flex flex-col items-center justify-center gap-1.5 py-10 text-xs text-[hsl(var(--muted-foreground))]"
                  >
                    <Clock class="h-5 w-5 opacity-60" />
                    <span>暂无已处理的生活事件流水，可点击「一键体检与预览」或「立即秒级增量」</span>
                  </div>
                  <div v-else class="divide-y divide-[hsl(var(--border))]">
                    <div
                      v-for="(ev, idx) in status.recent_events"
                      :key="`${ev.id}-${idx}`"
                      class="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs"
                    >
                      <div class="flex min-w-0 flex-1 items-center gap-2">
                        <Folder v-if="ev.is_dir" class="h-3.5 w-3.5 shrink-0 text-amber-500" />
                        <FileVideo v-else class="h-3.5 w-3.5 shrink-0 text-sky-500" />
                        <Badge variant="outline" class="shrink-0 text-[10px]">{{ ev.label }}</Badge>
                        <span class="truncate font-medium text-[hsl(var(--foreground))]" :title="ev.path || ev.file_name">
                          {{ ev.path || ev.file_name }}
                        </span>
                      </div>
                      <div class="flex shrink-0 items-center gap-2">
                        <Badge
                          v-if="ev.action && ACTION_LABELS[ev.action]"
                          variant="outline"
                          class="text-[10px]"
                          :class="ACTION_LABELS[ev.action].cls"
                        >
                          {{ ACTION_LABELS[ev.action].label }}
                        </Badge>
                        <span class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                          {{ formatShortUnix(ev.update_time) }}
                        </span>
                      </div>
                    </div>
                  </div>
                </template>
                <template v-else>
                  <div
                    v-if="!checkResult?.sample_events?.length"
                    class="flex flex-col items-center justify-center gap-1.5 py-10 text-xs text-[hsl(var(--muted-foreground))]"
                  >
                    <Stethoscope class="h-5 w-5 opacity-60" />
                    <span>{{ checkResult ? `最近 ${checkResult.lookback_hours} 小时未拉取到写变更事件` : '点击「一键体检与预览」拉取最近事件样本' }}</span>
                  </div>
                  <div v-else class="divide-y divide-[hsl(var(--border))]">
                    <div
                      v-for="(ev, idx) in checkResult.sample_events"
                      :key="`sample-${ev.id}-${idx}`"
                      class="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs"
                    >
                      <div class="flex min-w-0 flex-1 items-center gap-2">
                        <Folder v-if="ev.is_dir" class="h-3.5 w-3.5 shrink-0 text-amber-500" />
                        <FileVideo v-else class="h-3.5 w-3.5 shrink-0 text-sky-500" />
                        <Badge variant="outline" class="shrink-0 text-[10px]" :class="sampleEventBadgeClass(ev.behavior_type)">
                          {{ ev.label }} (#{{ ev.behavior_type }})
                        </Badge>
                        <span class="truncate font-medium text-[hsl(var(--foreground))]" :title="ev.file_name">
                          {{ ev.file_name || ev.file_id }}
                        </span>
                        <span v-if="ev.pick_code" class="hidden font-mono text-[10px] text-[hsl(var(--muted-foreground))] sm:inline">
                          pc:{{ ev.pick_code }}
                        </span>
                      </div>
                      <span class="shrink-0 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                        {{ formatShortUnix(ev.update_time) }}
                      </span>
                    </div>
                  </div>
                </template>
              </div>
            </div>
          </div>

          <!-- Footer -->
          <div class="flex items-center justify-end border-t border-[hsl(var(--border))] px-5 py-3 sm:px-6">
            <Button variant="outline" size="sm" @click="close">关闭</Button>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>
