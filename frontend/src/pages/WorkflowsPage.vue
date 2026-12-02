<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  Bell,
  BookmarkPlus,
  Clock,
  Code2,
  Copy,
  Database,
  Film,
  FolderSync,
  HardDrive,
  History,
  Info,
  KeyRound,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Square,
  Trash2,
  Tv,
  Webhook,
  Workflow as WorkflowIcon,
  Zap,
} from 'lucide-vue-next'

import {
  checkWorkflowConflicts,
  cloneWorkflow,
  createWorkflow,
  deleteWorkflow,
  fetchWorkflowModules,
  fetchWorkflowRunDetail,
  fetchWorkflowRuns,
  fetchWorkflows,
  rotateWorkflowWebhookToken,
  runWorkflowNow,
  stopWorkflowNow,
  updateWorkflow,
  type WorkflowConflict,
  type WorkflowItem,
  type WorkflowModuleMeta,
  type WorkflowOnFailure,
  type WorkflowRun,
  type WorkflowRunDetail,
  type WorkflowStepConfig,
  type WorkflowTriggerType,
} from '@/api/workflows'
import { createItemTemplate } from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { useToast } from '@/composables/useToast'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

type EditableStep = {
  module: string
  name: string
  enabled: boolean
  // 结构化可视化表单字段（按模块自动映射到 config）
  idsText: string
  mode: string
  skipPostActions: boolean
  savepath: string
  dirPrefix: string
  pathsText: string
  refreshIndexFirst: boolean
  downloadImages: boolean
  downloadEpisodeThumbs: boolean
  notifyTitle: string
  // 高级自定义 JSON（可选覆盖）
  showRawJson: boolean
  rawJsonText: string
}

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const { toast } = useToast()

const loading = ref(false)
const modules = ref<WorkflowModuleMeta[]>([])
const workflows = ref<WorkflowItem[]>([])
const runningId = ref<number | null>(null)

// 编辑器弹窗
const editorOpen = ref(false)
const editingId = ref<number | null>(null)
const saving = ref(false)
const newStepModule = ref('monitor_organize')
const selectedStepIdx = ref<number>(0)

const form = reactive<{
  name: string
  description: string
  enabled: boolean
  trigger_type: WorkflowTriggerType
  crontab: string
  timezone: string
  hook_require_new_files: boolean
  on_failure: WorkflowOnFailure
  steps: EditableStep[]
}>({
  name: '',
  description: '',
  enabled: true,
  trigger_type: 'manual',
  crontab: '0 */2 * * *',
  timezone: 'Asia/Shanghai',
  hook_require_new_files: true,
  on_failure: 'stop',
  steps: [],
})

// 运行历史弹窗
const historyOpen = ref(false)
const historyWorkflow = ref<WorkflowItem | null>(null)
const runs = ref<WorkflowRun[]>([])
const selectedRun = ref<WorkflowRunDetail | null>(null)

// Webhook 一次性密钥弹窗
const tokenModal = reactive({ open: false, token: '', path: '' })

const moduleLabelMap = computed(() => {
  const m: Record<string, string> = {}
  for (const item of modules.value) m[item.key] = item.label
  return m
})

const moduleDescMap = computed(() => {
  const m: Record<string, string> = {}
  for (const item of modules.value) m[item.key] = item.description
  return m
})

const triggerLabels: Record<string, string> = {
  cron: '定时 Cron',
  drama_hook: '追剧钩子',
  webhook: 'Webhook',
  manual: '手动触发',
}

function moduleIcon(mod: string) {
  switch (mod) {
    case 'drama_tasks':
      return Film
    case 'sync_tasks':
      return FolderSync
    case 'monitor_organize':
      return Sparkles
    case 'refresh_cache':
      return Database
    case 'cas_generate':
    case 'strm_generate':
      return HardDrive
    case 'strm_scrape':
      return Tv
    case 'media_refresh':
      return RefreshCw
    case 'notify':
      return Bell
    default:
      return Zap
  }
}

function triggerIcon(t: string) {
  if (t === 'cron') return Clock
  if (t === 'webhook') return Webhook
  return Zap
}

function parseIntListText(raw: string): number[] {
  return raw
    .split(/[,，\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isInteger(n) && n > 0)
}

function parsePathsText(raw: string): string[] {
  return raw
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean)
}

function configToEditableStep(s: WorkflowStepConfig): EditableStep {
  const cfg = (s.config || {}) as Record<string, any>
  const ids =
    cfg.task_ids || cfg.sync_task_ids || cfg.account_ids || cfg.target_ids || []
  const paths = Array.isArray(cfg.paths) ? cfg.paths : []
  return {
    module: s.module,
    name: s.name || moduleLabelMap.value[s.module] || s.module,
    enabled: s.enabled !== false,
    idsText: Array.isArray(ids) ? ids.join(', ') : '',
    mode:
      s.module === 'monitor_organize'
        ? String(cfg.mode || 'apply')
        : s.module === 'strm_scrape'
          ? String(cfg.mode || 'missing_only')
          : '',
    skipPostActions: Boolean(cfg.skip_post_actions),
    savepath: String(cfg.savepath || '/'),
    dirPrefix: String(cfg.dir_prefix || ''),
    pathsText: paths.join('\n'),
    refreshIndexFirst: cfg.refresh_index_first !== false,
    downloadImages: cfg.download_images !== false,
    downloadEpisodeThumbs: Boolean(cfg.download_episode_thumbs),
    notifyTitle: String(cfg.title || ''),
    showRawJson: false,
    rawJsonText: JSON.stringify(cfg, null, 2),
  }
}

function editableStepToConfig(st: EditableStep): Record<string, unknown> {
  if (st.showRawJson && st.rawJsonText.trim()) {
    const obj = JSON.parse(st.rawJsonText)
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
      throw new Error('高级 JSON 必须是对象')
    }
    return obj as Record<string, unknown>
  }
  const cfg: Record<string, unknown> = {}
  const ids = parseIntListText(st.idsText)
  const paths = parsePathsText(st.pathsText)
  switch (st.module) {
    case 'drama_tasks':
      if (ids.length) cfg.task_ids = ids
      break
    case 'sync_tasks':
      if (ids.length) cfg.sync_task_ids = ids
      break
    case 'monitor_organize':
      if (ids.length) cfg.task_ids = ids
      cfg.mode = st.mode === 'plan' ? 'plan' : 'apply'
      if (st.skipPostActions) cfg.skip_post_actions = true
      break
    case 'refresh_cache':
      if (ids.length) cfg.account_ids = ids
      if (st.savepath.trim()) cfg.savepath = st.savepath.trim()
      break
    case 'cas_generate':
      if (ids.length) cfg.account_ids = ids
      break
    case 'strm_generate':
      if (paths.length) cfg.paths = paths
      break
    case 'strm_scrape':
      if (st.dirPrefix.trim()) cfg.dir_prefix = st.dirPrefix.trim()
      cfg.mode = st.mode === 'overwrite' ? 'overwrite' : 'missing_only'
      cfg.refresh_index_first = st.refreshIndexFirst
      cfg.download_images = st.downloadImages
      cfg.download_episode_thumbs = st.downloadEpisodeThumbs
      break
    case 'media_refresh':
      if (ids.length) cfg.target_ids = ids
      if (paths.length) cfg.paths = paths
      break
    case 'notify':
      if (st.notifyTitle.trim()) cfg.title = st.notifyTitle.trim()
      break
  }
  return cfg
}

function stepSummaryBadge(st: EditableStep): string {
  if (st.module === 'monitor_organize') {
    const base = st.mode === 'plan' ? '仅试运行' : '真实整理'
    return st.skipPostActions ? `${base} · 接管后置` : base
  }
  if (st.module === 'strm_scrape') return st.mode === 'overwrite' ? '全量覆盖' : '仅补缺失'
  if (st.module === 'refresh_cache') return st.savepath.trim() || '/'
  if (st.module === 'notify') return st.notifyTitle.trim() || '默认汇总'
  if (st.idsText.trim()) return `指定 #${st.idsText.trim()}`
  if (st.pathsText.trim()) return `${parsePathsText(st.pathsText).length} 个目录`
  return '全部启用 / 承接上游'
}

function toggleStepRawJson(st: EditableStep) {
  if (!st.showRawJson) {
    try {
      st.rawJsonText = JSON.stringify(editableStepToConfig(st), null, 2)
    } catch {
      st.rawJsonText = '{}'
    }
    st.showRawJson = true
  } else {
    try {
      const parsed = JSON.parse(st.rawJsonText || '{}')
      const updated = configToEditableStep({ module: st.module, name: st.name, enabled: st.enabled, config: parsed })
      Object.assign(st, updated, { showRawJson: false })
    } catch {
      toast.error('JSON 格式有误，请修正后再切换回可视化表单')
    }
  }
}

const currentStep = computed<EditableStep | null>(() => {
  if (!form.steps.length) return null
  const idx = Math.max(0, Math.min(selectedStepIdx.value, form.steps.length - 1))
  return form.steps[idx] || null
})

// 实时可视化防呆校验提示（与后端 6 条校验规则对齐）
const validationWarnings = computed<string[]>(() => {
  const warns: string[] = []
  if (form.steps.length > 20) warns.push('步骤数超过上限（最多 20 步）')
  let prevSig = ''
  let hasCloudStep = false
  form.steps.forEach((st, idx) => {
    if (!st.enabled) return
    if (form.trigger_type === 'drama_hook' && st.module === 'drama_tasks') {
      warns.push(`第 ${idx + 1} 步：追剧钩子禁止包含「追剧任务」，否则会形成循环触发`)
    }
    try {
      const sig = `${st.module}:${JSON.stringify(editableStepToConfig(st))}`
      if (prevSig && sig === prevSig) {
        warns.push(`第 ${idx + 1} 步与上一步模块和配置完全重复，建议合并或删除`)
      }
      prevSig = sig
    } catch {
      warns.push(`第 ${idx + 1} 步高级 JSON 格式无效`)
    }
    if (['drama_tasks', 'sync_tasks', 'monitor_organize', 'refresh_cache'].includes(st.module)) {
      hasCloudStep = true
    }
  })
  if (form.trigger_type === 'cron' && hasCloudStep) {
    const firstField = (form.crontab || '').trim().split(/\s+/)[0] || ''
    if (firstField === '*' || /^\*\/[1-4]$/.test(firstField)) {
      warns.push('包含网盘/整理步骤的 Cron 间隔不得小于 5 分钟（如 */10 * * * *）')
    }
  }
  return warns
})

async function loadAll() {
  loading.value = true
  try {
    const [mods, wfs] = await Promise.all([fetchWorkflowModules(), fetchWorkflows()])
    modules.value = mods
    workflows.value = wfs
  } catch (e) {
    toast.error(extractErrorMessage(e, '加载工作流失败'))
  } finally {
    loading.value = false
  }
}

function openCreate() {
  editingId.value = null
  form.name = ''
  form.description = ''
  form.enabled = true
  form.trigger_type = 'manual'
  form.crontab = '0 */2 * * *'
  form.timezone = 'Asia/Shanghai'
  form.hook_require_new_files = true
  form.on_failure = 'stop'
  form.steps = []
  selectedStepIdx.value = 0
  editorOpen.value = true
}

function openEdit(wf: WorkflowItem) {
  editingId.value = wf.id
  form.name = wf.name
  form.description = wf.description || ''
  form.enabled = wf.enabled
  form.trigger_type = wf.trigger_type
  form.crontab = wf.crontab || '0 */2 * * *'
  form.timezone = wf.timezone || 'Asia/Shanghai'
  form.hook_require_new_files = wf.hook_require_new_files
  form.on_failure = wf.on_failure
  form.steps = wf.steps.map(configToEditableStep)
  selectedStepIdx.value = 0
  editorOpen.value = true
}

// v2.38.1: 方案 A —— 实时后端冲突预检（防定时重叠、后置重复、绕过仅计划保护）
const editorConflicts = ref<WorkflowConflict[]>([])
let conflictCheckTimer: ReturnType<typeof setTimeout> | null = null
let conflictCheckSeq = 0

function clearConflictTimer() {
  if (conflictCheckTimer !== null) {
    window.clearTimeout(conflictCheckTimer)
    conflictCheckTimer = null
  }
}

async function runConflictCheckNow() {
  if (!editorOpen.value || !form.steps.length) {
    editorConflicts.value = []
    return
  }
  const parsedSteps: WorkflowStepConfig[] = []
  for (const s of form.steps) {
    try {
      parsedSteps.push({
        module: s.module,
        name: s.name || undefined,
        enabled: s.enabled,
        config: editableStepToConfig(s),
      })
    } catch {
      return
    }
  }
  const seq = ++conflictCheckSeq
  try {
    const res = await checkWorkflowConflicts({
      enabled: form.enabled,
      trigger_type: form.trigger_type,
      crontab: form.trigger_type === 'cron' ? form.crontab.trim() : null,
      steps: parsedSteps,
    })
    if (seq === conflictCheckSeq && editorOpen.value) {
      editorConflicts.value = res
    }
  } catch {
    // 忽略瞬态预检异常，不阻断编辑
  }
}

function scheduleConflictCheck() {
  clearConflictTimer()
  if (!editorOpen.value) {
    editorConflicts.value = []
    return
  }
  conflictCheckTimer = window.setTimeout(() => {
    conflictCheckTimer = null
    void runConflictCheckNow()
  }, 300)
}

function enableWorkflowTakeover(stepIndex?: number | null) {
  let changed = false
  form.steps.forEach((st, idx) => {
    if (st.module !== 'monitor_organize' || !st.enabled) return
    if (stepIndex !== undefined && stepIndex !== null && idx !== stepIndex) return
    st.skipPostActions = true
    if (st.showRawJson) {
      try {
        const obj = JSON.parse(st.rawJsonText || '{}')
        if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
          obj.skip_post_actions = true
          st.rawJsonText = JSON.stringify(obj, null, 2)
        }
      } catch {
        // ignore invalid raw json
      }
    }
    changed = true
  })
  if (changed) {
    toast.success('已开启工作流接管：将跳过整理任务自带 STRM / NFO / 刷库 / 通知')
    scheduleConflictCheck()
  }
}

watch(
  () => [editorOpen.value, form.enabled, form.trigger_type, form.crontab, form.steps],
  () => {
    scheduleConflictCheck()
  },
  { deep: true },
)

onBeforeUnmount(clearConflictTimer)

function applyRecommendedPreset() {
  const baseSteps: WorkflowStepConfig[] =
    form.trigger_type === 'drama_hook'
      ? [
          { module: 'monitor_organize', name: '监控整理入库', enabled: true, config: { mode: 'apply', skip_post_actions: true } },
          { module: 'strm_generate', name: '生成 STRM', enabled: true, config: {} },
          { module: 'strm_scrape', name: '补齐 NFO 与海报', enabled: true, config: { mode: 'missing_only', download_images: true } },
          { module: 'media_refresh', name: '刷新 Emby/飞牛', enabled: true, config: {} },
          { module: 'notify', name: '发送汇总通知', enabled: true, config: {} },
        ]
      : [
          { module: 'drama_tasks', name: '执行追剧转存', enabled: true, config: {} },
          { module: 'monitor_organize', name: '监控整理入库', enabled: true, config: { mode: 'apply', skip_post_actions: true } },
          { module: 'strm_generate', name: '生成 STRM', enabled: true, config: {} },
          { module: 'strm_scrape', name: '补齐 NFO 与海报', enabled: true, config: { mode: 'missing_only', download_images: true } },
          { module: 'media_refresh', name: '刷新 Emby/飞牛', enabled: true, config: {} },
          { module: 'notify', name: '发送汇总通知', enabled: true, config: {} },
        ]
  form.steps = baseSteps.map(configToEditableStep)
  selectedStepIdx.value = 0
  if (!form.name.trim()) form.name = '全自动入库流水线'
}

function addStep(modKey?: string) {
  const key = modKey || newStepModule.value || 'media_refresh'
  form.steps.push(
    configToEditableStep({
      module: key,
      name: moduleLabelMap.value[key] || key,
      enabled: true,
      config: {},
    }),
  )
  selectedStepIdx.value = form.steps.length - 1
}

function moveStep(idx: number, delta: number) {
  const target = idx + delta
  if (target < 0 || target >= form.steps.length) return
  const [item] = form.steps.splice(idx, 1)
  form.steps.splice(target, 0, item)
  selectedStepIdx.value = target
}

function removeStep(idx: number) {
  form.steps.splice(idx, 1)
  if (selectedStepIdx.value >= form.steps.length) {
    selectedStepIdx.value = Math.max(0, form.steps.length - 1)
  }
}

async function handleSave() {
  if (!form.name.trim()) return toast.error('请填写工作流名称')
  const parsedSteps: WorkflowStepConfig[] = []
  for (let i = 0; i < form.steps.length; i++) {
    const s = form.steps[i]
    try {
      const cfg = editableStepToConfig(s)
      parsedSteps.push({ module: s.module, name: s.name || undefined, enabled: s.enabled, config: cfg })
    } catch (err: any) {
      return toast.error(`第 ${i + 1} 步参数有误：${err?.message || '格式无效'}`)
    }
  }

  saving.value = true
  try {
    const payload = {
      name: form.name.trim(),
      description: form.description.trim() || null,
      enabled: form.enabled,
      trigger_type: form.trigger_type,
      crontab: form.trigger_type === 'cron' ? form.crontab.trim() : null,
      timezone: form.timezone.trim() || 'Asia/Shanghai',
      hook_require_new_files: form.hook_require_new_files,
      on_failure: form.on_failure,
      steps: parsedSteps,
    }
    if (editingId.value) {
      await updateWorkflow(editingId.value, payload)
      toast.success('工作流已更新')
    } else {
      await createWorkflow(payload)
      toast.success('工作流已创建')
    }
    editorOpen.value = false
    await loadAll()
  } catch (e) {
    toast.error(extractErrorMessage(e, '保存工作流失败'))
  } finally {
    saving.value = false
  }
}

async function handleToggleEnabled(wf: WorkflowItem, val: boolean) {
  try {
    await updateWorkflow(wf.id, { enabled: val })
    wf.enabled = val
    toast.success(`已${val ? '启用' : '停用'}工作流`)
  } catch (e) {
    toast.error(extractErrorMessage(e, '切换状态失败'))
  }
}

async function handleRun(wf: WorkflowItem) {
  runningId.value = wf.id
  try {
    const res = await runWorkflowNow(wf.id)
    toast.success(`执行完成（${res.status}）：${res.summary || ''}`)
    await loadAll()
    historyWorkflow.value = wf
    selectedRun.value = res
    runs.value = await fetchWorkflowRuns(wf.id)
    historyOpen.value = true
  } catch (e) {
    toast.error(extractErrorMessage(e, '运行工作流失败'))
  } finally {
    runningId.value = null
  }
}

async function handleStop(wf: WorkflowItem) {
  const res = await stopWorkflowNow(wf.id)
  if (res.stopped) toast.info('已发送停止信号')
}

async function handleDelete(wf: WorkflowItem) {
  await deleteWorkflow(wf.id)
  toast.success('已删除工作流')
  await loadAll()
}

async function handleClone(wf: WorkflowItem) {
  try {
    const cloned = await cloneWorkflow(wf.id)
    toast.success(`已克隆工作流「${cloned.name}」（默认已停用）`)
    await loadAll()
  } catch (e) {
    toast.error(extractErrorMessage(e, '克隆工作流失败'))
  }
}

async function handleSaveTemplate(wf: WorkflowItem) {
  try {
    const tpl = await createItemTemplate({ from_workflow_id: wf.id })
    toast.success(`已另存为套装模板「${tpl.name}」`, { description: '可在「监控整理 → 任务模板」中批量新建 N 份' })
  } catch (e) {
    toast.error(extractErrorMessage(e, '另存为模板失败'))
  }
}

async function handleRotateToken(wf: WorkflowItem) {
  try {
    const res = await rotateWorkflowWebhookToken(wf.id)
    tokenModal.token = res.webhook_token
    tokenModal.path = res.webhook_path
    tokenModal.open = true
    await loadAll()
  } catch (e) {
    toast.error(extractErrorMessage(e, '生成 Webhook 密钥失败'))
  }
}

async function openHistory(wf: WorkflowItem) {
  historyWorkflow.value = wf
  selectedRun.value = null
  historyOpen.value = true
  try {
    runs.value = await fetchWorkflowRuns(wf.id)
    if (runs.value.length) {
      selectedRun.value = await fetchWorkflowRunDetail(runs.value[0].id)
    }
  } catch (e) {
    toast.error(extractErrorMessage(e, '加载运行历史失败'))
  }
}

async function pickRun(runId: number) {
  selectedRun.value = await fetchWorkflowRunDetail(runId)
}

onMounted(loadAll)
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="工作流编排"
      subtitle="可视化流水线编排 9 大自动化模块，支持定时 / 追剧钩子 / Webhook 触发与多层防循环校验"
      :icon="WorkflowIcon"
    >
      <template #actions>
        <Button variant="outline" size="sm" :disabled="loading" @click="loadAll">
          <RefreshCw class="mr-1.5 h-4 w-4" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
        <Button v-if="canWrite" size="sm" @click="openCreate">
          <Plus class="mr-1.5 h-4 w-4" />
          新建工作流
        </Button>
      </template>
    </PageHeader>

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl space-y-3">
        <!-- v2.38.1: 定位说明横幅（主链路为主、工作流为辅） -->
        <div class="flex items-start gap-2.5 rounded-xl border border-sky-500/30 bg-sky-500/8 px-3.5 py-2.5 text-xs leading-relaxed text-sky-800 dark:text-sky-200">
          <Info class="mt-0.5 h-4 w-4 shrink-0 text-sky-500" />
          <div class="space-y-0.5">
            <div class="font-semibold">主链路为主、工作流为辅</div>
            <p class="text-[11px] opacity-90">
              常规「追剧转存 → 监控整理 → STRM / NFO / 媒体库刷新 / 通知」已由系统原生主链路自动完成，无需重复建定时工作流。仅在需要自定义多步串联、外部 Webhook 触发或按需批量编排时使用本页；如工作流中包含「监控整理」且后续自配了 STRM/刮削/刷库，建议开启步骤内的「工作流接管后置动作」避免重复执行。
            </p>
          </div>
        </div>

        <div v-if="!workflows.length && !loading" class="glass-card border-dashed py-16 text-center text-sm text-[hsl(var(--muted-foreground))]">
          当前未配置自定义工作流（原生追剧与监控整理主链路正常运行中）。如需自定义编排或外部 Webhook 联动，点击右上角「新建工作流」。
        </div>

      <div
        v-for="wf in workflows"
        :key="wf.id"
        class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-xs"
      >
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="space-y-1.5">
            <div class="flex flex-wrap items-center gap-2">
              <span class="text-base font-semibold">{{ wf.name }}</span>
              <span class="pill pill--info">{{ triggerLabels[wf.trigger_type] || wf.trigger_type }}</span>
              <span v-if="wf.trigger_type === 'cron' && wf.crontab" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[11px]">
                {{ wf.crontab }}
              </span>
              <span
                v-if="wf.last_status"
                class="pill"
                :class="wf.last_status === 'success' ? 'pill--success' : wf.last_status === 'failed' ? 'pill--danger' : 'pill--muted'"
              >
                最近: {{ wf.last_status }}
              </span>
              <span
                v-if="wf.conflicts?.length"
                class="inline-flex items-center gap-1 rounded-full border border-amber-500/40 bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:text-amber-300"
              >
                <AlertTriangle class="h-3 w-3" />
                {{ wf.conflicts.length }} 项主链路冲突提醒
              </span>
            </div>
            <p v-if="wf.description" class="text-xs text-[hsl(var(--muted-foreground))]">{{ wf.description }}</p>
            <div class="flex flex-wrap items-center gap-1.5 pt-1 text-xs">
              <template v-for="(st, idx) in wf.steps" :key="idx">
                <span
                  class="inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px]"
                  :class="st.enabled ? 'border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40' : 'opacity-45 line-through'"
                >
                  <component :is="moduleIcon(st.module)" class="h-3 w-3 text-[hsl(var(--primary))]" />
                  {{ idx + 1 }}. {{ st.name || moduleLabelMap[st.module] || st.module }}
                </span>
                <span v-if="idx < wf.steps.length - 1" class="text-[hsl(var(--muted-foreground))]">→</span>
              </template>
              <span v-if="!wf.steps.length" class="text-[11px] text-[hsl(var(--muted-foreground))]">（未配置步骤）</span>
            </div>
            <div class="pt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
              上次运行：{{ formatTime(wf.last_run_at) }} · 失败策略：{{ wf.on_failure === 'stop' ? '遇错终止' : '继续后续步骤' }}
              <span v-if="wf.trigger_type === 'webhook'"> · Webhook: <code>/api/workflows/webhook/{{ wf.uid }}</code></span>
            </div>
            <div
              v-if="wf.conflicts?.length"
              class="mt-2 space-y-1.5 rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
            >
              <div v-for="(c, ci) in wf.conflicts" :key="ci" class="space-y-0.5">
                <div class="font-semibold">· {{ c.title }}</div>
                <div class="opacity-90">{{ c.message }}</div>
              </div>
            </div>
          </div>

          <div class="flex flex-wrap items-center gap-1.5">
            <ToggleSwitch :model-value="wf.enabled" :disabled="!canWrite" @update:model-value="(v: boolean) => handleToggleEnabled(wf, v)" />
            <Button v-if="canRun && !wf.running" variant="outline" size="sm" :disabled="runningId === wf.id" @click="handleRun(wf)">
              <Play class="mr-1 h-3.5 w-3.5" />
              运行
            </Button>
            <Button v-if="canRun && wf.running" variant="outline" size="sm" @click="handleStop(wf)">
              <Square class="mr-1 h-3.5 w-3.5" />
              停止
            </Button>
            <Button variant="ghost" size="sm" @click="openHistory(wf)">
              <History class="mr-1 h-3.5 w-3.5" />
              历史
            </Button>
            <Button v-if="canWrite && wf.trigger_type === 'webhook'" variant="ghost" size="sm" title="轮换 Webhook 密钥" @click="handleRotateToken(wf)">
              <KeyRound class="h-3.5 w-3.5" />
            </Button>
            <Button v-if="canWrite" variant="ghost" size="sm" title="克隆工作流" @click="handleClone(wf)">
              <Copy class="h-3.5 w-3.5" />
            </Button>
            <Button v-if="canWrite" variant="ghost" size="sm" title="另存为模板" @click="handleSaveTemplate(wf)">
              <BookmarkPlus class="h-3.5 w-3.5" />
            </Button>
            <Button v-if="canWrite" variant="ghost" size="sm" @click="openEdit(wf)">
              <Pencil class="h-3.5 w-3.5" />
            </Button>
            <Button v-if="canWrite" variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" @click="handleDelete(wf)">
              <Trash2 class="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>
      </div>
      </div>
    </div>

    <!-- 可视化流水线编辑器弹窗 -->
    <div v-if="editorOpen" class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <div class="max-h-[92vh] w-full max-w-4xl overflow-y-auto rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-xl">
        <div class="flex items-center justify-between border-b border-[hsl(var(--border))] pb-3">
          <div>
            <h2 class="text-base font-semibold">{{ editingId ? '编辑工作流' : '新建工作流' }}</h2>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">点击画布中的任意步骤节点即可配置参数，无需手写 JSON</p>
          </div>
          <Button variant="outline" size="sm" @click="applyRecommendedPreset">
            <Sparkles class="mr-1 h-3.5 w-3.5" />
            一键套用推荐流水线
          </Button>
        </div>

        <div class="mt-4 space-y-4 text-xs">
          <!-- 基本与触发配置 -->
          <div class="grid gap-3 sm:grid-cols-4">
            <div class="sm:col-span-2">
              <label class="mb-1 block font-medium">工作流名称</label>
              <Input v-model="form.name" placeholder="例如：追剧后自动整理并刷库" />
            </div>
            <div>
              <label class="mb-1 block font-medium">触发方式</label>
              <select v-model="form.trigger_type" class="h-9 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-xs">
                <option value="manual">手动触发</option>
                <option value="cron">定时 Cron</option>
                <option value="drama_hook">追剧完成钩子</option>
                <option value="webhook">外部 Webhook</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block font-medium">失败策略</label>
              <select v-model="form.on_failure" class="h-9 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-xs">
                <option value="stop">遇错立即终止</option>
                <option value="continue">继续执行后续步骤</option>
              </select>
            </div>
          </div>

          <div class="grid gap-3 sm:grid-cols-2">
            <div v-if="form.trigger_type === 'cron'">
              <label class="mb-1 block font-medium">Crontab 表达式（含网盘步骤需 ≥ 5 分钟）</label>
              <Input v-model="form.crontab" placeholder="0 */2 * * *" />
            </div>
            <div v-if="form.trigger_type === 'drama_hook'" class="flex items-center gap-2 pt-4">
              <ToggleSwitch v-model="form.hook_require_new_files" />
              <span>仅追剧有新增文件时触发</span>
            </div>
            <div :class="form.trigger_type === 'manual' || form.trigger_type === 'webhook' ? 'sm:col-span-2' : ''">
              <label class="mb-1 block font-medium">说明（可选）</label>
              <Input v-model="form.description" placeholder="备注该工作流用途" />
            </div>
          </div>

          <!-- 防呆规则实时告警 -->
          <div
            v-if="validationWarnings.length"
            class="space-y-1 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-400"
          >
            <div class="flex items-center gap-1.5 font-semibold">
              <AlertTriangle class="h-3.5 w-3.5" />
              <span>防呆校验提醒</span>
            </div>
            <ul class="list-disc pl-5">
              <li v-for="(w, i) in validationWarnings" :key="i">{{ w }}</li>
            </ul>
          </div>

          <!-- v2.38.1: 方案 A —— 与原生主链路冲突实时预警 -->
          <div
            v-if="editorConflicts.length"
            class="space-y-2 rounded-lg border border-amber-500/45 bg-amber-500/10 px-3 py-2.5 text-xs text-amber-800 dark:text-amber-200"
          >
            <div class="flex items-center gap-1.5 font-semibold">
              <AlertTriangle class="h-3.5 w-3.5 text-amber-600 dark:text-amber-400" />
              <span>检测到 {{ editorConflicts.length }} 项与原生主链路的潜在冲突</span>
            </div>
            <div v-for="(c, ci) in editorConflicts" :key="ci" class="space-y-1 rounded-md border border-amber-500/25 bg-[hsl(var(--card))]/60 p-2">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="font-semibold">{{ c.title }}</span>
                <Button
                  v-if="c.code === 'post_actions_duplicate'"
                  type="button"
                  size="sm"
                  variant="outline"
                  class="h-6 border-amber-500/40 px-2 text-[11px]"
                  @click="enableWorkflowTakeover(c.step_index)"
                >
                  <ShieldCheck class="mr-1 h-3 w-3" />
                  一键开启工作流接管
                </Button>
              </div>
              <p class="text-[11px] leading-relaxed opacity-95">{{ c.message }}</p>
              <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">建议：{{ c.suggestion }}</p>
            </div>
          </div>

          <!-- 可视化流程图画布 -->
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/20 p-3.5">
            <div class="mb-2.5 flex flex-wrap items-center justify-between gap-2">
              <span class="font-semibold">可视化流水线画布（点击节点配置参数）</span>
              <div class="flex items-center gap-1.5">
                <select v-model="newStepModule" class="h-8 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-xs">
                  <option v-for="m in modules" :key="m.key" :value="m.key">{{ m.label }}</option>
                </select>
                <Button size="sm" variant="outline" @click="addStep()"><Plus class="mr-1 h-3 w-3" />添加节点</Button>
              </div>
            </div>

            <div class="flex items-center gap-2 overflow-x-auto pb-2 pt-1">
              <!-- 触发器起点节点 -->
              <div class="flex shrink-0 flex-col items-start rounded-lg border-2 border-dashed border-[hsl(var(--primary))]/50 bg-[hsl(var(--primary))]/5 px-3 py-2">
                <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--primary))]">
                  <component :is="triggerIcon(form.trigger_type)" class="h-3.5 w-3.5" />
                  <span>{{ triggerLabels[form.trigger_type] }}</span>
                </div>
                <span class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                  {{ form.trigger_type === 'cron' ? form.crontab : '触发入口' }}
                </span>
              </div>

              <template v-for="(st, idx) in form.steps" :key="idx">
                <span class="shrink-0 font-bold text-[hsl(var(--muted-foreground))]">──►</span>
                <button
                  type="button"
                  class="flex min-w-[140px] shrink-0 flex-col items-start rounded-lg border px-3 py-2 text-left transition-all"
                  :class="[
                    selectedStepIdx === idx
                      ? 'border-[hsl(var(--primary))] bg-[hsl(var(--card))] ring-2 ring-[hsl(var(--primary))]/25 shadow-sm'
                      : 'border-[hsl(var(--border))] bg-[hsl(var(--card))]/80 hover:border-[hsl(var(--primary))]/60',
                    !st.enabled ? 'opacity-50' : '',
                  ]"
                  @click="selectedStepIdx = idx"
                >
                  <div class="flex w-full items-center justify-between gap-1.5">
                    <span class="inline-flex items-center gap-1 font-semibold">
                      <component :is="moduleIcon(st.module)" class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                      {{ idx + 1 }}. {{ st.name || moduleLabelMap[st.module] || st.module }}
                    </span>
                  </div>
                  <span class="mt-0.5 max-w-[160px] truncate text-[10px] text-[hsl(var(--muted-foreground))]">
                    {{ st.enabled ? stepSummaryBadge(st) : '已禁用' }}
                  </span>
                </button>
              </template>

              <span v-if="!form.steps.length" class="px-2 text-[hsl(var(--muted-foreground))]">
                ──► 点击右上角「添加节点」或「一键套用推荐流水线」
              </span>
            </div>

            <!-- 选中节点的结构化参数表单 -->
            <div v-if="currentStep" class="mt-3 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5 space-y-3">
              <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] pb-2">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="pill pill--info">#{{ selectedStepIdx + 1 }} {{ moduleLabelMap[currentStep.module] || currentStep.module }}</span>
                  <Input v-model="currentStep.name" class="h-7 w-48 text-xs" placeholder="步骤显示名" />
                </div>
                <div class="flex items-center gap-1">
                  <ToggleSwitch v-model="currentStep.enabled" />
                  <Button variant="ghost" size="sm" title="左移（提前执行）" :disabled="selectedStepIdx === 0" @click="moveStep(selectedStepIdx, -1)">
                    <ArrowLeft class="h-3.5 w-3.5" />
                  </Button>
                  <Button variant="ghost" size="sm" title="右移（延后执行）" :disabled="selectedStepIdx === form.steps.length - 1" @click="moveStep(selectedStepIdx, 1)">
                    <ArrowRight class="h-3.5 w-3.5" />
                  </Button>
                  <Button variant="ghost" size="sm" title="切换高级 JSON" @click="toggleStepRawJson(currentStep)">
                    <Code2 class="mr-1 h-3.5 w-3.5" />
                    {{ currentStep.showRawJson ? '可视化表单' : '高级 JSON' }}
                  </Button>
                  <Button variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" @click="removeStep(selectedStepIdx)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>

              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                {{ moduleDescMap[currentStep.module] || '' }}
              </p>

              <!-- 高级 JSON 视图（仅用户手动切换时展开） -->
              <div v-if="currentStep.showRawJson" class="space-y-1">
                <label class="text-[11px] font-medium">自定义参数 JSON</label>
                <textarea
                  v-model="currentStep.rawJsonText"
                  rows="4"
                  class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-2 font-mono text-[11px]"
                />
              </div>

              <!-- 9 大模块专属结构化配置表单 -->
              <div v-else class="grid gap-3 sm:grid-cols-2">
                <template v-if="currentStep.module === 'drama_tasks'">
                  <div class="sm:col-span-2">
                    <label class="mb-1 block font-medium">指定追剧任务 ID（逗号分隔，留空跑全部启用追剧任务）</label>
                    <Input v-model="currentStep.idsText" placeholder="例如：1, 2, 5（留空表示全部）" />
                  </div>
                </template>

                <template v-else-if="currentStep.module === 'sync_tasks'">
                  <div class="sm:col-span-2">
                    <label class="mb-1 block font-medium">指定同步任务 ID（逗号分隔，留空跑全部启用同步任务）</label>
                    <Input v-model="currentStep.idsText" placeholder="例如：1, 3（留空表示全部）" />
                  </div>
                </template>

                <template v-else-if="currentStep.module === 'monitor_organize'">
                  <div>
                    <label class="mb-1 block font-medium">指定整理任务 ID（逗号分隔，留空跑全部启用任务）</label>
                    <Input v-model="currentStep.idsText" placeholder="留空表示全部启用监控整理任务" />
                  </div>
                  <div>
                    <label class="mb-1 block font-medium">执行模式</label>
                    <select v-model="currentStep.mode" class="h-9 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-xs">
                      <option value="apply">真实整理 (apply)</option>
                      <option value="plan">仅生成计划试运行 (plan)</option>
                    </select>
                  </div>
                  <div class="sm:col-span-2 flex items-start justify-between gap-3 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/35 p-2.5">
                    <div class="min-w-0">
                      <div class="font-medium text-[hsl(var(--foreground))]">工作流接管后置动作 (skip_post_actions)</div>
                      <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                        开启后，由本工作流触发的整理将跳过整理任务自带的 STRM / NFO / 媒体库刷新 / 通知，改由下方工作流步骤统一执行，彻底避免重复触发。
                      </p>
                    </div>
                    <ToggleSwitch v-model="currentStep.skipPostActions" />
                  </div>
                </template>

                <template v-else-if="currentStep.module === 'refresh_cache'">
                  <div>
                    <label class="mb-1 block font-medium">指定网盘账号 ID（留空刷全部启用账号）</label>
                    <Input v-model="currentStep.idsText" placeholder="例如：1, 2" />
                  </div>
                  <div>
                    <label class="mb-1 block font-medium">限定刷新目录</label>
                    <Input v-model="currentStep.savepath" placeholder="/" />
                  </div>
                </template>

                <template v-else-if="currentStep.module === 'cas_generate'">
                  <div class="sm:col-span-2">
                    <label class="mb-1 block font-medium">指定网盘账号 ID（留空处理全部支持 CAS 的启用账号）</label>
                    <Input v-model="currentStep.idsText" placeholder="例如：1, 2" />
                  </div>
                </template>

                <template v-else-if="currentStep.module === 'strm_generate'">
                  <div class="sm:col-span-2">
                    <label class="mb-1 block font-medium">限定生成目录（每行一个路径，留空自动继承上游步骤变更目录）</label>
                    <textarea
                      v-model="currentStep.pathsText"
                      rows="3"
                      placeholder="/媒体库/电视剧&#10;/媒体库/电影"
                      class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-2 text-xs"
                    />
                  </div>
                </template>

                <template v-else-if="currentStep.module === 'strm_scrape'">
                  <div>
                    <label class="mb-1 block font-medium">限定子目录前缀（留空全库）</label>
                    <Input v-model="currentStep.dirPrefix" placeholder="例如：电视剧/国产剧" />
                  </div>
                  <div>
                    <label class="mb-1 block font-medium">刮削模式</label>
                    <select v-model="currentStep.mode" class="h-9 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-xs">
                      <option value="missing_only">仅补缺失 NFO/图片 (missing_only)</option>
                      <option value="overwrite">全量覆盖重写 (overwrite)</option>
                    </select>
                  </div>
                  <div class="flex flex-wrap items-center gap-4 sm:col-span-2">
                    <label class="inline-flex items-center gap-1.5">
                      <ToggleSwitch v-model="currentStep.refreshIndexFirst" />
                      <span>先扫盘刷新索引</span>
                    </label>
                    <label class="inline-flex items-center gap-1.5">
                      <ToggleSwitch v-model="currentStep.downloadImages" />
                      <span>下载海报/背景图</span>
                    </label>
                    <label class="inline-flex items-center gap-1.5">
                      <ToggleSwitch v-model="currentStep.downloadEpisodeThumbs" />
                      <span>下载分集缩略图</span>
                    </label>
                  </div>
                </template>

                <template v-else-if="currentStep.module === 'media_refresh'">
                  <div>
                    <label class="mb-1 block font-medium">指定媒体库目标 ID（留空刷全部启用目标）</label>
                    <Input v-model="currentStep.idsText" placeholder="例如：1, 2" />
                  </div>
                  <div>
                    <label class="mb-1 block font-medium">指定刷新路径（每行一个，留空承接上游目录）</label>
                    <textarea
                      v-model="currentStep.pathsText"
                      rows="2"
                      placeholder="/strm/电视剧"
                      class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-2 text-xs"
                    />
                  </div>
                </template>

                <template v-else-if="currentStep.module === 'notify'">
                  <div class="sm:col-span-2">
                    <label class="mb-1 block font-medium">通知标题（留空使用工作流名称）</label>
                    <Input v-model="currentStep.notifyTitle" placeholder="例如：cloudautostrm 入库完成通知" />
                  </div>
                </template>
              </div>
            </div>
          </div>
        </div>

        <div class="mt-4 flex justify-end gap-2 border-t border-[hsl(var(--border))] pt-3">
          <Button variant="outline" size="sm" @click="editorOpen = false">取消</Button>
          <Button size="sm" :disabled="saving" @click="handleSave">{{ saving ? '保存中...' : '保存工作流' }}</Button>
        </div>
      </div>
    </div>

    <!-- 运行历史弹窗 -->
    <div v-if="historyOpen" class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <div class="max-h-[88vh] w-full max-w-3xl overflow-y-auto rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-xl">
        <div class="flex items-center justify-between border-b border-[hsl(var(--border))] pb-3">
          <h2 class="text-base font-semibold">执行历史：{{ historyWorkflow?.name }}</h2>
          <Button variant="ghost" size="sm" @click="historyOpen = false">关闭</Button>
        </div>
        <div class="mt-3 grid gap-3 sm:grid-cols-3">
          <div class="space-y-1.5 border-r border-[hsl(var(--border))] pr-3">
            <div v-if="!runs.length" class="py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无运行记录</div>
            <button
              v-for="r in runs"
              :key="r.id"
              type="button"
              class="w-full rounded-lg border p-2 text-left text-xs transition"
              :class="selectedRun?.id === r.id ? 'border-[hsl(var(--primary))] bg-[hsl(var(--muted))]/50' : 'border-[hsl(var(--border))]'"
              @click="pickRun(r.id)"
            >
              <div class="flex items-center justify-between">
                <span class="font-medium">#{{ r.id }} · {{ r.status }}</span>
                <span class="text-[10px] text-[hsl(var(--muted-foreground))]">{{ r.duration_ms }}ms</span>
              </div>
              <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">{{ r.trigger_source }} · {{ formatTime(r.started_at) }}</div>
            </button>
          </div>
          <div class="sm:col-span-2">
            <div v-if="!selectedRun" class="py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">请选择左侧一条运行记录查看步骤详情</div>
            <div v-else class="space-y-2 text-xs">
              <div class="rounded-lg bg-[hsl(var(--muted))]/40 p-2.5">
                <div>状态：<b>{{ selectedRun.status }}</b> · 耗时：{{ selectedRun.duration_ms }} ms</div>
                <div class="mt-0.5 text-[hsl(var(--muted-foreground))]">{{ selectedRun.summary }}</div>
              </div>
              <div v-for="st in selectedRun.steps" :key="st.id" class="rounded-lg border border-[hsl(var(--border))] p-2.5">
                <div class="flex items-center justify-between">
                  <span class="font-medium">{{ st.seq }}. {{ st.step_name }} <code class="text-[10px]">({{ st.module }})</code></span>
                  <span class="pill" :class="st.status === 'success' ? 'pill--success' : st.status === 'failed' ? 'pill--danger' : 'pill--muted'">
                    {{ st.status }} · {{ st.duration_ms }}ms
                  </span>
                </div>
                <div v-if="st.message" class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">{{ st.message }}</div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Webhook 密钥一次性展示弹窗 -->
    <div v-if="tokenModal.open" class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <div class="w-full max-w-lg rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-xl">
        <h3 class="text-base font-semibold">Webhook 触发密钥（仅显示一次）</h3>
        <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">请立即复制保存，后续列表接口将自动脱敏为 <code>***</code>。</p>
        <div class="mt-3 space-y-2 rounded-lg bg-[hsl(var(--muted))]/50 p-3 font-mono text-xs break-all">
          <div>POST {{ tokenModal.path }}</div>
          <div>X-Workflow-Token: {{ tokenModal.token }}</div>
        </div>
        <div class="mt-4 flex justify-end">
          <Button size="sm" @click="tokenModal.open = false">我已保存</Button>
        </div>
      </div>
    </div>
  </div>
</template>
