<script setup lang="ts">
import { X } from 'lucide-vue-next'

defineProps<{
  open: boolean
  title: string
  subtitle?: string
  /** 内层容器最大宽度，直接传 tailwind 类，如 max-w-4xl */
  width?: string
}>()

const emit = defineEmits<{ close: [] }>()
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-[60] flex items-start justify-center overflow-y-auto bg-black/50 p-4 sm:p-6"
      @click.self="emit('close')"
    >
      <div
        class="flex max-h-[92vh] w-full flex-col rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-2xl"
        :class="width || 'max-w-2xl'"
      >
        <header class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border))] px-5 py-4">
          <div class="min-w-0">
            <h3 class="truncate text-base font-semibold text-[hsl(var(--foreground))]">{{ title }}</h3>
            <p v-if="subtitle" class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">{{ subtitle }}</p>
          </div>
          <button type="button" class="icon-action shrink-0" aria-label="关闭" @click="emit('close')">
            <X class="h-4 w-4" />
          </button>
        </header>
        <div class="flex-1 overflow-y-auto px-5 py-4">
          <slot />
        </div>
        <footer
          v-if="$slots.footer"
          class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3"
        >
          <slot name="footer" />
        </footer>
      </div>
    </div>
  </Teleport>
</template>
