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
      role="dialog"
      aria-modal="true"
      class="fixed inset-0 z-[80] flex items-end justify-center bg-black/45 p-2 backdrop-blur-[4px] sm:items-center sm:p-5"
      @click.self="emit('close')"
    >
      <div
        class="modal-surface relative flex max-h-[91dvh] w-full flex-col overflow-hidden rounded-[24px] sm:max-h-[88vh] sm:rounded-[28px]"
        :class="width || 'max-w-2xl'"
      >
        <header class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border)/0.45)] px-4 py-3.5 sm:px-5 sm:py-4">
          <div class="min-w-0">
            <h3 class="truncate text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base">{{ title }}</h3>
            <p v-if="subtitle" class="mt-1 text-[11.5px] text-[hsl(var(--muted-foreground))] sm:text-xs">{{ subtitle }}</p>
          </div>
          <button
            type="button"
            class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
            aria-label="关闭"
            @click="emit('close')"
          >
            <X class="h-4 w-4" />
          </button>
        </header>
        <div class="flex-1 overflow-y-auto overscroll-contain px-4 py-3.5 sm:px-5 sm:py-4">
          <slot />
        </div>
        <footer
          v-if="$slots.footer"
          class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border)/0.45)] bg-[hsl(var(--muted)/0.25)] px-4 py-3 sm:px-5"
        >
          <slot name="footer" />
        </footer>
      </div>
    </div>
  </Teleport>
</template>
