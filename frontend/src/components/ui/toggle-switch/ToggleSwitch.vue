<script setup lang="ts">
const props = defineProps<{
  modelValue: boolean
  disabled?: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
}>()

function toggle() {
  if (props.disabled) return
  emit('update:modelValue', !props.modelValue)
}
</script>

<template>
  <button
    type="button"
    role="switch"
    :aria-checked="modelValue"
    :disabled="disabled"
    class="relative inline-flex h-5.5 w-10 shrink-0 cursor-pointer items-center rounded-full transition-all duration-200 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[hsl(var(--ring))] focus-visible:ring-offset-2 focus-visible:ring-offset-[hsl(var(--background))] disabled:cursor-not-allowed disabled:opacity-50"
    :class="modelValue ? 'mp-gradient-btn shadow-sm' : 'bg-[hsl(var(--muted))] border border-[hsl(var(--border))]'"
    @click="toggle"
  >
    <span
      class="absolute top-0.5 h-4 w-4 rounded-full shadow-sm transition-all duration-200"
      :class="modelValue ? 'left-[21px] bg-[hsl(var(--primary-foreground))]' : 'left-0.5 bg-[hsl(var(--card))]'"
    />
  </button>
</template>
