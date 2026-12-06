<script setup lang="ts">
import type { Component } from 'vue'

defineProps<{
  title: string
  subtitle?: string
  icon?: Component
}>()
</script>

<template>
  <header class="mp-page-header shrink-0 px-4 pt-6 pb-5 sm:px-6">
    <div class="mx-auto max-w-[1440px]">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="flex min-w-0 items-center gap-3.5">
          <div v-if="icon" class="mp-icon-badge h-11 w-11 shrink-0">
            <component :is="icon" class="h-5 w-5" />
          </div>
          <div class="min-w-0">
            <h1 class="truncate text-xl font-bold tracking-tight text-[hsl(var(--foreground))] sm:text-2xl">
              {{ title }}
            </h1>
            <p v-if="subtitle" class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))] sm:text-sm">
              {{ subtitle }}
            </p>
          </div>
        </div>
        <div v-if="$slots.actions" class="flex flex-wrap items-center gap-2">
          <slot name="actions" />
        </div>
      </div>

      <div v-if="$slots.tabs" class="mt-4">
        <slot name="tabs" />
      </div>
    </div>
  </header>
</template>
