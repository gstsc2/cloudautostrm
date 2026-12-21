<script setup lang="ts">
import { computed, defineAsyncComponent, inject, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { copyToClipboard } from '@/lib/clipboard'
import {
  Activity,
  AlertTriangle,
  BookOpen,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  ExternalLink,
  KeyRound,
  LayoutGrid,
  Link2,
  List,
  Loader2,
  Network,
  Pencil,
  Plus,
  Radio,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  Zap,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { Skeleton } from '@/components/ui/skeleton'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  batchToggleEdgeNodes,
  fetchEdgeNodes,
  invalidateAllEdgeNodes,
  testEdgeNodeWebhook,
  updateEdgeNode,
} from '@/api/edgeGateway'
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { EdgeGatewayNodeWithQuota, EdgeOnlineStatus } from '@/types/edgeGateway'
import { TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import EdgeNodeDialog, { type EdgeDialogMode } from './EdgeNodeDialog.vue'
import { DL302_CTX_KEY } from './useDl302State'
import type { EdgeFleetDashboard, EdgeFleetNode } from '@/api/dl302Edge'

const EdgeFleetDashboardCards = defineAsyncComponent(() => import('./EdgeFleetDashboardCards.vue'))
const dl302Ctx = inject(DL302_CTX_KEY, null)
const auth = useAuthStore()
const canWrite = computed(() =>
  dl302Ctx ? dl302Ctx.canWrite.value : auth.permissions.includes(TASK_WRITE),
)
const { toast } = useToast()

const loading = ref(false)
const invalidatingAll = ref(false)
const batchBusy = ref(false)
const nodes = ref<EdgeGatewayNodeWithQuota[]>([])
const togglingIds = reactive<Record<string, boolean>>({})
const testingWebhookIds = reactive<Record<string, boolean>>({})
const copiedNodeId = ref<string | null>(null)
const showProtocolGuide = ref(false)

// Progressive fleet controls (auto-shown when >= 4 nodes or >= 2 groups)
const searchQuery = ref('')
const selectedGroup = ref<string>('__all__')
const statusFilter = ref<'all' | 'online' | 'issue'>('all')
const viewMode = ref<'cards' | 'table'>('cards')
const selectedIds = ref<string[]>([])

const dialogState = reactive<{
  open: boolean
  mode: EdgeDialogMode
  node: EdgeGatewayNodeWithQuota | null
}>({
  open: false,
  mode: 'pairing',
  node: null,
})

function quotaBadgeText(node: EdgeGatewayNodeWithQuota): string {
  if (node.scope !== 'stream_headers') return ''
  if (node.quota_source === 'disabled') return '已暂停中转'
  const mbps = node.effective_max_proxy_mbps ?? node.max_proxy_mbps
  const streams = node.effective_max_proxy_streams ?? node.max_proxy_streams
  if (mbps === 0 && streams === 0) return '已暂停中转'
  if (mbps != null && streams != null) {
    const tag = node.quota_source === 'inherited' ? '跟随默认' : node.quota_source === 'custom' ? '独立' : ''
    return `${tag ? tag + ' ' : ''}${mbps} Mbps / ${streams} 路`
  }
  return node.quota_source === 'inherited' ? '跟随默认' : ''
}

function resolveOnlineStatus(node: EdgeGatewayNodeWithQuota): EdgeOnlineStatus {
  if (node.online_status) return node.online_status
  if (!node.enabled) return 'disabled'
  const refTs = node.last_heartbeat_at || node.last_seen_at
  if (!refTs) return 'never_connected'
  const dt = parseServerDate(refTs)
  if (!dt) return 'never_connected'
  return Date.now() - dt.getTime() <= 180_000 ? 'online' : 'offline'
}

function hasSecretIssue(node: EdgeGatewayNodeWithQuota): boolean {
  if (!node.has_secret) return true
  return node.secret_status === 'corrupted' || node.secret_status === 'empty'
}

const enabledCount = computed(() => nodes.value.filter((n) => n.enabled).length)
const onlineCount = computed(() => nodes.value.filter((n) => resolveOnlineStatus(n) === 'online').length)
const issueCount = computed(
  () =>
    nodes.value.filter(
      (n) =>
        resolveOnlineStatus(n) === 'offline' ||
        hasSecretIssue(n) ||
        Number(n.consecutive_webhook_failures || 0) >= 3,
    ).length,
)
const webhookCount = computed(() => nodes.value.filter((n) => Boolean(n.invalidate_webhook_url)).length)
const webhookOkCount = computed(
  () => nodes.value.filter((n) => Boolean(n.invalidate_webhook_url) && n.last_webhook_status === 'ok').length,
)
const webhookFailCount = computed(
  () => nodes.value.filter((n) => Boolean(n.invalidate_webhook_url) && n.last_webhook_status === 'failed').length,
)
const totalActiveSessions = computed(() =>
  nodes.value.reduce((acc, n) => {
    if (resolveOnlineStatus(n) !== 'online') return acc
    return acc + Number(n.heartbeat_meta?.active_sessions || 0)
  }, 0),
)
const totalProxyMbps = computed(() =>
  nodes.value.reduce((acc, n) => {
    if (resolveOnlineStatus(n) !== 'online') return acc
    return acc + Number(n.heartbeat_meta?.proxy_mbps || 0)
  }, 0),
)

const groupNames = computed(() => {
  const set = new Set<string>()
  for (const n of nodes.value) {
    const g = (n.group_name || '').trim()
    if (g) set.add(g)
  }
  return Array.from(set).sort()
})

const hasUngrouped = computed(() => nodes.value.some((n) => !(n.group_name || '').trim()))
const showFleetToolbar = computed(() => nodes.value.length >= 4 || groupNames.value.length >= 2)

function hasNodeIssue(node: EdgeGatewayNodeWithQuota): boolean {
  return (
    resolveOnlineStatus(node) === 'offline' ||
    hasSecretIssue(node) ||
    Number(node.consecutive_webhook_failures || 0) >= 3
  )
}

const filteredNodes = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return nodes.value.filter((n) => {
    if (selectedGroup.value === '__ungrouped__') {
      if ((n.group_name || '').trim()) return false
    } else if (selectedGroup.value !== '__all__') {
      if ((n.group_name || '').trim() !== selectedGroup.value) return false
    }
    if (statusFilter.value === 'online' && resolveOnlineStatus(n) !== 'online') return false
    if (statusFilter.value === 'issue' && !hasNodeIssue(n)) return false
    if (q) {
      const hay = `${n.name} ${n.node_id} ${n.group_name || ''} ${n.last_ip || ''} ${n.allowed_drives || ''}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
})

const selectedSet = computed(() => new Set(selectedIds.value))
const allFilteredSelected = computed(
  () =>
    filteredNodes.value.length > 0 &&
    filteredNodes.value.every((n) => selectedSet.value.has(n.node_id)),
)

function toggleSelectNode(nodeId: string) {
  if (selectedSet.value.has(nodeId)) {
    selectedIds.value = selectedIds.value.filter((id) => id !== nodeId)
  } else {
    selectedIds.value = [...selectedIds.value, nodeId]
  }
}

function toggleSelectAllFiltered() {
  if (allFilteredSelected.value) {
    const filteredIdSet = new Set(filteredNodes.value.map((n) => n.node_id))
    selectedIds.value = selectedIds.value.filter((id) => !filteredIdSet.has(id))
  } else {
    const merged = new Set(selectedIds.value)
    for (const n of filteredNodes.value) merged.add(n.node_id)
    selectedIds.value = Array.from(merged)
  }
}

function formatTs(raw: string | null | undefined): string {
  const dt = parseServerDate(raw)
  return dt ? dt.toLocaleString('zh-CN', { hour12: false }) : ''
}

function formatUptime(sec: number | undefined): string {
  const s = Math.max(0, Math.floor(Number(sec || 0)))
  if (s < 60) return `${s}s`
  const mins = Math.floor(s / 60)
  if (mins < 60) return `${mins}m`
  const hrs = Math.floor(mins / 60)
  if (hrs < 24) return `${hrs}h ${mins % 60}m`
  const days = Math.floor(hrs / 24)
  return `${days}d ${hrs % 24}h`
}

function formatPercent(rate: number | undefined): string {
  const val = Math.min(1, Math.max(0, Number(rate || 0)))
  return `${(val * 100).toFixed(0)}%`
}

function isSafeHttpUrl(raw: string | null | undefined): boolean {
  const s = String(raw || '').trim()
  return /^https?:\/\/[^\s]+$/i.test(s)
}

function onlineBadgeText(status: EdgeOnlineStatus): string {
  switch (status) {
    case 'online':
      return '在线'
    case 'offline':
      return '静默离线'
    case 'disabled':
      return '已停用'
    default:
      return '未连接'
  }
}

function onlineBadgeClass(status: EdgeOnlineStatus): string {
  switch (status) {
    case 'online':
      return 'pill--success'
    case 'offline':
      return 'pill--danger'
    default:
      return 'pill--muted'
  }
}

const dashboard = ref<EdgeFleetDashboard | null>(null)
const fleetUnavailable = ref(false)
let reqSeq = 0
let inFlight = false
let controller: AbortController | undefined
let fleetTimer: ReturnType<typeof setInterval> | undefined
const lifetime = new AbortController()

async function loadFleet(restart = false) {
  if (lifetime.signal.aborted || (inFlight && !restart)) return
  controller?.abort()
  controller = new AbortController()
  const { signal } = controller
  const seq = ++reqSeq
  inFlight = true
  try {
    const { fetchEdgeFleetDashboard } = await import('@/api/dl302Edge')
    if (signal.aborted) return
    const snapshot = await fetchEdgeFleetDashboard(signal)
    if (seq !== reqSeq || signal.aborted) return
    dashboard.value = snapshot
    fleetUnavailable.value = false
    const live = new Map(snapshot.nodes.map(n => [n.node_id, n]))
    for (const node of nodes.value) {
      const current = live.get(node.node_id)
      if (!current) continue
      node.online_status = current.online_status
      node.heartbeat_meta = { ...node.heartbeat_meta, ...current.live_metrics }
      if (current.effective_max_proxy_mbps !== undefined) {
        node.effective_max_proxy_mbps = current.effective_max_proxy_mbps
      }
      if (current.effective_max_proxy_streams !== undefined) {
        node.effective_max_proxy_streams = current.effective_max_proxy_streams
      }
      if (current.quota_source !== undefined) {
        node.quota_source = current.quota_source
      }
    }
  } catch {
    if (seq === reqSeq && !signal.aborted) fleetUnavailable.value = true
  } finally {
    if (seq === reqSeq) inFlight = false
  }
}

async function redirectOnly(node: EdgeFleetNode) {
  if (!canWrite.value || togglingIds[node.node_id] || node.scope !== 'stream_headers') return
  togglingIds[node.node_id] = true
  try {
    const updated = await updateEdgeNode(node.node_id, { scope: 'redirect_only' })
    if (lifetime.signal.aborted) return
    const idx = nodes.value.findIndex(n => n.node_id === node.node_id)
    if (idx >= 0) nodes.value[idx] = updated
    node.scope = updated.scope
    toast.success(`「${node.name}」已切换为仅直连`)
    void loadFleet(true)
  } catch (err) {
    toast.error(extractErrorMessage(err, '切换直连模式失败'))
  } finally {
    togglingIds[node.node_id] = false
  }
}

async function loadNodes() {
  if (lifetime.signal.aborted) return
  void loadFleet(true)
  loading.value = true
  try {
    nodes.value = await fetchEdgeNodes({ signal: lifetime.signal })
    const validIds = new Set(nodes.value.map((n) => n.node_id))
    selectedIds.value = selectedIds.value.filter((id) => validIds.has(id))
  } catch (err) {
    if (!lifetime.signal.aborted) toast.error(extractErrorMessage(err, '加载边缘网关节点失败'))
  } finally {
    loading.value = false
  }
}

function openDialog(mode: EdgeDialogMode, node: EdgeGatewayNodeWithQuota | null = null) {
  dialogState.mode = mode
  dialogState.node = node
  dialogState.open = true
}

async function handleToggleEnabled(node: EdgeGatewayNodeWithQuota, nextEnabled: boolean) {
  if (!canWrite.value || togglingIds[node.node_id]) return
  togglingIds[node.node_id] = true
  try {
    const updated = await updateEdgeNode(node.node_id, { enabled: nextEnabled })
    const idx = nodes.value.findIndex((item) => item.node_id === node.node_id)
    if (idx >= 0) {
      nodes.value[idx] = updated
      void loadFleet(true)
    } else {
      await loadNodes()
    }
    toast.success(`节点「${node.name}」已${nextEnabled ? '启用' : '停用'}`)
  } catch (err) {
    toast.error(extractErrorMessage(err, '切换节点状态失败'))
  } finally {
    togglingIds[node.node_id] = false
  }
}

async function handleTestWebhook(node: EdgeGatewayNodeWithQuota) {
  if (!canWrite.value || !node.invalidate_webhook_url || testingWebhookIds[node.node_id]) return
  testingWebhookIds[node.node_id] = true
  try {
    const res = await testEdgeNodeWebhook(node.node_id)
    if (res.ok) {
      toast.success(
        `节点「${node.name}」Webhook 连通正常（HTTP ${res.http_status ?? 200} · ${res.latency_ms}ms${res.pong ? ' · pong' : ''}）`,
      )
    } else {
      toast.error(
        `节点「${node.name}」Webhook 探测失败（${res.latency_ms}ms）：${res.error || `HTTP ${res.http_status ?? '异常'}`}`,
      )
    }
    await loadNodes()
  } catch (err) {
    toast.error(extractErrorMessage(err, 'Webhook 探测请求失败'))
  } finally {
    testingWebhookIds[node.node_id] = false
  }
}

async function handleInvalidateAll(targetIds?: string[]) {
  if (!canWrite.value || invalidatingAll.value || webhookCount.value === 0) return
  invalidatingAll.value = true
  try {
    const payload: { group_name?: string | null; node_ids?: string[]; clear_all: boolean } = { clear_all: true }
    if (targetIds && targetIds.length > 0) {
      payload.node_ids = targetIds
    } else if (selectedGroup.value !== '__all__' && selectedGroup.value !== '__ungrouped__') {
      payload.group_name = selectedGroup.value
    }
    const res = await invalidateAllEdgeNodes(payload)
    const totalEvicted = (res.results || []).reduce((acc, item) => acc + Number(item.evicted || 0), 0)
    if (res.failed === 0 && res.sent > 0) {
      toast.success(`已向 ${res.sent} 个边缘节点推送全量清缓存（累计驱逐 ${totalEvicted} 条）`)
    } else if (res.sent > 0 && res.failed > 0) {
      toast.info(`清缓存部分完成：成功 ${res.sent} 个、失败 ${res.failed} 个（驱逐 ${totalEvicted} 条）`)
    } else if (res.sent === 0 && res.failed === 0) {
      toast.info('当前范围内没有已启用且配置了 Webhook 的边缘节点')
    } else {
      toast.error(`推送清缓存失败（失败 ${res.failed} 个），请检查节点 Webhook 连通性`)
    }
    await loadNodes()
  } catch (err) {
    toast.error(extractErrorMessage(err, '推送全节点清缓存失败'))
  } finally {
    invalidatingAll.value = false
  }
}

async function handleBatchToggle(enabled: boolean) {
  if (!canWrite.value || batchBusy.value || selectedIds.value.length === 0) return
  batchBusy.value = true
  try {
    const res = await batchToggleEdgeNodes(selectedIds.value, enabled)
    toast.success(`已批量${enabled ? '启用' : '停用'} ${res.updated} 个边缘节点`)
    selectedIds.value = []
    await loadNodes()
  } catch (err) {
    toast.error(extractErrorMessage(err, '批量切换节点状态失败'))
  } finally {
    batchBusy.value = false
  }
}

async function copyNodeId(nodeId: string) {
  const ok = await copyToClipboard(nodeId)
  if (!ok) {
    toast.error('复制失败，请手动选中复制')
    return
  }
  copiedNodeId.value = nodeId
  toast.success('已复制节点 ID')
  setTimeout(() => {
    if (copiedNodeId.value === nodeId) copiedNodeId.value = null
  }, 1800)
}

onMounted(() => {
  void loadNodes()
  fleetTimer = setInterval(() => void loadFleet(), 15000)
})

onBeforeUnmount(() => {
  clearInterval(fleetTimer)
  reqSeq++
  controller?.abort()
  lifetime.abort()
})
</script>

<template>
  <div class="min-w-0 space-y-5">
    <!-- 1. 协议概览与一键配对入口 -->
    <SettingCard
      title="外部边缘网关（External Edge Protocol v1.2）"
      description="完全中立、文档公开的 HTTP / HMAC-SHA256 / 心跳遥测 / Webhook 开放接入协议：第三方 Go / Rust / Nginx 边缘网关可按协议配对接入直链解析、实时状态上报与缓存失效推送。"
      :icon="Network"
    >
      <template #actions>
        <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="loading" @click="loadNodes">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          刷新
        </Button>
      </template>

      <div class="space-y-3">
        <div v-if="canWrite && (webhookCount > 0 || nodes.length > 0)" class="flex flex-wrap items-center gap-2">
          <Button
            v-if="nodes.length > 0"
            size="sm"
            class="h-8 text-xs"
            @click="openDialog('pairing')"
          >
            <Link2 class="mr-1 h-3.5 w-3.5" />
            新增边缘节点（一键配对）
          </Button>
          <Button
            v-if="nodes.length > 0"
            variant="outline"
            size="sm"
            class="h-8 text-xs"
            @click="openDialog('create')"
          >
            <Plus class="mr-1 h-3.5 w-3.5" />
            手动创建节点
          </Button>
          <Button
            v-if="webhookCount > 0"
            variant="outline"
            size="sm"
            class="h-8 text-xs"
            :disabled="invalidatingAll"
            @click="handleInvalidateAll()"
          >
            <Loader2 v-if="invalidatingAll" class="mr-1 h-3.5 w-3.5 animate-spin" />
            <Zap v-else class="mr-1 h-3.5 w-3.5" />
            一键全节点清缓存
          </Button>
        </div>
        <p v-if="fleetUnavailable" role="status" class="text-xs text-amber-700 dark:text-[#E5B869]">
          看板更新失败，{{ dashboard ? '当前显示上次数据，' : '' }}稍后自动重试。
        </p>
        <EdgeFleetDashboardCards
          v-if="dashboard" :dashboard="dashboard" :can-write="canWrite" :pending="togglingIds" @redirect="redirectOnly"
        />
        <div v-else class="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-5">
          <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">已注册节点</div>
            <div class="mt-0.5 flex items-baseline gap-1.5">
              <span class="text-lg font-bold tabular-nums text-[hsl(var(--foreground))]">{{ nodes.length }}</span>
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">启用 {{ enabledCount }}</span>
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">在线节点（3min 内心跳）</div>
            <div class="mt-0.5 flex items-center gap-1.5">
              <span
                class="h-2 w-2 rounded-full"
                :class="onlineCount > 0 ? 'bg-emerald-500' : 'bg-[hsl(var(--muted-foreground)/0.4)]'"
              />
              <span class="text-lg font-bold tabular-nums text-emerald-600 dark:text-emerald-400">{{ onlineCount }}</span>
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">离线 / 异常</div>
            <div
              class="mt-0.5 text-lg font-bold tabular-nums"
              :class="issueCount > 0 ? 'text-rose-600 dark:text-rose-400' : 'text-[hsl(var(--foreground))]'"
            >
              {{ issueCount }}
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">边缘总会话 / 反代带宽</div>
            <div class="mt-0.5 flex items-baseline gap-1.5">
              <span class="text-lg font-bold tabular-nums text-[hsl(var(--foreground))]">{{ totalActiveSessions }}</span>
              <span class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">{{ totalProxyMbps.toFixed(1) }} Mbps</span>
            </div>
          </div>
          <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">失效 Webhook 回执</div>
            <div class="mt-0.5 flex items-baseline gap-1.5">
              <span class="text-lg font-bold tabular-nums text-[hsl(var(--foreground))]">{{ webhookCount }}</span>
              <span v-if="webhookOkCount > 0 || webhookFailCount > 0" class="text-[11px] text-[hsl(var(--muted-foreground))]">
                <span class="text-emerald-600 dark:text-emerald-400">正常 {{ webhookOkCount }}</span>
                <template v-if="webhookFailCount > 0">
                  · <span class="text-rose-600 dark:text-rose-400">异常 {{ webhookFailCount }}</span>
                </template>
              </span>
            </div>
          </div>
        </div>

        <div class="flex flex-wrap items-start justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
          <div class="space-y-1">
            <div>
              <span class="font-semibold text-[hsl(var(--foreground))]">权限隔离边界：</span>
              默认 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">redirect_only</code> 仅下发 302 直链与有效期，流式网盘自动走 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">/dl2/</code> 回源；仅显式授权 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">stream_headers</code> 且仅限 HTTPS / VPN / 局域网受控链路时才允许短期内存下发上游拉流头。
            </div>
            <div class="text-[11px]">
              协议接口：<code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">POST /api/dl2/edge/resolve</code> · <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">POST /api/dl2/edge/heartbeat</code> ·
              <RouterLink to="/docs" class="font-medium text-[hsl(var(--primary))] hover:underline">查看站内接入指南 →</RouterLink>
            </div>
          </div>
        </div>
      </div>
    </SettingCard>

    <!-- 2. 已注册边缘节点列表 -->
    <SettingCard
      title="已注册边缘节点"
      description="实时查看节点在线状态灯、心跳遥测（版本/会话/带宽/缓存命中率）、Webhook 连通性探测、密钥轮换与吊销。"
      :icon="ShieldCheck"
    >
      <div v-if="loading && nodes.length === 0" class="space-y-3">
        <Skeleton v-for="i in 2" :key="i" class="h-32 w-full rounded-xl" />
      </div>

      <div
        v-else-if="nodes.length === 0"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] px-4 py-10 text-center space-y-3"
      >
        <div class="text-sm font-medium text-[hsl(var(--foreground))]">暂未接入任何外部边缘网关节点</div>
        <p class="mx-auto max-w-md text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
          内置 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">/dl2/</code> 与 8097 透明反代无需此项即可完整工作；如需挂载外部独立边缘网关节点，点击下方按钮生成 10 分钟一次性配对串与 30 秒部署命令即可。
        </p>
        <div v-if="canWrite" class="flex flex-wrap items-center justify-center gap-2 pt-1">
          <Button size="sm" @click="openDialog('pairing')">
            <Link2 class="mr-1.5 h-3.5 w-3.5" />
            新增边缘节点（一键配对）
          </Button>
          <Button variant="outline" size="sm" @click="openDialog('create')">
            <Plus class="mr-1.5 h-3.5 w-3.5" />
            手动创建节点
          </Button>
        </div>
      </div>

      <div v-else class="space-y-3.5">
        <!-- Progressive Fleet Toolbar: auto-appears when >=4 nodes or >=2 groups -->
        <div
          v-if="showFleetToolbar"
          class="space-y-2.5 rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.22)] p-3"
        >
          <div class="flex flex-wrap items-center gap-2">
            <div class="relative min-w-[200px] flex-1">
              <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
              <Input
                v-model="searchQuery"
                class="h-8 pl-8 text-xs"
                placeholder="搜索节点名、node_id、分组、IP 或网盘..."
              />
            </div>

            <div class="inline-flex rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.7)] p-0.5 text-[11px]">
              <button
                type="button"
                class="rounded-md px-2 py-1 transition cursor-pointer"
                :class="statusFilter === 'all' ? 'bg-[hsl(var(--muted))] font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                @click="statusFilter = 'all'"
              >
                全部 ({{ nodes.length }})
              </button>
              <button
                type="button"
                class="rounded-md px-2 py-1 transition cursor-pointer"
                :class="statusFilter === 'online' ? 'bg-emerald-500/15 font-semibold text-emerald-700 dark:text-emerald-300' : 'text-[hsl(var(--muted-foreground))]'"
                @click="statusFilter = 'online'"
              >
                在线 ({{ onlineCount }})
              </button>
              <button
                type="button"
                class="rounded-md px-2 py-1 transition cursor-pointer"
                :class="statusFilter === 'issue' ? 'bg-rose-500/15 font-semibold text-rose-700 dark:text-rose-300' : 'text-[hsl(var(--muted-foreground))]'"
                @click="statusFilter = 'issue'"
              >
                异常 ({{ issueCount }})
              </button>
            </div>

            <div class="inline-flex rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.7)] p-0.5">
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] transition cursor-pointer"
                :class="viewMode === 'cards' ? 'bg-[hsl(var(--muted))] font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                title="卡片视图"
                @click="viewMode = 'cards'"
              >
                <LayoutGrid class="h-3.5 w-3.5" />
                卡片
              </button>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] transition cursor-pointer"
                :class="viewMode === 'table' ? 'bg-[hsl(var(--muted))] font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                title="车队紧凑表格"
                @click="viewMode = 'table'"
              >
                <List class="h-3.5 w-3.5" />
                表格
              </button>
            </div>
          </div>

          <div class="flex flex-wrap items-center justify-between gap-2">
            <!-- Group filter pills -->
            <div v-if="groupNames.length > 0" class="flex flex-wrap items-center gap-1.5 text-[11px]">
              <button
                type="button"
                class="rounded-full border px-2.5 py-0.5 transition cursor-pointer"
                :class="selectedGroup === '__all__' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] font-semibold text-[hsl(var(--foreground))]' : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                @click="selectedGroup = '__all__'"
              >
                全部分组
              </button>
              <button
                v-for="g in groupNames"
                :key="g"
                type="button"
                class="rounded-full border px-2.5 py-0.5 transition cursor-pointer"
                :class="selectedGroup === g ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] font-semibold text-[hsl(var(--foreground))]' : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                @click="selectedGroup = g"
              >
                {{ g }}
              </button>
              <button
                v-if="hasUngrouped"
                type="button"
                class="rounded-full border px-2.5 py-0.5 transition cursor-pointer"
                :class="selectedGroup === '__ungrouped__' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] font-semibold text-[hsl(var(--foreground))]' : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                @click="selectedGroup = '__ungrouped__'"
              >
                未分组
              </button>
            </div>

            <!-- Batch actions -->
            <div v-if="canWrite" class="flex flex-wrap items-center gap-1.5 ml-auto text-xs">
              <label class="inline-flex items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))] cursor-pointer">
                <input
                  type="checkbox"
                  class="rounded border-[hsl(var(--border))]"
                  :checked="allFilteredSelected"
                  @change="toggleSelectAllFiltered"
                />
                全选当前 ({{ selectedIds.length }})
              </label>
              <template v-if="selectedIds.length > 0">
                <Button variant="outline" size="sm" class="h-7 px-2 text-[11px]" :disabled="batchBusy" @click="handleBatchToggle(true)">
                  批量启用
                </Button>
                <Button variant="outline" size="sm" class="h-7 px-2 text-[11px]" :disabled="batchBusy" @click="handleBatchToggle(false)">
                  批量停用
                </Button>
                <Button
                  v-if="webhookCount > 0"
                  variant="outline"
                  size="sm"
                  class="h-7 px-2 text-[11px]"
                  :disabled="invalidatingAll"
                  @click="handleInvalidateAll(selectedIds)"
                >
                  清已选缓存
                </Button>
              </template>
            </div>
          </div>
        </div>

        <div
          v-if="filteredNodes.length === 0"
          class="rounded-xl border border-dashed border-[hsl(var(--border))] px-4 py-8 text-center text-xs text-[hsl(var(--muted-foreground))]"
        >
          当前筛选条件下无匹配边缘节点
        </div>

        <!-- Compact Fleet Table View -->
        <div
          v-else-if="viewMode === 'table'"
          class="overflow-x-auto rounded-xl border border-[hsl(var(--border))]"
        >
          <table class="w-full text-left text-xs">
            <thead class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th v-if="canWrite" class="w-8 px-3 py-2">
                  <input type="checkbox" :checked="allFilteredSelected" @change="toggleSelectAllFiltered" />
                </th>
                <th class="px-3 py-2 font-medium">节点 / 分组</th>
                <th class="px-3 py-2 font-medium">在线态</th>
                <th class="px-3 py-2 font-medium">实时遥测</th>
                <th class="px-3 py-2 font-medium">权限与护栏</th>
                <th class="px-3 py-2 font-medium">Webhook</th>
                <th class="px-3 py-2 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border)/0.7)]">
              <tr
                v-for="node in filteredNodes"
                :key="node.node_id"
                class="bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.25)]"
              >
                <td v-if="canWrite" class="px-3 py-2.5 align-middle">
                  <input
                    type="checkbox"
                    :checked="selectedSet.has(node.node_id)"
                    @change="toggleSelectNode(node.node_id)"
                  />
                </td>
                <td class="px-3 py-2.5 align-middle">
                  <div class="flex items-center gap-1.5">
                    <span class="font-semibold text-[hsl(var(--foreground))]">{{ node.name }}</span>
                    <span v-if="node.group_name" class="pill pill--muted">{{ node.group_name }}</span>
                  </div>
                  <div class="mt-0.5 font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
                    {{ node.node_id }}
                    <template v-if="node.last_ip"> · {{ node.last_ip }}</template>
                  </div>
                </td>
                <td class="px-3 py-2.5 align-middle">
                  <div class="flex flex-wrap items-center gap-1">
                    <span class="pill" :class="onlineBadgeClass(resolveOnlineStatus(node))">
                      <span v-if="resolveOnlineStatus(node) === 'online'" class="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse" />
                      {{ onlineBadgeText(resolveOnlineStatus(node)) }}
                    </span>
                    <span v-if="node.key_rotation_grace_active" class="pill pill--warning">双密钥过渡</span>
                  </div>
                </td>
                <td class="px-3 py-2.5 align-middle font-mono text-[11px]">
                  <template v-if="node.heartbeat_meta">
                    <div>
                      {{ node.heartbeat_meta.active_sessions ?? 0 }} 会话 · {{ Number(node.heartbeat_meta.proxy_mbps || 0).toFixed(1) }} Mbps
                    </div>
                    <div class="text-[10px] text-[hsl(var(--muted-foreground))]">
                      L1 {{ formatPercent(node.heartbeat_meta.l1_hit_rate) }} · L2 {{ formatPercent(node.heartbeat_meta.l2_hit_rate) }}
                      <template v-if="node.heartbeat_meta.agent_version"> · v{{ node.heartbeat_meta.agent_version.replace(/^v/i, '') }}</template>
                    </div>
                  </template>
                  <span v-else class="text-[hsl(var(--muted-foreground))]">-</span>
                </td>
                <td class="px-3 py-2.5 align-middle">
                  <div class="flex flex-wrap items-center gap-1">
                    <span class="pill" :class="node.scope === 'stream_headers' ? 'pill--warning' : 'pill--info'">
                      {{ node.scope === 'stream_headers' ? '拉流头' : '302' }}
                    </span>
                    <span
                      v-if="quotaBadgeText(node)"
                      class="pill tabular-nums"
                      :class="node.quota_source === 'disabled' ? 'pill--danger' : 'pill--muted'"
                    >
                      {{ quotaBadgeText(node) }}
                    </span>
                    <span v-if="node.allowed_drives" class="pill pill--muted font-mono">
                      {{ node.allowed_drives }}
                    </span>
                    <span v-if="(node.max_resolve_qps || 0) > 0" class="pill pill--muted font-mono">
                      每秒 {{ node.max_resolve_qps }} 次
                    </span>
                  </div>
                </td>
                <td class="px-3 py-2.5 align-middle text-[11px]">
                  <template v-if="node.invalidate_webhook_url">
                    <span
                      v-if="node.last_webhook_status === 'ok'"
                      class="font-medium text-emerald-600 dark:text-emerald-400"
                    >
                      正常 · {{ node.last_webhook_latency_ms ?? 0 }}ms
                    </span>
                    <span
                      v-else-if="node.last_webhook_status === 'failed'"
                      class="font-medium text-rose-600 dark:text-rose-400"
                      :title="node.last_webhook_error || ''"
                    >
                      失败({{ node.consecutive_webhook_failures || 1 }})
                    </span>
                    <span v-else class="text-[hsl(var(--muted-foreground))]">已配置</span>
                  </template>
                  <span v-else class="text-[hsl(var(--muted-foreground))]">未配置</span>
                </td>
                <td class="px-3 py-2.5 align-middle">
                  <div class="flex items-center justify-end gap-1">
                    <a
                      v-if="isSafeHttpUrl(node.admin_url)"
                      :href="node.admin_url || undefined"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="inline-flex h-7 items-center rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-[11px] hover:bg-[hsl(var(--accent))]"
                      title="打开节点管理台"
                    >
                      <ExternalLink class="h-3 w-3" />
                    </a>
                    <template v-if="canWrite">
                      <Button
                        v-if="node.invalidate_webhook_url"
                        variant="outline"
                        size="sm"
                        class="h-7 px-2 text-[11px]"
                        :disabled="Boolean(testingWebhookIds[node.node_id])"
                        title="探测 Webhook"
                        @click="handleTestWebhook(node)"
                      >
                        <Loader2 v-if="testingWebhookIds[node.node_id]" class="h-3 w-3 animate-spin" />
                        <Radio v-else class="h-3 w-3" />
                      </Button>
                      <Button variant="outline" size="sm" class="h-7 px-2 text-[11px]" @click="openDialog('edit', node)">
                        编辑
                      </Button>
                      <Button variant="outline" size="sm" class="h-7 px-2 text-[11px]" @click="openDialog('rotate_confirm', node)">
                        轮换
                      </Button>
                      <Button
                        variant="outline"
                        size="sm"
                        class="h-7 px-2 text-[11px] text-rose-600 dark:text-rose-400"
                        @click="openDialog('delete', node)"
                      >
                        吊销
                      </Button>
                    </template>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Default Dual-Column Card View -->
        <div v-else class="grid gap-3.5" :class="filteredNodes.length === 1 ? 'grid-cols-1' : 'lg:grid-cols-2'">
          <div
            v-for="node in filteredNodes"
            :key="node.node_id"
            class="flex min-w-0 flex-col gap-3 overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-sm transition-colors hover:border-[hsl(var(--cinema-gold)/0.45)]"
          >
            <!-- Card Header -->
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0 space-y-1.5">
                <div class="flex flex-wrap items-center gap-1.5">
                  <input
                    v-if="canWrite && showFleetToolbar"
                    type="checkbox"
                    class="rounded border-[hsl(var(--border))]"
                    :checked="selectedSet.has(node.node_id)"
                    @change="toggleSelectNode(node.node_id)"
                  />
                  <span class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ node.name }}</span>
                  <span class="pill" :class="onlineBadgeClass(resolveOnlineStatus(node))">
                    <span
                      v-if="resolveOnlineStatus(node) === 'online'"
                      class="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse"
                    />
                    {{ onlineBadgeText(resolveOnlineStatus(node)) }}
                  </span>
                  <span v-if="node.group_name" class="pill pill--muted">
                    {{ node.group_name }}
                  </span>
                  <span
                    class="pill"
                    :class="node.scope === 'stream_headers' ? 'pill--warning' : 'pill--info'"
                  >
                    <ShieldAlert v-if="node.scope === 'stream_headers'" class="h-3 w-3" />
                    {{ node.scope === 'stream_headers' ? '授权上游拉流头' : '仅 302 直链' }}
                  </span>
                  <span
                    v-if="quotaBadgeText(node)"
                    class="pill tabular-nums"
                    :class="node.quota_source === 'disabled' ? 'pill--danger' : 'pill--muted'"
                  >
                    {{ quotaBadgeText(node) }}
                  </span>
                  <span v-if="node.key_rotation_grace_active" class="pill pill--warning">
                    双密钥过渡中
                  </span>
                  <span v-if="node.allowed_drives" class="pill pill--muted font-mono">
                    网盘: {{ node.allowed_drives }}
                  </span>
                  <span v-if="(node.max_resolve_qps || 0) > 0" class="pill pill--muted font-mono">
                    每秒最多 {{ node.max_resolve_qps }} 次
                  </span>
                  <span v-if="hasSecretIssue(node)" class="pill pill--danger">
                    <AlertTriangle class="h-3 w-3" />
                    密钥不可用（请轮换）
                  </span>
                </div>

              <div class="flex items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                <span>ID:</span>
                <code class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[11px] text-[hsl(var(--foreground))]">
                  {{ node.node_id }}
                </code>
                <button
                  type="button"
                  class="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[11px] text-[hsl(var(--primary))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                  title="复制 node_id"
                  @click="copyNodeId(node.node_id)"
                >
                  <Check v-if="copiedNodeId === node.node_id" class="h-3 w-3 text-emerald-500" />
                  <Copy v-else class="h-3 w-3" />
                </button>
              </div>
            </div>

            <div v-if="canWrite" class="flex shrink-0 items-center gap-1.5" title="快速启用/停用">
              <ToggleSwitch
                :model-value="node.enabled"
                :disabled="Boolean(togglingIds[node.node_id])"
                @update:model-value="handleToggleEnabled(node, $event)"
              />
            </div>
          </div>

          <!-- Live Heartbeat Telemetry Strip (when reported by edge-v1.1 node) -->
          <div
            v-if="node.heartbeat_meta"
            class="flex flex-wrap items-center gap-1.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-2.5 py-2 text-[11px]"
          >
            <Activity class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))]" />
            <span
              v-if="node.heartbeat_meta.agent_version"
              class="rounded-md bg-[hsl(var(--background)/0.85)] px-1.5 py-0.5 font-mono text-[hsl(var(--foreground))]"
            >
              v{{ node.heartbeat_meta.agent_version.replace(/^v/i, '') }}
            </span>
            <span class="rounded-md bg-[hsl(var(--background)/0.85)] px-1.5 py-0.5 font-mono text-[hsl(var(--foreground))]">
              会话 {{ node.heartbeat_meta.active_sessions ?? 0 }}
              <span class="text-[hsl(var(--muted-foreground))]">({{ node.heartbeat_meta.active_302_sessions ?? 0 }} 302 / {{ node.heartbeat_meta.active_proxy_sessions ?? 0 }} 反代)</span>
            </span>
            <span class="rounded-md bg-[hsl(var(--background)/0.85)] px-1.5 py-0.5 font-mono text-[hsl(var(--foreground))]">
              {{ Number(node.heartbeat_meta.proxy_mbps || 0).toFixed(1) }} Mbps
            </span>
            <span class="rounded-md bg-[hsl(var(--background)/0.85)] px-1.5 py-0.5 font-mono text-[hsl(var(--foreground))]">
              L1 {{ formatPercent(node.heartbeat_meta.l1_hit_rate) }} · L2 {{ formatPercent(node.heartbeat_meta.l2_hit_rate) }}
            </span>
            <span
              v-if="(node.heartbeat_meta.uptime_sec ?? 0) > 0"
              class="ml-auto font-mono text-[hsl(var(--muted-foreground))]"
            >
              在线 {{ formatUptime(node.heartbeat_meta.uptime_sec) }}
            </span>
          </div>

          <!-- Metadata Details -->
          <div class="space-y-1.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5 text-xs">
            <div class="flex items-start justify-between gap-2">
              <span class="shrink-0 text-[hsl(var(--muted-foreground))]">来源 IP 白名单</span>
              <span class="truncate text-right font-mono text-[11px] text-[hsl(var(--foreground))]" :title="node.allowed_cidrs || '不限制'">
                {{ node.allowed_cidrs || '不限制' }}
              </span>
            </div>
            <div class="flex items-start justify-between gap-2">
              <span class="shrink-0 text-[hsl(var(--muted-foreground))]">失效 Webhook</span>
              <span class="truncate text-right font-mono text-[11px] text-[hsl(var(--foreground))]" :title="node.invalidate_webhook_url || '未配置'">
                {{ node.invalidate_webhook_url || '未配置' }}
              </span>
            </div>
            <div v-if="node.invalidate_webhook_url && node.last_webhook_status" class="flex min-w-0 items-start justify-between gap-2">
              <span class="shrink-0 text-[hsl(var(--muted-foreground))]">最近推送回执</span>
              <span class="min-w-0 flex-1 break-all text-right text-[11px] line-clamp-2" :title="node.last_webhook_error || ''">
                <span
                  v-if="node.last_webhook_status === 'ok'"
                  class="font-medium text-emerald-600 dark:text-emerald-400"
                >
                  正常 · {{ node.last_webhook_latency_ms ?? 0 }}ms
                </span>
                <span
                  v-else
                  class="font-medium text-rose-600 dark:text-rose-400"
                >
                  失败({{ node.consecutive_webhook_failures || 1 }}次) · {{ node.last_webhook_error || '不可达' }}
                </span>
                <span v-if="node.last_webhook_at" class="ml-1 text-[hsl(var(--muted-foreground))]">
                  ({{ formatTs(node.last_webhook_at) }})
                </span>
              </span>
            </div>
            <div class="flex items-start justify-between gap-2">
              <span class="shrink-0 text-[hsl(var(--muted-foreground))]">最近心跳 / IP</span>
              <span class="truncate text-right text-[11px] text-[hsl(var(--foreground))]">
                <template v-if="node.last_heartbeat_at || node.last_seen_at">
                  {{ formatTs(node.last_heartbeat_at || node.last_seen_at) }}
                  <template v-if="node.last_ip"> · <code class="font-mono">{{ node.last_ip }}</code></template>
                </template>
                <template v-else>从未连接</template>
              </span>
            </div>
          </div>

          <!-- Actions -->
          <div class="mt-auto flex flex-wrap items-center justify-end gap-1.5 border-t border-[hsl(var(--border)/0.75)] pt-2.5">
            <a
              v-if="isSafeHttpUrl(node.admin_url)"
              :href="node.admin_url || undefined"
              target="_blank"
              rel="noopener noreferrer"
              class="inline-flex h-7 items-center rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs font-medium text-[hsl(var(--foreground))] transition-colors hover:bg-[hsl(var(--accent))]"
            >
              <ExternalLink class="mr-1 h-3 w-3" />
              管理台
            </a>
            <template v-if="canWrite">
              <Button
                v-if="node.invalidate_webhook_url"
                variant="outline"
                size="sm"
                class="h-7 px-2.5 text-xs"
                :disabled="Boolean(testingWebhookIds[node.node_id])"
                @click="handleTestWebhook(node)"
              >
                <Loader2 v-if="testingWebhookIds[node.node_id]" class="mr-1 h-3 w-3 animate-spin" />
                <Radio v-else class="mr-1 h-3 w-3" />
                测 Webhook
              </Button>
              <Button variant="outline" size="sm" class="h-7 px-2.5 text-xs" @click="openDialog('edit', node)">
                <Pencil class="mr-1 h-3 w-3" />
                编辑
              </Button>
              <Button variant="outline" size="sm" class="h-7 px-2.5 text-xs" @click="openDialog('rotate_confirm', node)">
                <KeyRound class="mr-1 h-3 w-3" />
                轮换密钥
              </Button>
              <Button
                variant="outline"
                size="sm"
                class="h-7 px-2.5 text-xs text-rose-600 hover:text-rose-700 dark:text-rose-400 dark:hover:text-rose-300"
                @click="openDialog('delete', node)"
              >
                <Trash2 class="mr-1 h-3 w-3" />
                吊销
              </Button>
            </template>
          </div>
        </div>
        </div>
      </div>
    </SettingCard>

    <!-- 3. 可折叠接入协议速查（无 Tab 套 Tab） -->
    <SettingCard
      title="协议签名与接入速查（External Edge Protocol v1.2）"
      description="供第三方 Go / Rust / Nginx 网关开发者对照 HMAC-SHA256 签名格式、定时心跳上报、Webhook ping 探活与 Failover 约定；完整规范见 docs/EXTERNAL_EDGE_PROTOCOL_V1.md。"
      :icon="BookOpen"
    >
      <template #actions>
        <Button variant="outline" size="sm" class="h-8 text-xs" @click="showProtocolGuide = !showProtocolGuide">
          <ChevronUp v-if="showProtocolGuide" class="mr-1 h-3.5 w-3.5" />
          <ChevronDown v-else class="mr-1 h-3.5 w-3.5" />
          {{ showProtocolGuide ? '收起详情' : '展开速查' }}
        </Button>
      </template>

      <div v-if="showProtocolGuide" class="space-y-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
        <div class="grid gap-3 md:grid-cols-2">
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-1.5">
            <div class="font-semibold text-[hsl(var(--foreground))]">HMAC-SHA256 签名请求头</div>
            <ul class="space-y-1 font-mono text-[11px]">
              <li><span class="text-[hsl(var(--foreground))]">X-Edge-Node</span>: edge_xxxxxxxxxxxxxxxxxxxxxxxx</li>
              <li><span class="text-[hsl(var(--foreground))]">X-Edge-Ts</span>: Unix 秒级时间戳（允许 ±60s）</li>
              <li><span class="text-[hsl(var(--foreground))]">X-Edge-Nonce</span>: 16–64 位随机串（120s 防重放）</li>
              <li><span class="text-[hsl(var(--foreground))]">X-Edge-Sig</span>: hex(HMAC-SHA256(secret, canonical))</li>
            </ul>
          </div>

          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-1.5">
            <div class="font-semibold text-[hsl(var(--foreground))]">Canonical String 规范串</div>
            <pre class="overflow-x-auto rounded-lg bg-[hsl(var(--background))] p-2 font-mono text-[11px] text-[hsl(var(--foreground))]">{METHOD}\n{PATH}\n{X-Edge-Ts}\n{X-Edge-Nonce}\n{sha256_hex(raw_body)}</pre>
            <p class="text-[11px]">
              <code class="font-mono">/api/dl2/edge/resolve</code>、<code class="font-mono">/api/dl2/edge/heartbeat</code> 与出站失效 Webhook 共用同一套签名规范。
            </p>
          </div>
        </div>

        <div class="grid gap-3 md:grid-cols-2">
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-1">
            <div class="font-semibold text-[hsl(var(--foreground))]">v1.2 定时心跳与 Webhook 探活</div>
            <p class="text-[11px]">
              边缘节点每 30–60 秒调用 <code class="font-mono">POST /api/dl2/edge/heartbeat</code> 上报策略版本、活跃会话、带宽、解析延迟与 L1/L2 命中率（超过 180 秒静默标为离线，向下兼容 <code class="font-mono">drive="__ping__"</code>）；管理台「测 Webhook」发送 <code class="font-mono">event="ping"</code> 且 <code class="font-mono">clear_all=false</code>，不误清线上缓存。
            </p>
          </div>

          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-1">
            <div class="font-semibold text-[hsl(var(--foreground))]">链接失效时切换账号或网盘</div>
            <p class="text-[11px]">
              播放链接失效、网盘限制访问或服务异常时，如果有其他可用来源，节点可跳过原账号和旧链接，重新获取同一网盘其他账号或其他网盘的播放链接。
            </p>
          </div>
        </div>
      </div>
      <div v-else class="text-xs text-[hsl(var(--muted-foreground))]">
        包含配对交换（<code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">/api/dl2/edge/register</code>）、心跳上报（<code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">/api/dl2/edge/heartbeat</code>）、解析鉴权签名（<code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">X-Edge-*</code>）与 Failover 说明，点击右上角「展开速查」查看。
      </div>
    </SettingCard>

    <!-- Centered .modal-surface Dialog -->
    <EdgeNodeDialog
      :open="dialogState.open"
      :mode="dialogState.mode"
      :node="dialogState.node"
      @close="dialogState.open = false"
      @saved="loadNodes"
    />
  </div>
</template>
