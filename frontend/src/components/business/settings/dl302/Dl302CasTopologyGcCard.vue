<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Eye,
  History,
  Layers,
  RefreshCw,
  Save,
  ShieldCheck,
  Sparkles,
  Trash2,
} from 'lucide-vue-next'
import {
  fetchCasReplicaGcConfig,
  fetchCasReplicaGcHistory,
  fetchCasTopology,
  runCasReplicaGc,
  saveCasReplicaGcConfig,
  type CasReplicaGcAccountPolicy,
  type CasReplicaGcConfig,
  type CasReplicaGcRunResult,
  type CasTopologyNode,
  type CasTopologyResult,
} from '@/api/dl302'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useLicensePolicy } from '@/composables/useLicensePolicy'
import { useToast } from '@/composables/useToast'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { driveTypeLabel } from '@/utils/driveType'

const props = defineProps<{
  canWrite: boolean
}>()

const { toast } = useToast()
const router = useRouter()
const { isPro } = useLicensePolicy()
const canEditCasGc = computed(() => props.canWrite && isPro.value)
const { confirm: confirmDialog } = useConfirmDialog()

const loading = ref(false)
const saving = ref(false)
const runningGc = ref(false)
const loadError = ref('')
const historyOpen = ref(false)

const topology = ref<CasTopologyResult | null>(null)
const gcConfigSnapshot = ref<CasReplicaGcConfig | null>(null)
const historyItems = ref<CasReplicaGcRunResult[]>([])
const lastRunResult = ref<CasReplicaGcRunResult | null>(null)

const form = reactive({
  enabled: false,
  schedule_interval_hours: 6,
  cold_unplayed_days: 30,
  max_cas_space_gb: 0,
  max_drive_usage_pct: 0,
  protect_recent_play_hours: 6,
  protect_hot_play_7d_min_count: 3,
})

const selectedAccountIds = ref<number[]>([])
let activeAbort: AbortController | null = null
let loadSeq = 0

const maxSpaceLimitGb = 1048576

function protectionReason(reason?: string | null) {
  if (reason === 'permanent') return '固定保护禁删'
  return reason && /\p{Script=Han}/u.test(reason) ? reason : '暂不支持自动删源'
}

function roleLabel(role: string): string {
  switch (String(role || '').toLowerCase()) {
    case 'master':
      return '主存号'
    case 'sub_player':
      return '播放子号'
    case 'cas_backup':
      return '跨盘备份号'
    default:
      return '常规号'
  }
}

const nodes = computed<CasTopologyNode[]>(() => topology.value?.nodes || [])

const selectableNodes = computed(() =>
  nodes.value.filter((n) => n.enabled && n.safe_trash_supported),
)

const totalColdReclaimableCount = computed(() =>
  nodes.value.reduce((acc, n) => acc + Number(n.cold_reclaimable_count || 0), 0),
)

const totalColdReclaimableBytes = computed(() =>
  nodes.value.reduce((acc, n) => acc + Number(n.cold_reclaimable_bytes || 0), 0),
)

const effectiveSelectedIds = computed(() => {
  const valid = new Set(selectableNodes.value.map((n) => n.account_id))
  return selectedAccountIds.value.filter((id) => valid.has(id))
})

const allSelectableChecked = computed(() =>
  selectableNodes.value.length > 0 && effectiveSelectedIds.value.length === selectableNodes.value.length,
)

function applyConfigToForm(cfg: CasReplicaGcConfig) {
  form.enabled = cfg.enabled === true
  form.schedule_interval_hours = Number(cfg.schedule_interval_hours ?? 6)
  form.cold_unplayed_days = Number(cfg.cold_unplayed_days ?? 30)
  form.max_cas_space_gb = Number(cfg.max_cas_space_gb ?? 0)
  form.max_drive_usage_pct = Number(cfg.max_drive_usage_pct ?? 0)
  form.protect_recent_play_hours = Math.max(6, Number(cfg.protect_recent_play_hours ?? 6))
  form.protect_hot_play_7d_min_count = Math.max(1, Number(cfg.protect_hot_play_7d_min_count ?? 3))
}

function hydrateSelectionFromNodes(nodeList: CasTopologyNode[], cfg: CasReplicaGcConfig | null) {
  const perAccount = cfg?.per_account_policies || {}
  selectedAccountIds.value = nodeList
    .filter((n) => {
      if (!n.enabled || !n.safe_trash_supported) return false
      const explicit = perAccount[String(n.account_id)]
      if (explicit && typeof explicit.enabled === 'boolean') return explicit.enabled
      return n.effective_gc_policy?.enabled !== false
    })
    .map((n) => n.account_id)
}

function toggleAccount(accountId: number) {
  const idx = selectedAccountIds.value.indexOf(accountId)
  if (idx >= 0) {
    selectedAccountIds.value = selectedAccountIds.value.filter((id) => id !== accountId)
  } else {
    selectedAccountIds.value = [...selectedAccountIds.value, accountId]
  }
}

function toggleSelectAll() {
  if (allSelectableChecked.value) {
    selectedAccountIds.value = []
  } else {
    selectedAccountIds.value = selectableNodes.value.map((n) => n.account_id)
  }
}

async function loadAll(options?: { keepSelection?: boolean }) {
  if (activeAbort) {
    activeAbort.abort()
    activeAbort = null
  }
  const ctrl = new AbortController()
  activeAbort = ctrl
  const seq = ++loadSeq
  loading.value = true
  loadError.value = ''
  try {
    const [topoRes, cfgRes, histRes] = await Promise.all([
      fetchCasTopology(ctrl.signal),
      fetchCasReplicaGcConfig(ctrl.signal),
      fetchCasReplicaGcHistory(20, ctrl.signal),
    ])
    if (ctrl.signal.aborted || seq !== loadSeq) return
    topology.value = topoRes
    gcConfigSnapshot.value = cfgRes
    applyConfigToForm(cfgRes)
    if (!options?.keepSelection) {
      hydrateSelectionFromNodes(topoRes.nodes || [], cfgRes)
    }
    historyItems.value = Array.isArray(histRes.items) ? histRes.items : []
  } catch (err) {
    if (ctrl.signal.aborted || seq !== loadSeq) return
    loadError.value = extractErrorMessage(err, '读取容灾拓扑与瘦身策略失败')
  } finally {
    if (activeAbort === ctrl) activeAbort = null
    if (seq === loadSeq) loading.value = false
  }
}

function buildConfigPayload(): Partial<CasReplicaGcConfig> | null {
  const intervalHours = Math.round(Number(form.schedule_interval_hours))
  const coldDays = Math.round(Number(form.cold_unplayed_days))
  const maxSpaceGb = String(form.max_cas_space_gb).trim() ? Number(form.max_cas_space_gb) : NaN
  const usagePct = Math.round(Number(form.max_drive_usage_pct))
  const recentHours = Math.round(Number(form.protect_recent_play_hours))
  const hotCount = Math.round(Number(form.protect_hot_play_7d_min_count))

  if (!Number.isFinite(intervalHours) || intervalHours < 1 || intervalHours > 168) {
    toast.error('定时检查周期需为 1 至 168 之间的整数小时')
    return null
  }
  if (!Number.isFinite(coldDays) || coldDays < 0 || coldDays > 3650) {
    toast.error('冷门未播天数需为 0 至 3650 之间的整数')
    return null
  }
  if (!Number.isInteger(maxSpaceGb) || maxSpaceGb < 0 || maxSpaceGb > maxSpaceLimitGb) {
    toast.error(`单目标盘空间上限需为 0 至 ${maxSpaceLimitGb} 之间的整数`)
    return null
  }
  if (!Number.isFinite(usagePct) || (usagePct !== 0 && (usagePct < 50 || usagePct > 98))) {
    toast.error('整盘水位上限应填写 0（不限）或 50 至 98 之间的整数百分比')
    return null
  }
  if (!Number.isFinite(recentHours) || recentHours < 6) {
    toast.error('近期播放保护窗口至少为 6 小时')
    return null
  }
  if (!Number.isFinite(hotCount) || hotCount < 1) {
    toast.error('近 7 天热门保护播次至少为 1 次')
    return null
  }

  const existingPolicies = gcConfigSnapshot.value?.per_account_policies || {}
  const nextPolicies: Record<string, CasReplicaGcAccountPolicy> = {}
  for (const [k, v] of Object.entries(existingPolicies)) {
    nextPolicies[k] = { ...v }
  }
  const checkedSet = new Set(effectiveSelectedIds.value)
  for (const node of selectableNodes.value) {
    const key = String(node.account_id)
    nextPolicies[key] = {
      ...(nextPolicies[key] || {}),
      enabled: checkedSet.has(node.account_id),
    }
  }

  return {
    enabled: Boolean(form.enabled),
    schedule_interval_hours: intervalHours,
    cold_unplayed_days: coldDays,
    max_cas_space_gb: maxSpaceGb,
    max_drive_usage_pct: usagePct,
    protect_recent_play_hours: recentHours,
    protect_hot_play_7d_min_count: hotCount,
    per_account_policies: nextPolicies,
  }
}

async function handleSaveConfig() {
  if (!canEditCasGc.value || saving.value) return
  const payload = buildConfigPayload()
  if (!payload) return
  saving.value = true
  try {
    const saved = await saveCasReplicaGcConfig(payload)
    gcConfigSnapshot.value = saved
    applyConfigToForm(saved)
    toast.success('CAS 定时与自定义瘦身策略已保存')
    await loadAll({ keepSelection: true })
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存瘦身策略失败'))
  } finally {
    saving.value = false
  }
}

async function handleRunGc(isPreview: boolean) {
  if (!canEditCasGc.value || runningGc.value) return
  const targets = effectiveSelectedIds.value
  if (targets.length === 0) {
    toast.info('请先在上方拓扑表中至少勾选 1 个支持安全回收的目标盘')
    return
  }
  if (!isPreview) {
    const ok = await confirmDialog({
      title: '确认清理其他网盘中不常看的影片备份？',
      description: `将按当前设置清理所选 ${targets.length} 个网盘中由系统管理的冷门影片备份和旧版残留文件。保留恢复清单和主盘原片，跳过正在播放的影片和热门影片。`,
      confirmText: '确认清理',
      cancelText: '取消',
      variant: 'destructive',
    })
    if (!ok || !canEditCasGc.value) return
  }
  const coldDays = Math.round(Number(form.cold_unplayed_days))
  runningGc.value = true
  try {
    const res = await runCasReplicaGc({
      dry_run: isPreview,
      target_account_ids: targets,
      override_cold_days: Number.isFinite(coldDays) && coldDays >= 0 && coldDays <= 3650 ? coldDays : null,
      limit: 500,
    })
    lastRunResult.value = res
    if (isPreview) {
      toast.info(
        `预演完成：命中 ${res.candidate_count} 个可回收副本，预计释放 ${formatBytes(res.reclaimable_bytes)}（未执行真实删除）`,
      )
    } else if (res.failed_count > 0) {
      toast.info(
        `瘦身部分完成：已清理 ${res.deleted_count} 个副本（释放 ${formatBytes(res.freed_bytes)}），失败 ${res.failed_count} 项`,
      )
    } else {
      toast.success(
        `瘦身完成：已清理 ${res.deleted_count} 个副本，释放 ${formatBytes(res.freed_bytes)}，转为休眠清单 ${res.dormant_count} 份`,
      )
    }
    await loadAll({ keepSelection: true })
  } catch (err) {
    toast.error(extractErrorMessage(err, isPreview ? '预演瘦身计划失败' : '执行副本瘦身失败'))
  } finally {
    runningGc.value = false
  }
}

onMounted(() => {
  void loadAll()
})

onBeforeUnmount(() => {
  if (activeAbort) {
    activeAbort.abort()
    activeAbort = null
  }
})
</script>

<template>
  <SettingCard
    data-testid="cas-topology-gc-card"
    title="CAS 2.0 容灾拓扑与自动瘦身"
    description="查看全盘容灾副本分布，按冷门天数、单盘上限或整盘水位定时回收受管副本与 /cas/_legacy_casx 历史残留"
    :icon="Layers"
  >
    <template #actions>
      <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="loading" @click="loadAll({ keepSelection: true })">
        <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
        刷新拓扑
      </Button>
    </template>

    <div class="space-y-4 text-xs">
      <!-- 安全承诺横幅 -->
      <div class="flex items-start gap-2.5 rounded-xl border border-emerald-500/30 bg-emerald-500/[0.06] px-3.5 py-2.5 text-emerald-800 dark:text-emerald-200">
        <ShieldCheck class="mt-0.5 h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
        <p class="leading-relaxed">
          <b class="font-semibold">安全保障：</b>
          保留 <code>.cas</code> 清单随时零流量复活、绝不碰主盘原片、自动保护正在播放与近 7 天热门影片；同时覆盖 <code>/cas/_legacy_casx</code> 与全部受管秒传副本。
        </p>
      </div>

      <div
        v-if="loadError"
        class="flex items-center gap-2 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-amber-800 dark:text-amber-200"
      >
        <AlertTriangle class="h-4 w-4 shrink-0" />
        <span>{{ loadError }}</span>
      </div>

      <!-- 顶部 4 格拓扑汇总 -->
      <div v-if="topology" class="grid grid-cols-2 gap-2.5 lg:grid-cols-4">
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">容灾清单（多源 / 单源 / 休眠）</div>
          <div class="mt-1 text-sm font-semibold tabular-nums text-[hsl(var(--foreground))]">
            {{ topology.summary.total_manifests }} 份
          </div>
          <div class="mt-0.5 text-[10.5px] tabular-nums text-[hsl(var(--muted-foreground))]">
            多源 {{ topology.summary.active_multi_source_count }} · 单源 {{ topology.summary.single_source_count }} · 休眠可复活 {{ topology.summary.dormant_resurrectable_count }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">全部受管秒传副本</div>
          <div class="mt-1 text-sm font-semibold tabular-nums text-[hsl(var(--foreground))]">
            {{ topology.summary.total_managed_replicas }} 个 · {{ formatBytes(topology.summary.total_managed_bytes) }}
          </div>
          <div class="mt-0.5 text-[10.5px] text-[hsl(var(--muted-foreground))]">已纳入安全校验台账</div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">/cas/_legacy_casx 残留</div>
          <div class="mt-1 text-sm font-semibold tabular-nums text-amber-700 dark:text-amber-300">
            {{ topology.summary.legacy_casx_replicas }} 个 · {{ formatBytes(topology.summary.legacy_casx_bytes) }}
          </div>
          <div class="mt-0.5 text-[10.5px] text-[hsl(var(--muted-foreground))]">随瘦身策略统一安全清理</div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">当前可回收冷门副本</div>
          <div class="mt-1 text-sm font-semibold tabular-nums text-emerald-700 dark:text-emerald-300">
            {{ totalColdReclaimableCount }} 个 · {{ formatBytes(totalColdReclaimableBytes) }}
          </div>
          <div class="mt-0.5 text-[10.5px] text-[hsl(var(--muted-foreground))]">
            已选 {{ effectiveSelectedIds.length }} / {{ selectableNodes.length }} 个目标盘
          </div>
        </div>
      </div>

      <!-- 各目标盘拓扑分布与勾选表（宽表独立 overflow-x-auto，禁与 overflow-hidden 同层） -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border)/0.7)] px-3.5 py-2.5">
          <div class="font-medium text-[hsl(var(--foreground))]">目标盘副本分布与回收范围</div>
          <button
            v-if="selectableNodes.length > 0"
            type="button"
            class="cursor-pointer text-[11px] font-medium text-[hsl(var(--primary))] enabled:hover:underline disabled:cursor-not-allowed disabled:opacity-50"
            :disabled="!canEditCasGc"
            @click="toggleSelectAll"
          >
            {{ allSelectableChecked ? '取消全选' : '全选支持安全回收的目标盘' }}
          </button>
        </div>
        <div class="overflow-x-auto">
          <table class="w-full min-w-[640px] text-left text-xs">
            <thead class="border-b border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.3)] text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="w-10 px-3 py-2 text-center">选定</th>
                <th class="px-3 py-2 font-medium">目标账号 / 网盘</th>
                <th class="px-3 py-2 font-medium">受管副本占空</th>
                <th class="px-3 py-2 font-medium">_legacy_casx</th>
                <th class="px-3 py-2 font-medium">整盘水位</th>
                <th class="px-3 py-2 font-medium">冷门可回收</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border)/0.5)]">
              <tr v-if="!nodes.length">
                <td colspan="6" class="px-3 py-6 text-center text-[hsl(var(--muted-foreground))]">
                  {{ loading ? '正在扫描容灾拓扑...' : '暂无已纳管的网盘账号节点' }}
                </td>
              </tr>
              <tr v-for="node in nodes" :key="node.account_id" class="hover:bg-[hsl(var(--muted)/0.25)]">
                <td class="px-3 py-2 text-center">
                  <input
                    type="checkbox"
                    class="rounded cursor-pointer disabled:cursor-not-allowed"
                    :aria-label="`选择目标盘 ${node.account_name}`"
                    :checked="effectiveSelectedIds.includes(node.account_id)"
                    :disabled="!canEditCasGc || !node.enabled || !node.safe_trash_supported"
                    @change="toggleAccount(node.account_id)"
                  />
                </td>
                <td class="px-3 py-2">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span class="font-medium text-[hsl(var(--foreground))]">{{ node.account_name }}</span>
                    <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px]">
                      {{ driveTypeLabel(node.drive_type) }}
                    </span>
                    <span class="rounded bg-[hsl(var(--primary)/0.1)] px-1.5 py-0.5 text-[10px] text-[hsl(var(--primary))]">
                      {{ roleLabel(node.account_role) }}
                    </span>
                  </div>
                  <div v-if="!node.safe_trash_supported" class="mt-0.5 text-[10.5px] text-amber-700 dark:text-amber-300">
                    已保护禁删：{{ protectionReason(node.blocked_delete_reason) }}
                  </div>
                </td>
                <td class="px-3 py-2 tabular-nums">
                  {{ node.cas_replica_count }} 个 · {{ formatBytes(node.cas_bytes) }}
                </td>
                <td class="px-3 py-2 tabular-nums text-[hsl(var(--muted-foreground))]">
                  {{ node.legacy_casx_count }} 个 · {{ formatBytes(node.legacy_casx_bytes) }}
                </td>
                <td class="px-3 py-2 tabular-nums">
                  <template v-if="node.drive_usage_pct !== null">
                    <span :class="node.drive_usage_pct >= 85 ? 'font-semibold text-amber-600 dark:text-amber-300' : ''">
                      {{ node.drive_usage_pct.toFixed(1) }}%
                    </span>
                  </template>
                  <span v-else class="text-[hsl(var(--muted-foreground))]">未知</span>
                </td>
                <td class="px-3 py-2 tabular-nums">
                  <span :class="node.cold_reclaimable_count > 0 ? 'font-medium text-emerald-700 dark:text-emerald-300' : 'text-[hsl(var(--muted-foreground))]'">
                    {{ node.cold_reclaimable_count }} 个 · {{ formatBytes(node.cold_reclaimable_bytes) }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- 自定义定时回收策略配置 -->
      <div class="space-y-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3.5">
        <h4 class="flex items-center gap-2 text-sm font-semibold">
          冷门副本自动回收策略与执行
          <span class="rounded-full border border-[#E5B869]/60 bg-[#E5B869]/15 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:text-[#E5B869]">Pro</span>
        </h4>
        <div v-if="!isPro" class="flex flex-wrap items-center gap-3 rounded-xl border border-[#E5B869]/40 bg-amber-500/[0.06] px-3.5 py-2.5 text-xs text-amber-900 dark:text-amber-200">
          <p class="min-w-48 flex-1 leading-relaxed">冷门副本定时回收与水位治理需要 Pro。标准版可随时查看上方副本分布，或在「CAS 资产管理」中手动清理。</p>
          <Button size="sm" variant="outline" class="border-[#E5B869]/60 text-xs" @click="router.push({ path: '/settings', query: { section: 'license' } })">
            前往激活 Pro
          </Button>
        </div>
        <div class="flex items-start justify-between gap-4">
          <div class="min-w-0">
            <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用定时自动瘦身</div>
            <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
              按下方策略定期对上方勾选的目标盘自动清理过期副本，释放空间同时完整保留 <code>.cas</code> 复活清单。
            </p>
          </div>
          <ToggleSwitch v-model="form.enabled" aria-label="启用定时自动瘦身" :disabled="!canEditCasGc" />
        </div>

        <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <div>
            <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">定时检查周期（小时，1–168）</label>
            <Input v-model.number="form.schedule_interval_hours" type="number" min="1" max="168" class="h-8 text-xs" :disabled="!canEditCasGc" />
          </div>
          <div>
            <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">冷门未播天数（0 = 不按天触发）</label>
            <Input v-model.number="form.cold_unplayed_days" type="number" min="0" max="3650" class="h-8 text-xs" :disabled="!canEditCasGc" />
          </div>
          <div>
            <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单目标盘空间上限 GB（0 = 不限）</label>
            <Input v-model.number="form.max_cas_space_gb" type="number" min="0" :max="maxSpaceLimitGb" step="1" class="h-8 text-xs" :disabled="!canEditCasGc" />
          </div>
          <div>
            <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">整盘水位上限 %（0 = 不限，或 50–98）</label>
            <Input v-model.number="form.max_drive_usage_pct" type="number" min="0" max="98" class="h-8 text-xs" :disabled="!canEditCasGc" />
          </div>
          <div>
            <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">近期播放保护（小时，≥6）</label>
            <Input v-model.number="form.protect_recent_play_hours" type="number" min="6" max="87600" class="h-8 text-xs" :disabled="!canEditCasGc" />
          </div>
          <div>
            <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">近 7 天热门保护播次（≥1）</label>
            <Input v-model.number="form.protect_hot_play_7d_min_count" type="number" min="1" max="1000000" class="h-8 text-xs" :disabled="!canEditCasGc" />
          </div>
        </div>
      </div>

      <!-- 本次预演 / 执行结果反馈 -->
      <div
        v-if="lastRunResult"
        data-testid="cas-gc-last-result"
        class="rounded-xl border border-sky-500/35 bg-sky-500/[0.07] p-3 space-y-1.5"
      >
        <div class="flex flex-wrap items-center justify-between gap-2 font-medium text-[hsl(var(--foreground))]">
          <span class="inline-flex items-center gap-1.5">
            <Sparkles class="h-3.5 w-3.5 text-sky-600 dark:text-sky-300" />
            {{ lastRunResult.dry_run ? '瘦身预演结果（未执行真实删除）' : '本次副本瘦身执行结果' }}
          </span>
          <span class="text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
            {{ lastRunResult.ts ? formatTime(lastRunResult.ts) : '' }}
          </span>
        </div>
        <div class="flex flex-wrap gap-x-4 gap-y-1 text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
          <span>候选 {{ lastRunResult.candidate_count }} 个（预计 {{ formatBytes(lastRunResult.reclaimable_bytes) }}）</span>
          <span v-if="!lastRunResult.dry_run" class="font-medium text-emerald-700 dark:text-emerald-300">
            已清理 {{ lastRunResult.deleted_count }} 个（释放 {{ formatBytes(lastRunResult.freed_bytes) }}）
          </span>
          <span>转休眠清单 {{ lastRunResult.dormant_count }} 份</span>
          <span>受保护跳过 {{ lastRunResult.skipped_protected + lastRunResult.skipped_hot + lastRunResult.skipped_lease }} 个</span>
          <span v-if="lastRunResult.failed_count > 0" class="text-rose-600 dark:text-rose-300">
            失败 {{ lastRunResult.failed_count }} 项
          </span>
        </div>
      </div>

      <!-- 最近清理记录折叠区 -->
      <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.15)]">
        <button
          type="button"
          class="flex w-full items-center justify-between gap-2 px-3.5 py-2 text-left text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer"
          @click="historyOpen = !historyOpen"
        >
          <span class="inline-flex items-center gap-1.5">
            <History class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            最近瘦身与预演记录（{{ historyItems.length }} 条）
          </span>
          <ChevronDown v-if="historyOpen" class="h-3.5 w-3.5" />
          <ChevronRight v-else class="h-3.5 w-3.5" />
        </button>
        <div v-if="historyOpen" class="border-t border-[hsl(var(--border)/0.6)] p-3">
          <div v-if="!historyItems.length" class="text-center text-[11px] text-[hsl(var(--muted-foreground))]">
            暂无瘦身记录
          </div>
          <div v-else class="overflow-x-auto">
            <table class="w-full min-w-[640px] text-left text-[11px]">
              <thead class="border-b border-[hsl(var(--border)/0.6)] text-[hsl(var(--muted-foreground))]">
                <tr>
                  <th class="px-2 py-1.5 font-medium">时间</th>
                  <th class="px-2 py-1.5 font-medium">方式</th>
                  <th class="px-2 py-1.5 font-medium">候选 / 清理</th>
                  <th class="px-2 py-1.5 font-medium">释放空间</th>
                  <th class="px-2 py-1.5 font-medium">休眠清单</th>
                  <th class="px-2 py-1.5 font-medium">状态</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-[hsl(var(--border)/0.45)] tabular-nums">
                <tr v-for="(row, idx) in historyItems" :key="`${row.ts}-${idx}`">
                  <td class="px-2 py-1.5">{{ row.ts ? formatTime(row.ts) : '-' }}</td>
                  <td class="px-2 py-1.5">
                    {{ row.trigger === 'scheduled' ? '定时' : '手动' }} · {{ row.dry_run ? '预演' : '执行' }}
                  </td>
                  <td class="px-2 py-1.5">{{ row.candidate_count }} / {{ row.deleted_count }}</td>
                  <td class="px-2 py-1.5">{{ formatBytes(row.dry_run ? row.reclaimable_bytes : row.freed_bytes) }}</td>
                  <td class="px-2 py-1.5">{{ row.dormant_count }}</td>
                  <td class="px-2 py-1.5">
                    <span :class="row.ok ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-300'">
                      {{ row.ok ? '正常' : `异常(${row.failed_count})` }}
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="flex flex-wrap items-center gap-2">
        <Button size="sm" :disabled="!canEditCasGc || saving" @click="handleSaveConfig">
          <Save class="mr-1 h-4 w-4" />
          {{ saving ? '保存中...' : '保存瘦身策略' }}
        </Button>
        <Button
          size="sm"
          variant="outline"
          :disabled="!canEditCasGc || runningGc || effectiveSelectedIds.length === 0"
          @click="handleRunGc(true)"
        >
          <Eye class="mr-1 h-3.5 w-3.5" />
          {{ runningGc ? '处理中...' : '预演瘦身计划' }}
        </Button>
        <Button
          size="sm"
          variant="outline"
          class="border-amber-500/45 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
          :disabled="!canEditCasGc || runningGc || effectiveSelectedIds.length === 0"
          @click="handleRunGc(false)"
        >
          <Trash2 class="mr-1 h-3.5 w-3.5" />
          一键执行瘦身
        </Button>
        <span v-if="selectableNodes.length > 0 && effectiveSelectedIds.length === 0" class="text-[11px] text-amber-600 dark:text-amber-300">
          请先勾选至少 1 个目标盘
        </span>
      </div>
    </template>
  </SettingCard>
</template>
