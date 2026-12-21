<script lang="ts">
import {
  WORKFLOW_EVENT_NAMES,
  WORKFLOW_STATUS_COLORS,
  WORKFLOW_STATUS_LABELS,
  WORKFLOW_STEP_NAMES,
  WORKFLOW_TRIGGER_NAMES,
} from './workflowCatalogZh'

export const stepNames = WORKFLOW_STEP_NAMES
export const triggerNames = WORKFLOW_TRIGGER_NAMES
export const eventNames = WORKFLOW_EVENT_NAMES
export const statusLabels = WORKFLOW_STATUS_LABELS
export const statusColors = WORKFLOW_STATUS_COLORS
</script>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  ArrowDown,
  ArrowUp,
  FlaskConical,
  GitBranch,
  Pencil,
  Play,
  Plus,
  Power,
  Square,
  Trash2,
  Zap,
} from 'lucide-vue-next'
import {
  cancelWorkflowStepTrial,
  fetchWorkflowStepTrial,
  startWorkflowStepTrial,
  type WorkflowInput,
  type WorkflowStep,
  type WorkflowStepResult,
  type WorkflowStepTrialResult,
} from '@/api/workflows'
import {
  WORKFLOW_ACTION_MAP,
  WORKFLOW_CATEGORY_MAP,
  formatTriggerSummaryZh,
  summarizeStepConfigZh,
} from './workflowCatalogZh'

const props = withDefaults(
  defineProps<{
    flow: WorkflowInput
    results: WorkflowStepResult[]
    locked: boolean
    canRun?: boolean
  }>(),
  { canRun: false },
)

const emit = defineEmits<{
  trigger: []
  insert: [index: number]
  edit: [index: number]
  change: [steps: WorkflowStep[]]
}>()

const trialResults = ref<Record<string, WorkflowStepTrialResult>>({})
const activeTrialStepId = ref<string | null>(null)
const activeTrialJobId = ref<string | null>(null)

let trialReqSeq = 0
let trialController: AbortController | undefined
let trialTimer: ReturnType<typeof setTimeout> | undefined

const triggerDetail = computed(() => formatTriggerSummaryZh(props.flow))

const nodes = computed(() =>
  props.flow.steps.map((step, index) => {
    const result =
      props.results.find((r) => (r.step_id ?? r.id) === step.id) ??
      (props.results[index]?.step_id || props.results[index]?.id ? undefined : props.results[index])
    const actionSpec = WORKFLOW_ACTION_MAP[step.type]
    const categorySpec = actionSpec ? WORKFLOW_CATEGORY_MAP[actionSpec.category] : undefined
    return {
      step,
      result,
      trial: trialResults.value[step.id],
      categoryLabel: categorySpec?.label ?? '通用步骤',
      categoryClass: categorySpec?.accentClass ?? 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]',
      pills: summarizeStepConfigZh(step),
    }
  }),
)

function clearTrialPolling() {
  ++trialReqSeq
  if (trialTimer !== undefined) {
    clearTimeout(trialTimer)
    trialTimer = undefined
  }
  trialController?.abort()
  trialController = undefined
}

watch(
  () => new Map(props.flow.steps.map(step => [step.id, JSON.stringify(step)])),
  (current, previous) => {
    for (const id of Object.keys(trialResults.value)) {
      if (current.get(id) === previous.get(id)) continue
      if (activeTrialStepId.value === id) {
        clearTrialPolling()
        activeTrialStepId.value = null
        activeTrialJobId.value = null
      }
      delete trialResults.value[id]
    }
  },
)

async function pollStepTrial(stepId: string, jobId: string, seq: number) {
  if (seq !== trialReqSeq) return
  trialController?.abort()
  trialController = new AbortController()
  const { signal } = trialController
  try {
    const res = await fetchWorkflowStepTrial(jobId, signal)
    if (seq !== trialReqSeq) return
    trialResults.value = { ...trialResults.value, [stepId]: res }
    if (res.status === 'running') {
      trialTimer = setTimeout(() => void pollStepTrial(stepId, jobId, seq), 450)
    } else {
      activeTrialStepId.value = null
      activeTrialJobId.value = null
    }
  } catch {
    if (seq !== trialReqSeq) return
    trialResults.value = {
      ...trialResults.value,
      [stepId]: {
        job_id: jobId,
        status: 'failed',
        duration_ms: 0,
        summary: '试跑状态查询失败，请稍后重试',
        error_message: null,
        metrics: {},
      },
    }
    activeTrialStepId.value = null
    activeTrialJobId.value = null
  }
}

async function startStepTrial(step: WorkflowStep) {
  if (!props.canRun) return
  clearTrialPolling()
  const seq = trialReqSeq
  activeTrialStepId.value = step.id
  activeTrialJobId.value = null
  trialResults.value = {
    ...trialResults.value,
    [step.id]: {
      job_id: '',
      status: 'running',
      duration_ms: 0,
      summary: '正在试跑该步骤…',
      error_message: null,
      metrics: {},
    },
  }
  try {
    const started = await startWorkflowStepTrial(step)
    if (seq !== trialReqSeq) return
    activeTrialJobId.value = started.job_id
    trialTimer = setTimeout(() => void pollStepTrial(step.id, started.job_id, seq), 450)
  } catch {
    if (seq !== trialReqSeq) return
    trialResults.value = {
      ...trialResults.value,
      [step.id]: {
        job_id: '',
        status: 'failed',
        duration_ms: 0,
        summary: '单步试跑启动失败，请检查参数配置',
        error_message: null,
        metrics: {},
      },
    }
    activeTrialStepId.value = null
    activeTrialJobId.value = null
  }
}

async function stopStepTrial() {
  const jobId = activeTrialJobId.value
  const stepId = activeTrialStepId.value
  clearTrialPolling()
  activeTrialStepId.value = null
  activeTrialJobId.value = null
  if (stepId) {
    trialResults.value = {
      ...trialResults.value,
      [stepId]: {
        job_id: jobId ?? '',
        status: 'cancelled',
        duration_ms: 0,
        summary: '已取消单步试跑',
        error_message: null,
        metrics: {},
      },
    }
  }
  if (jobId) {
    try {
      await cancelWorkflowStepTrial(jobId)
    } catch {
      // 取消请求失败不影响本地已终止状态
    }
  }
}

function change(index: number, action: 'toggle' | 'delete' | -1 | 1) {
  const steps = [...props.flow.steps]
  const step = steps[index]
  if (!step) return
  if (action === 'toggle') steps[index] = { ...step, enabled: !step.enabled }
  else {
    steps.splice(index, 1)
    if (action !== 'delete') steps.splice(index + action, 0, step)
  }
  emit('change', steps)
}

onBeforeUnmount(() => {
  clearTrialPolling()
})
</script>

<template>
  <div class="mx-auto max-w-3xl space-y-2 pb-2" aria-label="工作流步骤">
    <!-- 顶部触发方式主卡 -->
    <button
      type="button"
      class="flex w-full items-start justify-between gap-4 rounded-2xl border border-[#E5B869]/75 bg-[#E5B869]/10 p-4 text-left transition hover:border-[#E5B869] disabled:cursor-default"
      :disabled="locked"
      @click="emit('trigger')"
    >
      <div class="flex min-w-0 items-start gap-3">
        <span class="mt-0.5 inline-flex size-9 shrink-0 items-center justify-center rounded-xl bg-[#E5B869]/20 text-amber-700 dark:text-[#E5B869]">
          <Zap class="size-4.5" />
        </span>
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-[11px] font-medium text-amber-800 dark:text-[#E5B869]">触发方式</span>
            <strong class="text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ triggerNames[flow.trigger_type] }}
            </strong>
          </div>
          <p class="mt-1 break-words text-xs text-[hsl(var(--muted-foreground))]">
            {{ triggerDetail }}
          </p>
        </div>
      </div>
      <span
        v-if="!locked"
        class="inline-flex shrink-0 items-center gap-1 rounded-full border border-[#E5B869]/45 bg-[hsl(var(--card)/0.8)] px-2.5 py-1 text-xs text-[hsl(var(--foreground))]"
      >
        <Pencil class="size-3.5" />
        调整触发
      </span>
    </button>

    <!-- 竖向步骤卡片流 -->
    <template v-for="({ step, result, trial, categoryLabel, categoryClass, pills }, index) in nodes" :key="step.id">
      <div class="relative flex h-9 items-center justify-center">
        <span aria-hidden="true" class="h-full w-px bg-[hsl(var(--border))]" />
        <button
          v-if="!locked && nodes.length < 12"
          type="button"
          class="absolute inline-flex size-6 items-center justify-center rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] shadow-xs transition hover:border-[#E5B869] hover:text-[hsl(var(--foreground))] cursor-pointer"
          :aria-label="'在第 ' + (index + 1) + ' 步前插入'"
          title="在此处插入动作"
          @click="emit('insert', index)"
        >
          <Plus class="size-3.5" />
        </button>
      </div>

      <article
        class="rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-4 shadow-xs transition"
        :class="{
          'is-running': result?.status === 'running' || trial?.status === 'running',
          'opacity-60': !step.enabled,
        }"
      >
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="min-w-0 flex-1 space-y-2">
            <div class="flex flex-wrap items-center gap-2">
              <span
                class="inline-flex size-6 shrink-0 items-center justify-center rounded-full bg-[hsl(var(--muted))] text-xs font-semibold tabular-nums text-[hsl(var(--foreground))]"
              >
                {{ index + 1 }}
              </span>
              <span class="rounded-full px-2 py-0.5 text-[11px] font-medium" :class="categoryClass">
                {{ categoryLabel }}
              </span>
              <span class="inline-flex items-center gap-1 text-xs text-[hsl(var(--muted-foreground))]">
                <GitBranch v-if="step.type === 'condition_gate'" class="size-3.5" />
                <Play v-else class="size-3" />
                {{ stepNames[step.type] }}
              </span>
              <span
                v-if="!step.enabled"
                class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
              >
                已停用
              </span>
              <span
                v-else-if="step.on_error === 'continue'"
                class="rounded-full bg-[hsl(var(--muted)/0.7)] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
              >
                失败后继续
              </span>
            </div>

            <button
              type="button"
              class="block w-full text-left disabled:cursor-default"
              :disabled="locked"
              @click="emit('edit', index)"
            >
              <strong class="block break-words text-sm font-semibold text-[hsl(var(--foreground))]">
                {{ step.name || stepNames[step.type] }}
              </strong>
            </button>

            <div class="flex flex-wrap items-center gap-1.5">
              <span
                v-for="pill in pills"
                :key="pill"
                class="inline-flex items-center rounded-full border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.45)] px-2.5 py-0.5 text-[11px] text-[hsl(var(--foreground)/0.88)]"
              >
                {{ pill }}
              </span>
            </div>
          </div>

          <!-- 紧凑工具栏（移动端自动折行） -->
          <div class="actions flex flex-wrap items-center gap-1">
            <template v-if="canRun">
              <button
                v-if="activeTrialStepId === step.id"
                type="button"
                class="inline-flex items-center gap-1 rounded-full border border-rose-500/40 bg-rose-500/10 px-2.5 py-1 text-xs font-medium text-rose-600 transition hover:bg-rose-500/18 dark:text-rose-400 cursor-pointer"
                @click="stopStepTrial()"
              >
                <Square class="size-3" />
                停止试跑
              </button>
              <button
                v-else
                type="button"
                class="inline-flex items-center gap-1 rounded-full border border-[#E5B869]/55 bg-[#E5B869]/10 px-2.5 py-1 text-xs font-medium text-amber-800 transition hover:bg-[#E5B869]/22 disabled:cursor-not-allowed dark:text-[#E5B869] cursor-pointer"
                :disabled="Boolean(activeTrialStepId)"
                @click="startStepTrial(step)"
              >
                <FlaskConical class="size-3.5" />
                一键试跑
              </button>
            </template>

            <template v-if="!locked">
              <button type="button" aria-label="上移" title="上移一步" :disabled="index === 0" @click="change(index, -1)">
                <ArrowUp class="size-4" />
              </button>
              <button
                type="button"
                aria-label="下移"
                title="下移一步"
                :disabled="index === nodes.length - 1"
                @click="change(index, 1)"
              >
                <ArrowDown class="size-4" />
              </button>
              <button
                type="button"
                role="switch"
                aria-label="启用步骤"
                :aria-checked="step.enabled"
                :title="step.enabled ? '停用此步骤' : '启用此步骤'"
                :class="step.enabled ? 'text-emerald-600 dark:text-emerald-400' : ''"
                @click="change(index, 'toggle')"
              >
                <Power class="size-4" />
              </button>
              <button type="button" aria-label="编辑步骤" title="编辑参数" @click="emit('edit', index)">
                <Pencil class="size-4" />
              </button>
              <button type="button" class="text-rose-500" aria-label="删除步骤" title="删除步骤" @click="change(index, 'delete')">
                <Trash2 class="size-4" />
              </button>
            </template>
          </div>
        </div>

        <!-- 正式执行结果或单步试跑状态回执（严格由服务端 status 推导） -->
        <div
          v-if="result || trial"
          class="mt-3 flex flex-wrap items-center gap-2 border-t border-[hsl(var(--border)/0.55)] pt-2.5 text-xs"
        >
          <template v-if="trial">
            <span class="rounded-full px-2.5 py-0.5 font-medium tabular-nums" :class="statusColors[trial.status]">
              试跑 · {{ statusLabels[trial.status] }}
              <template v-if="trial.status !== 'running' && trial.duration_ms != null">
                {{ trial.duration_ms }} ms
              </template>
            </span>
            <span class="min-w-0 flex-1 break-words text-[hsl(var(--muted-foreground))]">
              {{ trial.error_message || trial.summary }}
            </span>
          </template>
          <template v-else-if="result">
            <span class="rounded-full px-2.5 py-0.5 font-medium tabular-nums" :class="statusColors[result.status]">
              {{ statusLabels[result.status] }}
              <template v-if="result.duration_ms != null"> {{ result.duration_ms }} ms</template>
            </span>
            <span
              v-if="result.error_message || result.message || result.summary"
              class="min-w-0 flex-1 break-words text-[hsl(var(--muted-foreground))]"
            >
              {{ result.error_message || result.message || result.summary }}
            </span>
          </template>
        </div>
      </article>
    </template>

    <!-- 底部新增按钮 -->
    <div v-if="!locked && nodes.length < 12" class="flex flex-col items-center pt-2">
      <span v-if="nodes.length > 0" aria-hidden="true" class="mb-2 h-5 w-px bg-[hsl(var(--border))]" />
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-full border border-dashed border-[#E5B869]/70 bg-[#E5B869]/8 px-5 py-2 text-xs font-medium text-[hsl(var(--foreground))] transition hover:border-[#E5B869] hover:bg-[#E5B869]/18 cursor-pointer"
        @click="emit('insert', nodes.length)"
      >
        <Plus class="size-4 text-[#E5B869]" />
        添加动作
      </button>
    </div>
  </div>
</template>

<style scoped>
.actions button:not(.rounded-full) {
  padding: 0.375rem;
  border-radius: 0.5rem;
  cursor: pointer;
}
.actions button:not(.rounded-full):enabled:hover {
  background: hsl(var(--muted));
}
.actions button:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}
.is-running {
  border-color: #E5B869;
}
@media (prefers-reduced-motion: no-preference) {
  .is-running {
    animation: glow 1.5s ease-in-out infinite alternate;
  }
  @keyframes glow {
    to {
      box-shadow: 0 0 0 4px #E5B86944;
    }
  }
}
</style>
