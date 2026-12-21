<script lang="ts">
// 模块级嵌套弹窗 Body 滚动锁与顶层 ESC 栈（支持多层嵌套弹窗引用计数不提前解锁）
let activeModalLockCount = 0
let savedBodyOverflow = ''
const openModalStack: symbol[] = []

export function getActiveModalLockCount(): number {
  return activeModalLockCount
}

export function resetModalLockStateForTest(): void {
  activeModalLockCount = 0
  savedBodyOverflow = ''
  openModalStack.length = 0
  if (typeof document !== 'undefined' && document.body) {
    document.body.style.overflow = ''
  }
}
</script>

<script setup lang="ts">
import type { Component } from 'vue'
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { X } from 'lucide-vue-next'

export type BaseModalSize = 'sm' | 'md' | 'lg' | 'xl' | 'full'

const props = withDefaults(
  defineProps<{
    open: boolean
    title?: string
    subtitle?: string
    icon?: Component
    size?: BaseModalSize
    /** 自定义最大宽度 tailwind 类（优先于 size） */
    width?: string
    /** 遮罩层级类，默认 z-[80] */
    zClass?: string
    /** 附加在 .modal-surface 上的类 */
    contentClass?: string
    /** 内容滚动区内边距类 */
    bodyClass?: string
    /** 隐藏内置 header（适合完全自定义头部的场景） */
    hideHeader?: boolean
    /** 是否显示右上角关闭按钮 */
    showClose?: boolean
    /** 是否允许点击遮罩关闭 */
    closeOnBackdrop?: boolean
    /** 是否允许按 ESC 关闭 */
    closeOnEsc?: boolean
    /** 表单脏态：为 true 时点击遮罩或 ESC 触发 blocked-close 而不直接关闭 */
    dirty?: boolean
    /** 关闭前异步/同步拦截钩子，返回 false 阻止关闭 */
    beforeClose?: (reason: 'backdrop' | 'esc' | 'button') => boolean | Promise<boolean>
    /** 无 title 时的无障碍标签 */
    ariaLabel?: string
  }>(),
  {
    size: 'md',
    zClass: 'z-[80]',
    bodyClass: 'px-4 py-3.5 sm:px-5 sm:py-4',
    hideHeader: false,
    showClose: true,
    closeOnBackdrop: true,
    closeOnEsc: true,
    dirty: false,
  },
)

const emit = defineEmits<{
  close: []
  'update:open': [value: boolean]
  'blocked-close': [reason: 'backdrop' | 'esc']
}>()

const SIZE_CLASS_MAP: Record<BaseModalSize, string> = {
  sm: 'max-w-md',
  md: 'max-w-xl',
  lg: 'max-w-3xl',
  xl: 'max-w-5xl',
  full: 'max-w-[96vw]',
}

const resolvedWidthClass = computed(() => props.width || SIZE_CLASS_MAP[props.size] || SIZE_CLASS_MAP.md)

const instanceToken = Symbol('BaseModal')
const titleId = `base-modal-title-${Math.random().toString(36).slice(2, 10)}`
const dialogRef = ref<HTMLElement | null>(null)
let holdingLock = false
let previousActiveElement: HTMLElement | null = null

function acquireScrollLock(): void {
  if (holdingLock || typeof document === 'undefined' || !document.body) return
  if (activeModalLockCount === 0) {
    savedBodyOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
  }
  activeModalLockCount += 1
  holdingLock = true
  if (!openModalStack.includes(instanceToken)) {
    openModalStack.push(instanceToken)
  }
}

function releaseScrollLock(): void {
  if (!holdingLock || typeof document === 'undefined' || !document.body) return
  holdingLock = false
  activeModalLockCount = Math.max(0, activeModalLockCount - 1)
  const idx = openModalStack.lastIndexOf(instanceToken)
  if (idx !== -1) openModalStack.splice(idx, 1)
  if (activeModalLockCount === 0) {
    document.body.style.overflow = savedBodyOverflow
  }
}

function getFocusableElements(root: HTMLElement): HTMLElement[] {
  const selector = [
    'a[href]',
    'button:not([disabled])',
    'input:not([disabled]):not([type="hidden"])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    '[tabindex]:not([tabindex="-1"])',
  ].join(',')
  return Array.from(root.querySelectorAll<HTMLElement>(selector)).filter(
    (el) => el.tabIndex >= 0 && !el.matches(':disabled') && el.getClientRects().length > 0
      && !el.closest('[hidden], [inert], [aria-hidden="true"]'),
  )
}

async function requestClose(reason: 'backdrop' | 'esc' | 'button'): Promise<void> {
  if (reason === 'backdrop' && !props.closeOnBackdrop) return
  if (reason === 'esc' && !props.closeOnEsc) return
  if (props.dirty && (reason === 'backdrop' || reason === 'esc')) {
    emit('blocked-close', reason)
    return
  }
  if (props.beforeClose) {
    const allowed = await props.beforeClose(reason)
    if (!allowed) return
  }
  emit('update:open', false)
  emit('close')
}

function onKeydown(e: KeyboardEvent): void {
  if (!props.open) return
  const isTopmost = openModalStack[openModalStack.length - 1] === instanceToken
  if (!isTopmost) return

  if (e.key === 'Escape') {
    e.preventDefault()
    void requestClose('esc')
    return
  }

  if (e.key === 'Tab' && dialogRef.value) {
    const focusables = getFocusableElements(dialogRef.value)
    if (focusables.length === 0) {
      e.preventDefault()
      dialogRef.value.focus()
      return
    }
    const first = focusables[0]
    const last = focusables[focusables.length - 1]
    const active = document.activeElement as HTMLElement | null
    if (e.shiftKey) {
      if (!active || active === first || !focusables.includes(active)) {
        e.preventDefault()
        last.focus()
      }
    } else if (!active || active === last || !focusables.includes(active)) {
      e.preventDefault()
      first.focus()
    }
  }
}

watch(
  () => props.open,
  async (isOpen) => {
    if (typeof window === 'undefined') return
    if (isOpen) {
      previousActiveElement = document.activeElement as HTMLElement | null
      acquireScrollLock()
      window.addEventListener('keydown', onKeydown)
      await nextTick()
      if (props.open && openModalStack.at(-1) === instanceToken && dialogRef.value) {
        const focusables = getFocusableElements(dialogRef.value)
        if (focusables.length > 0) {
          focusables[0].focus({ preventScroll: true })
        } else {
          dialogRef.value.focus({ preventScroll: true })
        }
      }
    } else {
      window.removeEventListener('keydown', onKeydown)
      releaseScrollLock()
      if (previousActiveElement && typeof previousActiveElement.focus === 'function') {
        try {
          previousActiveElement.focus({ preventScroll: true })
        } catch {
          // ignore detached element focus error
        }
      }
      previousActiveElement = null
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  if (typeof window !== 'undefined') {
    window.removeEventListener('keydown', onKeydown)
  }
  releaseScrollLock()
  previousActiveElement = null
})
</script>

<template>
  <Teleport to="body">
    <Transition name="fade">
      <div
        v-if="open"
        class="modal-backdrop fixed inset-0 flex items-end justify-center p-2 sm:items-center sm:p-5"
        :class="zClass"
        @click.self="requestClose('backdrop')"
      >
        <div
          ref="dialogRef"
          role="dialog"
          aria-modal="true"
          :aria-labelledby="!hideHeader && title ? titleId : undefined"
          :aria-label="hideHeader || !title ? ariaLabel || title || '对话框' : undefined"
          tabindex="-1"
          class="modal-surface relative flex max-h-[90dvh] w-full flex-col overflow-hidden rounded-[24px] outline-none sm:rounded-[28px]"
          :class="[resolvedWidthClass, contentClass]"
        >
          <template v-if="hideHeader">
            <slot />
          </template>
          <template v-else>
            <header
              class="modal-header relative z-10 flex shrink-0 flex-wrap items-start justify-between gap-x-2.5 gap-y-2.5 px-4 py-3.5 sm:flex-nowrap sm:gap-x-3 sm:px-5 sm:py-4"
            >
              <div class="flex min-w-0 flex-1 items-start gap-2.5">
                <slot name="header">
                  <span
                    v-if="icon"
                    class="mt-0.5 inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))] ring-1 ring-[hsl(var(--primary)/0.22)]"
                  >
                    <component :is="icon" class="h-3.5 w-3.5" />
                  </span>
                  <div class="min-w-0 flex-1">
                    <h3
                      v-if="title"
                      :id="titleId"
                      class="truncate text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base"
                    >
                      {{ title }}
                    </h3>
                    <p v-if="subtitle" class="mt-1 text-[11.5px] text-[hsl(var(--muted-foreground))] sm:text-xs">
                      {{ subtitle }}
                    </p>
                  </div>
                </slot>
              </div>
              <div
                v-if="$slots['header-extra']"
                class="order-3 flex w-full flex-wrap items-center gap-1.5 sm:order-2 sm:w-auto sm:shrink-0 sm:flex-nowrap"
              >
                <slot name="header-extra" />
              </div>
              <button
                v-if="showClose"
                type="button"
                class="order-2 shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer sm:order-3"
                aria-label="关闭"
                @click="requestClose('button')"
              >
                <X class="h-4 w-4" />
              </button>
            </header>

            <div
              class="relative z-10 flex-1 overflow-y-auto overscroll-contain"
              :class="bodyClass"
            >
              <slot />
            </div>

            <footer
              v-if="$slots.footer"
              class="modal-footer relative z-10 flex shrink-0 flex-wrap items-center justify-end gap-2 px-4 py-3 sm:px-5"
            >
              <slot name="footer" />
            </footer>
          </template>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>
