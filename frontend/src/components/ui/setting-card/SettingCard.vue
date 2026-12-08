<script setup lang="ts">
import type { Component } from 'vue'

defineProps<{
  title?: string
  description?: string
  icon?: Component
}>()
</script>

<template>
  <section class="glass-card border border-[hsl(var(--border))] p-4 shadow-sm transition-all duration-200 hover:border-[hsl(var(--cinema-gold)/0.45)] sm:p-6">
    <header
      v-if="title || $slots.header || $slots.actions"
      class="mb-5 flex flex-wrap items-start justify-between gap-x-3.5 gap-y-3"
    >
      <div class="flex min-w-[min(12.5rem,100%)] flex-1 items-start gap-3">
        <div
          v-if="icon"
          class="mp-icon-badge h-10 w-10 shrink-0"
        >
          <component :is="icon" class="h-5 w-5" />
        </div>
        <div class="min-w-0 flex-1">
          <h3 v-if="title" class="break-words text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))]">{{ title }}</h3>
          <p v-if="description" class="mt-0.5 break-words text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">{{ description }}</p>
          <slot name="header" />
        </div>
      </div>
      <div v-if="$slots.actions" class="flex max-w-full shrink-0 flex-wrap items-center gap-2">
        <slot name="actions" />
      </div>
    </header>
    <div class="space-y-4">
      <slot />
    </div>
    <footer v-if="$slots.footer" class="mt-5 flex flex-wrap items-center gap-3 border-t border-[hsl(var(--border)/0.7)] pt-4">
      <slot name="footer" />
    </footer>
  </section>
</template>
