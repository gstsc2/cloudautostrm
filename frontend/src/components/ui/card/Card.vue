<script setup lang="ts">
import { type HTMLAttributes } from 'vue'
import { cn } from '@/lib/utils'

const props = defineProps<{
  class?: HTMLAttributes['class']
}>()
</script>

<template>
  <div
    :class="
      cn(
        'rounded-2xl border border-[hsl(var(--border)/0.9)] bg-[hsl(var(--card))] text-[hsl(var(--card-foreground))] shadow-[var(--mp-card-shadow)] dark:bg-[hsl(var(--card)/0.88)] dark:backdrop-blur-md',
        props.class,
      )
    "
  >
    <slot />
  </div>
</template>
