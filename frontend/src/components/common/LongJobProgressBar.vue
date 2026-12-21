<script setup lang="ts">
import { computed } from 'vue'
import { progressLabel, selfcheckText } from '@/lib/operationLogLabels'

const props = defineProps<{
  running: boolean
  label: string
  stage?: string
  done?: number
  total?: number
  percent?: number | null
  message?: string
  elapsedSec?: number
  etaSec?: number | null
  errorMessage?: string | null
  cancellable?: boolean
  cancelLabel?: string
}>()

const emit = defineEmits<{
  cancel: []
}>()

const stageDisplay = computed(() => progressLabel(props.stage || ''))
</script>

<template>
  <div
    v-if="running || errorMessage"
    class="rounded-xl border px-3.5 py-2.5 text-xs transition-all"
    :class="
      errorMessage
        ? 'border-destructive/30 bg-destructive/5 text-destructive'
        : 'border-primary/25 bg-primary/5 text-foreground'
    "
  >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2 font-medium">
        <span
          v-if="running"
          class="inline-block h-2 w-2 animate-pulse rounded-full bg-primary"
        />
        <span>{{ label }}</span>
        <span v-if="stageDisplay" class="rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
          {{ stageDisplay }}
        </span>
      </div>
      <div class="flex items-center gap-2 text-[11px] text-muted-foreground">
        <span v-if="total && total > 0">{{ done ?? 0 }}/{{ total }}</span>
        <span v-if="percent !== null && percent !== undefined">{{ percent }}%</span>
        <span v-if="running">已用 {{ elapsedSec ?? 0 }} 秒</span>
        <span v-if="running && etaSec">预计剩余 {{ etaSec }} 秒</span>
        <button
          v-if="running && cancellable"
          type="button"
          class="rounded border border-border/60 bg-background px-2 py-0.5 text-[11px] text-foreground hover:bg-muted"
          @click="emit('cancel')"
        >
          {{ cancelLabel || '取消观察' }}
        </button>
      </div>
    </div>

    <div v-if="running" class="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-muted">
      <div
        v-if="percent !== null && percent !== undefined"
        class="h-full rounded-full bg-primary transition-all duration-300"
        :style="{ width: `${percent}%` }"
      />
      <div
        v-else
        class="h-full w-1/3 animate-pulse rounded-full bg-primary/70"
      />
    </div>

    <p v-if="errorMessage" class="mt-1.5 text-[11px] text-destructive">
      {{ selfcheckText(errorMessage) }}
    </p>
    <p v-else-if="message" class="mt-1.5 truncate text-[11px] text-muted-foreground">
      {{ selfcheckText(message) }}
    </p>
  </div>
</template>
