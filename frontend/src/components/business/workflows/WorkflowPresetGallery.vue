<script setup lang="ts">
import { ArrowRight, Plus, Sparkles, SlidersHorizontal, Zap } from 'lucide-vue-next'
import type { WorkflowPreset, WorkflowTrigger } from '@/api/workflows'
import { Button } from '@/components/ui/button'
import {
  WORKFLOW_STEP_NAMES,
  formatTriggerBadgeZh,
} from './workflowCatalogZh'

defineProps<{
  presets: WorkflowPreset[]
  canWrite: boolean
  busy: boolean
}>()

const emit = defineEmits<{
  create: [preset: WorkflowPreset]
  load: [preset: WorkflowPreset]
  blank: []
}>()

function triggerBadge(preset: WorkflowPreset): string {
  const trigger: WorkflowTrigger = {
    trigger_type: preset.trigger_type ?? 'manual',
    trigger_config: preset.trigger_config ?? {},
  }
  return formatTriggerBadgeZh(trigger)
}
</script>

<template>
  <section class="space-y-4" aria-label="一键开箱中文剧本画廊">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 class="flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
          <Sparkles class="size-4 text-[#E5B869]" />
          从精选自动化剧本快速开始
        </h2>
        <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
          挑选高频场景一键启用闭环，或载入画布按需调整步骤顺序与参数。
        </p>
      </div>
      <Button
        v-if="canWrite"
        type="button"
        variant="outline"
        size="sm"
        class="rounded-full"
        :disabled="busy"
        @click="emit('blank')"
      >
        <Plus class="mr-1.5 size-4" />
        从空白画布自由搭建
      </Button>
    </div>

    <div class="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
      <article
        v-for="preset in presets"
        :key="preset.preset_key ?? preset.key ?? preset.name"
        class="flex flex-col justify-between gap-4 rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-5 shadow-xs transition hover:border-[#E5B869]/65"
      >
        <div class="space-y-3">
          <div class="flex flex-wrap items-center gap-2">
            <span
              class="inline-flex items-center gap-1 rounded-full border border-[#E5B869]/45 bg-[#E5B869]/12 px-2.5 py-0.5 text-[11px] font-medium text-amber-800 dark:text-[#E5B869]"
            >
              <Zap class="size-3 shrink-0" />
              {{ triggerBadge(preset) }}
            </span>
          </div>

          <div>
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">
              {{ preset.name }}
            </h3>
            <p class="mt-1.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
              {{ preset.description || '按预设顺序自动联动执行多步任务。' }}
            </p>
          </div>

          <div v-if="preset.steps?.length" class="flex flex-wrap items-center gap-1.5 pt-1">
            <template v-for="(step, idx) in preset.steps" :key="step.id || idx">
              <span
                class="inline-flex items-center rounded-full bg-[hsl(var(--muted)/0.75)] px-2.5 py-0.5 text-[11px] text-[hsl(var(--foreground)/0.9)]"
              >
                {{ idx + 1 }}. {{ step.name || WORKFLOW_STEP_NAMES[step.type] }}
              </span>
              <ArrowRight
                v-if="idx < preset.steps.length - 1"
                class="size-3 shrink-0 text-[hsl(var(--muted-foreground)/0.7)]"
              />
            </template>
          </div>
        </div>

        <div
          v-if="canWrite"
          class="flex flex-wrap items-center gap-2 border-t border-[hsl(var(--border)/0.55)] pt-3"
        >
          <Button
            type="button"
            size="sm"
            class="min-w-[min(8.5rem,100%)] flex-1 rounded-full"
            :disabled="busy"
            @click="emit('create', preset)"
          >
            一键创建并启用
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            class="min-w-[min(8.5rem,100%)] flex-1 rounded-full"
            :disabled="busy"
            @click="emit('load', preset)"
          >
            <SlidersHorizontal class="mr-1 size-3.5" />
            载入画布微调
          </Button>
        </div>
      </article>
    </div>
  </section>
</template>
