<script setup lang="ts">
import type { Component } from 'vue'
import { SlidersHorizontal, X } from 'lucide-vue-next'

defineProps<{
  open: boolean
  title: string
  subtitle?: string
  /** 可选头部圆角图标徽章，默认使用 SlidersHorizontal 与「手动整理」风格一致 */
  icon?: Component
  /** 内层容器最大宽度，直接传 tailwind 类，如 max-w-4xl */
  width?: string
  /** 外层遮罩层级类，默认 z-[80]；嵌套在更高层级看板弹窗内可传 z-[90] */
  zClass?: string
}>()

const emit = defineEmits<{ close: [] }>()
</script>

<template>
  <Teleport to="body">
    <Transition name="fade">
      <div
        v-if="open"
        role="dialog"
        aria-modal="true"
        class="modal-backdrop fixed inset-0 flex items-end justify-center p-2 sm:items-center sm:p-5"
        :class="zClass || 'z-[80]'"
        @click.self="emit('close')"
      >
        <div
          class="modal-surface relative flex max-h-[91dvh] w-full flex-col overflow-hidden rounded-[24px] sm:max-h-[88dvh] sm:rounded-[28px]"
          :class="width || 'max-w-[740px]'"
        >
          <header class="modal-header relative z-10 flex items-start justify-between gap-3 px-4 py-3.5 sm:px-5 sm:py-4">
            <div class="flex min-w-0 flex-1 items-start gap-2.5">
              <span class="mt-0.5 inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))] ring-1 ring-[hsl(var(--primary)/0.22)]">
                <component :is="icon || SlidersHorizontal" class="h-3.5 w-3.5" />
              </span>
              <div class="min-w-0 flex-1">
                <h3 class="truncate text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base">{{ title }}</h3>
                <p v-if="subtitle" class="mt-1 text-[11.5px] text-[hsl(var(--muted-foreground))] sm:text-xs">{{ subtitle }}</p>
              </div>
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
          <div class="relative z-10 flex-1 overflow-y-auto overscroll-contain px-4 py-3.5 sm:px-5 sm:py-4">
            <slot />
          </div>
          <footer
            v-if="$slots.footer"
            class="modal-footer relative z-10 flex items-center justify-end gap-2 px-4 py-3 sm:px-5"
          >
            <slot name="footer" />
          </footer>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>
