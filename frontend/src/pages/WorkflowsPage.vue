<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import { History, Play, Plus, RefreshCw, Save, Sparkles, Square, Trash2, Workflow } from 'lucide-vue-next'
import { fetchBuiltinExtensionModules } from '@/api/extensions'
import {
  cancelWorkflowRun,
  createWorkflow,
  createWorkflowFromPreset,
  deleteWorkflow,
  fetchWorkflowRun,
  fetchWorkflowRuns,
  fetchWorkflows,
  runWorkflow,
  toggleWorkflow,
  updateWorkflow,
  type StepType,
  type WorkflowDefinition,
  type WorkflowInput,
  type WorkflowPreset,
  type WorkflowRun,
  type WorkflowStep,
} from '@/api/workflows'
import WorkflowActionPickerModal from '@/components/business/workflows/WorkflowActionPickerModal.vue'
import WorkflowCanvas, { statusColors, statusLabels } from '@/components/business/workflows/WorkflowCanvas.vue'
import WorkflowPresetGallery from '@/components/business/workflows/WorkflowPresetGallery.vue'
import WorkflowStepModal from '@/components/business/workflows/WorkflowStepModal.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const { toast } = useToast()
const { confirm } = useConfirmDialog()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const items = ref<WorkflowDefinition[]>([])
const presets = ref<WorkflowPreset[]>([])
const selectedId = ref<number>()
const showGallery = ref(false)
const loading = ref(true)
const loadFailed = ref(false)
const busy = ref(false)
const pickerIndex = ref<number | null>(null)
const ptPluginEnabled = ref<boolean | null>(null)
const editor = ref<{ kind: 'insert' | 'edit' | 'trigger'; index: number; initialType?: StepType }>()
const draft = ref<WorkflowInput>(blankFlow())
const baseline = ref(JSON.stringify(draft.value))
const dirty = computed(() => baseline.value !== JSON.stringify(draft.value))
const runs = ref<WorkflowRun[]>([])
const pinnedId = ref<number>()
const active = computed(() => runs.value.find((run) => run.status === 'running'))
const displayed = computed(() => runs.value.find((run) => run.id === pinnedId.value) ?? runs.value[0])
const locked = computed(() => busy.value || !canWrite.value || Boolean(active.value))
const historyFailed = ref(false)
const nextStepId = computed(() => {
  const ids = new Set(draft.value.steps.map((s) => s.id))
  let n = 1
  while (ids.has('step_' + n)) n++
  return 'step_' + n
})

function blankFlow(): WorkflowInput {
  return { name: '', description: '', enabled: true, trigger_type: 'manual', trigger_config: {}, steps: [] }
}

function cloneSteps(steps: WorkflowStep[]): WorkflowStep[] {
  return steps.map((step, idx) => ({
    ...step,
    id: step.id || `step_${idx + 1}`,
    config: { ...(step.config || {}) },
  }))
}

function select(item?: WorkflowDefinition, options?: { openGallery?: boolean }) {
  selectedId.value = item?.id
  const { name, description, enabled, trigger_type, trigger_config, steps } = item ?? blankFlow()
  draft.value = {
    name,
    description: description ?? '',
    enabled,
    trigger_type,
    trigger_config: { ...(trigger_config || {}) },
    steps: cloneSteps(steps),
  }
  baseline.value = JSON.stringify(draft.value)
  showGallery.value = options?.openGallery ?? (!item && presets.value.length > 0)
  pickerIndex.value = null
  editor.value = undefined
  pinnedId.value = undefined
  runs.value = []
  void refreshRuns()
}

const listController = new AbortController()
async function loadList(preferredId?: number) {
  stopPolling()
  loading.value = true
  try {
    const data = await fetchWorkflows(listController.signal)
    if (listController.signal.aborted) return
    items.value = data.items
    presets.value = data.presets.filter((preset) => preset.preset_key || preset.key)
    const target = data.items.find((item) => item.id === preferredId) ?? data.items[0]
    select(target, { openGallery: !target && presets.value.length > 0 })
    loadFailed.value = false
  } catch {
    loadFailed.value = true
  } finally {
    loading.value = false
  }
}

let reqSeq = 0
let controller: AbortController | undefined
let timer: ReturnType<typeof setTimeout> | undefined

function stopPolling() {
  ++reqSeq
  clearTimeout(timer)
  timer = undefined
  controller?.abort()
}

async function refreshRuns(runId?: number, manual = false) {
  stopPolling()
  const id = selectedId.value
  historyFailed.value = false
  if (!id || listController.signal.aborted) return
  const seq = reqSeq
  controller = new AbortController()
  const { signal } = controller
  try {
    if (runId) {
      const detail = await fetchWorkflowRun(runId, signal)
      if (seq !== reqSeq) return
      runs.value = [detail, ...runs.value.filter((run) => run.id !== detail.id)].slice(0, 30)
    } else {
      const recent = await fetchWorkflowRuns(id, 30, signal)
      if (seq !== reqSeq) return
      runs.value = recent
      if (manual) toast.success('已刷新')
    }
    const current = active.value
    timer = setTimeout(() => void refreshRuns(current?.id), current ? 1500 : 15000)
  } catch {
    if (seq === reqSeq) historyFailed.value = true
  }
}

function mayDiscard() {
  return (
    !dirty.value ||
    confirm({
      title: '放弃未保存的工作流修改？',
      confirmText: '放弃修改',
      variant: 'destructive',
    })
  )
}

async function switchFlow(event?: Event) {
  const target = event?.target as HTMLSelectElement | undefined
  const id = Number(target?.value)
  if (target) target.value = String(selectedId.value ?? '')
  if (await mayDiscard()) {
    const matched = items.value.find((item) => item.id === id)
    select(matched, { openGallery: !matched && presets.value.length > 0 })
  }
}

async function openNewWorkflow() {
  if (!(await mayDiscard())) return
  select(undefined, { openGallery: presets.value.length > 0 })
}

function startBlankCanvas() {
  selectedId.value = undefined
  draft.value = blankFlow()
  baseline.value = JSON.stringify(draft.value)
  showGallery.value = false
  pickerIndex.value = null
  editor.value = undefined
}

function loadPresetIntoCanvas(preset: WorkflowPreset) {
  selectedId.value = undefined
  baseline.value = JSON.stringify(blankFlow())
  draft.value = {
    name: preset.name,
    description: preset.description ?? '',
    enabled: preset.enabled ?? true,
    trigger_type: preset.trigger_type ?? 'manual',
    trigger_config: { ...(preset.trigger_config || {}) },
    steps: cloneSteps(preset.steps ?? []),
  }
  showGallery.value = false
  pickerIndex.value = null
  editor.value = undefined
}

async function refreshPtPluginState() {
  try {
    const modules = await fetchBuiltinExtensionModules()
    if (listController.signal.aborted) return
    const ptMod = modules.find((m) => m.module_key === 'pt_qb')
    ptPluginEnabled.value = ptMod ? Boolean(ptMod.enabled) : false
  } catch {
    // 静默兜底，避免无插件读权限时弹出错误提示
  }
}

function openActionPicker(index: number) {
  if (locked.value) return
  pickerIndex.value = index
  void refreshPtPluginState()
}

function handleActionPicked(stepType: StepType) {
  const index = pickerIndex.value ?? draft.value.steps.length
  pickerIndex.value = null
  editor.value = { kind: 'insert', index, initialType: stepType }
}

async function perform(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  try {
    await action()
  } catch {
    // 统一由共享请求拦截器提示错误
  } finally {
    busy.value = false
  }
}

async function persist(preset?: WorkflowPreset) {
  if (locked.value) return
  if (preset && !(await mayDiscard())) return
  await perform(async () => {
    const id = selectedId.value
    const payload = { ...draft.value, name: draft.value.name.trim() }
    const saved = preset
      ? await createWorkflowFromPreset(preset.preset_key ?? preset.key!)
      : id
        ? await updateWorkflow(id, payload)
        : await createWorkflow(payload)
    toast.success(preset ? '已从剧本创建并启用工作流' : '工作流已保存')
    await loadList(saved?.id ?? (preset ? undefined : id))
  })
}

async function removeFlow() {
  const id = selectedId.value
  if (
    !id ||
    locked.value ||
    !(await confirm({
      title: '删除工作流「' + draft.value.name + '」？',
      description: '执行记录也会一并删除。',
      confirmText: '删除',
      variant: 'destructive',
    }))
  ) {
    return
  }
  await perform(async () => {
    await deleteWorkflow(id)
    await loadList()
  })
}

function toggleEnabled() {
  const id = selectedId.value
  if (!id || locked.value || dirty.value) return
  void perform(async () => {
    const enabled = !draft.value.enabled
    await toggleWorkflow(id, enabled)
    draft.value.enabled = enabled
    const item = items.value.find((i) => i.id === id)
    if (item) item.enabled = enabled
    baseline.value = JSON.stringify(draft.value)
  })
}

function execute() {
  const id = selectedId.value
  if (!id || !canRun.value || (!active.value && (dirty.value || !draft.value.enabled))) return
  void perform(async () => {
    const run = active.value
    if (run) {
      pinnedId.value = undefined
      await cancelWorkflowRun(run.id)
      await refreshRuns(run.id)
    } else {
      const { run_id } = await runWorkflow(id)
      pinnedId.value = undefined
      await refreshRuns(run_id)
    }
  })
}

function applyStep(step: WorkflowStep) {
  const target = editor.value
  if (!target) return
  draft.value.steps.splice(target.index, target.kind === 'edit' ? 1 : 0, step)
  editor.value = undefined
}

onMounted(() => void loadList())
onBeforeRouteLeave(() => mayDiscard())
onBeforeUnmount(() => {
  listController.abort()
  stopPolling()
})
</script>

<template>
  <div class="min-h-full">
    <PageHeader
      title="可视化工作流"
      subtitle="按场景选择事件或定时触发，可视化编排追剧、整理、空间瘦身、巡检与通知闭环。"
      :icon="Workflow"
    />
    <div class="px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-[1680px] space-y-5">
        <p v-if="loading" role="status" class="p-6 text-center text-sm">正在加载工作流…</p>
        <Button v-else-if="loadFailed" variant="outline" @click="loadList()">重新加载工作流</Button>
        <template v-else>
          <PageFrame>
            <div class="flex flex-wrap items-start justify-between gap-4">
              <div class="flex min-w-0 basis-full flex-wrap items-center gap-2 lg:basis-auto">
                <select
                  aria-label="切换工作流"
                  class="h-10 w-full max-w-full rounded-xl border bg-[hsl(var(--background))] px-3 text-sm sm:w-64"
                  :disabled="busy"
                  :value="selectedId ?? ''"
                  @change="switchFlow"
                >
                  <option v-if="!selectedId" value="">{{ showGallery ? '选择精选剧本或新建' : '未保存的新工作流' }}</option>
                  <option v-for="item in items" :key="item.id" :value="item.id">
                    {{ item.name }}{{ item.enabled ? '' : '（已停用）' }}
                  </option>
                </select>
                <Button v-if="canWrite && !showGallery" variant="outline" :disabled="busy" @click="openNewWorkflow()">
                  <Plus class="mr-1 size-4" />
                  新建工作流
                </Button>
                <Button
                  v-if="canWrite && presets.length && !showGallery"
                  variant="ghost"
                  size="sm"
                  :disabled="busy"
                  @click="openNewWorkflow()"
                >
                  <Sparkles class="mr-1 size-4 text-[#E5B869]" />
                  剧本画廊
                </Button>
              </div>
              <div v-if="!showGallery" class="flex flex-wrap items-center gap-2">
                <Button
                  v-if="canWrite && selectedId"
                  variant="ghost"
                  :disabled="locked"
                  aria-label="删除工作流"
                  @click="removeFlow"
                >
                  <Trash2 class="size-4 text-rose-500" />
                </Button>
                <Button
                  v-if="selectedId && canWrite"
                  variant="outline"
                  :disabled="locked || dirty"
                  @click="toggleEnabled"
                >
                  {{ draft.enabled ? '停用' : '启用' }}
                </Button>
                <Button v-if="canRun && active" variant="destructive" :disabled="busy" @click="execute">
                  <Square class="mr-1.5 size-4" />
                  停止执行
                </Button>
                <Button
                  v-else-if="canRun"
                  variant="outline"
                  :disabled="busy || !selectedId || !draft.enabled || dirty"
                  @click="execute"
                >
                  <Play class="mr-1.5 size-4" />
                  立即执行
                </Button>
                <Button
                  v-if="canWrite"
                  :disabled="locked || !dirty || !draft.name.trim() || !draft.steps.length"
                  @click="persist()"
                >
                  <Save class="mr-1.5 size-4" />
                  保存工作流
                </Button>
              </div>
            </div>
          </PageFrame>

          <!-- 6 套一键开箱中文剧本画廊（新建或空库默认展示） -->
          <PageFrame v-if="showGallery && presets.length">
            <WorkflowPresetGallery
              :presets="presets"
              :can-write="canWrite"
              :busy="busy"
              @create="persist($event)"
              @load="loadPresetIntoCanvas($event)"
              @blank="startBlankCanvas()"
            />
          </PageFrame>

          <!-- 主画布竖向步骤流 -->
          <template v-else>
            <PageFrame v-if="selectedId || canWrite">
              <div class="mb-5 flex flex-wrap items-center gap-3">
                <Input
                  v-model="draft.name"
                  :disabled="locked"
                  class="md:max-w-xs"
                  maxlength="128"
                  aria-label="工作流名称"
                  placeholder="工作流名称"
                />
                <Input
                  :model-value="draft.description ?? ''"
                  @update:model-value="draft.description = $event"
                  :disabled="locked"
                  class="md:flex-1"
                  maxlength="512"
                  aria-label="工作流描述"
                  placeholder="简要描述用途（可选）"
                />
                <span class="text-xs text-[hsl(var(--muted-foreground))]">
                  {{ dirty ? '未保存 · ' : '' }}{{ draft.steps.length }} / 12 步
                </span>
              </div>
              <WorkflowCanvas
                :key="selectedId ?? 'draft'"
                :flow="draft"
                :results="dirty ? [] : displayed?.step_results ?? []"
                :locked="locked"
                :can-run="canRun && !active"
                @trigger="editor = { kind: 'trigger', index: -1 }"
                @insert="openActionPicker($event)"
                @edit="editor = { kind: 'edit', index: $event }"
                @change="draft.steps = $event"
              />
            </PageFrame>
            <p v-else class="p-6 text-center text-sm">暂无工作流</p>

            <PageFrame v-if="selectedId || canWrite">
              <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
                <h2 class="flex items-center gap-2 font-semibold">
                  <History class="size-4 text-[#E5B869]" />
                  执行记录
                </h2>
                <Button v-if="selectedId" size="sm" variant="outline" @click="refreshRuns(undefined, true)">
                  <RefreshCw class="mr-1.5 size-3.5" />
                  刷新记录
                </Button>
              </div>
              <p v-if="historyFailed" role="alert" class="mb-3 text-sm text-rose-500">
                未能获取最新执行状态，请刷新记录。
              </p>
              <div v-if="displayed" class="grid gap-5 text-xs lg:grid-cols-[18rem_1fr]">
                <div class="max-h-80 space-y-2 overflow-y-auto pr-1">
                  <button
                    v-for="run in runs"
                    :key="run.id"
                    type="button"
                    class="flex w-full flex-wrap items-center justify-between gap-2 rounded-xl border p-3 text-left tabular-nums cursor-pointer"
                    :class="{ 'border-[#E5B869] bg-[#E5B869]/10': displayed.id === run.id }"
                    :aria-pressed="displayed.id === run.id"
                    @click="pinnedId = run.id"
                  >
                    {{ formatTime(run.started_at) }}
                    <span class="rounded-full px-2 py-1" :class="statusColors[run.status]">
                      {{ statusLabels[run.status] }}
                    </span>
                  </button>
                </div>
                <section class="min-w-0 space-y-3" aria-label="步骤时间线">
                  <div class="flex flex-wrap items-center gap-3" aria-live="polite">
                    <strong>执行 #{{ displayed.id }}</strong>
                    <span>{{ formatTime(displayed.started_at) }}</span>
                    <span class="rounded-full px-2 py-1" :class="statusColors[displayed.status]">
                      {{ statusLabels[displayed.status] }}
                    </span>
                    <span>{{ displayed.duration_ms }} ms</span>
                  </div>
                  <p v-if="displayed.error_message" class="break-all text-rose-500">
                    {{ displayed.error_message }}
                  </p>
                  <ol class="ml-1.5 border-l pl-5">
                    <li
                      v-for="(result, index) in displayed.step_results"
                      :key="index"
                      class="relative space-y-1 pb-4"
                    >
                      <span class="absolute -left-[25px] top-1 size-2.5 rounded-full bg-[#E5B869]" />
                      <div class="flex flex-wrap items-center gap-2">
                        <strong class="break-all">
                          {{ result.step_name || result.name || '步骤 ' + (index + 1) }}
                        </strong>
                        <span class="rounded-full px-2 py-1" :class="statusColors[result.status]">
                          {{ statusLabels[result.status] }}
                        </span>
                        <span v-if="result.duration_ms != null">{{ result.duration_ms }} ms</span>
                      </div>
                      <p class="whitespace-pre-wrap break-all text-[hsl(var(--muted-foreground))]">
                        {{ result.error_message || result.message || result.summary }}
                        <span v-if="result.message && result.summary && !result.error_message" class="block">
                          {{ result.summary }}
                        </span>
                      </p>
                    </li>
                  </ol>
                </section>
              </div>
              <p v-else-if="!historyFailed" class="text-sm text-[hsl(var(--muted-foreground))]">
                {{ selectedId ? '暂无执行记录' : '保存并执行后，可在这里查看每一步的结果。' }}
              </p>
            </PageFrame>
          </template>
        </template>
      </div>
    </div>

    <!-- 居中毛玻璃 5 大类双栏动作选择器 (z-[85]) -->
    <WorkflowActionPickerModal
      :open="pickerIndex !== null"
      :pt-plugin-enabled="ptPluginEnabled"
      @close="pickerIndex = null"
      @select="handleActionPicked"
    />

    <!-- 参数微调弹窗 (z-[90]) -->
    <WorkflowStepModal
      v-if="editor"
      :trigger="editor.kind === 'trigger' ? draft : undefined"
      :step="editor.kind === 'edit' ? draft.steps[editor.index] : undefined"
      :initial-type="editor.initialType"
      :step-id="editor.kind === 'edit' ? draft.steps[editor.index].id : nextStepId"
      @close="editor = undefined"
      @step="applyStep"
      @trigger="Object.assign(draft, $event); editor = undefined"
    />
  </div>
</template>
