<script setup lang="ts">
import { type HTMLAttributes, useAttrs } from 'vue'
import { cn } from '@/lib/utils'

interface Props {
  class?: HTMLAttributes['class']
  type?: string
  placeholder?: string
  modelValue?: string | number
  disabled?: boolean
}

const props = defineProps<Props>()

const emit = defineEmits<{
  'update:modelValue': [value: string]
}>()

const attrs = useAttrs()

function onInput(event: Event) {
  emit('update:modelValue', (event.target as HTMLInputElement).value)
}
</script>

<template>
  <input
    :type="props.type ?? 'text'"
    :value="props.modelValue"
    :placeholder="props.placeholder"
    :disabled="props.disabled"
    :class="
      cn(
        'flex h-10 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background)/0.82)] px-3.5 py-2 text-sm text-[hsl(var(--foreground))] transition-all duration-200 file:border-0 file:bg-transparent file:text-sm file:font-medium placeholder:text-[hsl(var(--muted-foreground)/0.75)] hover:border-[hsl(var(--primary)/0.45)] focus-visible:border-[hsl(var(--ring))] focus-visible:bg-[hsl(var(--background))] focus-visible:outline-none focus-visible:ring-3 focus-visible:ring-[hsl(var(--ring)/0.2)] disabled:cursor-not-allowed disabled:opacity-50',
        props.class,
      )
    "
    v-bind="attrs"
    @input="onInput"
  />
</template>
