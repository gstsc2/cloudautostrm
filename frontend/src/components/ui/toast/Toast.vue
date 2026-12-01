<script lang="ts">
import { cva, type VariantProps } from 'class-variance-authority'

export const toastVariants = cva(
  'group pointer-events-auto relative flex w-full items-center justify-between gap-3 overflow-hidden rounded-2xl border p-4 pr-8 shadow-xl backdrop-blur-xl transition-all data-[swipe=cancel]:translate-x-0 data-[swipe=end]:translate-x-[var(--radix-toast-swipe-end-x)] data-[swipe=move]:translate-x-[var(--radix-toast-swipe-move-x)] data-[swipe=move]:transition-none data-[state=open]:animate-[toast-slide-in_0.3s_ease-out] data-[state=closed]:animate-[toast-slide-out_0.2s_ease-in_forwards]',
  {
    variants: {
      variant: {
        default: 'border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.92)] text-[hsl(var(--foreground))]',
        destructive:
          'border-rose-500/40 bg-rose-600/95 text-white',
        success:
          'border-emerald-500/40 bg-emerald-600/95 text-white',
      },
    },
    defaultVariants: {
      variant: 'default',
    },
  },
)

export type ToastVariants = VariantProps<typeof toastVariants>
</script>

<script setup lang="ts">
import { computed, ref, type HTMLAttributes } from 'vue'
import {
  ToastRoot,
  type ToastRootEmits,
  ToastTitle,
  ToastDescription,
  ToastClose,
} from 'radix-vue'
import { copyDiagnosticText } from '@/lib/errorCatalog'
import { cn } from '@/lib/utils'
import type { ToastVariant } from '@/composables/useToast'

interface Props {
  title: string
  description?: string
  diagnostic?: string
  variant?: ToastVariant
  open?: boolean
  duration?: number
  class?: HTMLAttributes['class']
}

const props = withDefaults(defineProps<Props>(), {
  variant: 'default',
  open: true,
  duration: 4000,
})

const emit = defineEmits<ToastRootEmits>()
const copied = ref(false)

const rootClass = computed(() =>
  cn(toastVariants({ variant: props.variant }), props.class),
)

async function handleCopyDiagnostic() {
  if (!props.diagnostic) return
  const ok = await copyDiagnosticText(props.diagnostic)
  if (ok) {
    copied.value = true
    setTimeout(() => {
      copied.value = false
    }, 1800)
  }
}
</script>

<template>
  <ToastRoot
    :open="props.open"
    :duration="props.duration"
    :class="rootClass"
    @update:open="(val) => emit('update:open', val)"
  >
    <div class="grid gap-1">
      <ToastTitle class="text-sm font-semibold">
        {{ title }}
      </ToastTitle>
      <ToastDescription v-if="description" class="text-xs opacity-90">
        {{ description }}
      </ToastDescription>
      <div v-if="diagnostic" class="mt-1">
        <button
          type="button"
          class="inline-flex items-center rounded-md border border-white/30 bg-white/10 px-2 py-0.5 text-[11px] font-medium hover:bg-white/20 transition cursor-pointer"
          @click.stop="handleCopyDiagnostic"
        >
          {{ copied ? '已复制诊断信息' : '复制诊断' }}
        </button>
      </div>
    </div>
    <ToastClose
      class="absolute right-2.5 top-2.5 rounded-lg p-1 opacity-60 transition-opacity group-hover:opacity-100 focus:opacity-100 focus:outline-none focus:ring-2"
    >
      <svg
        xmlns="http://www.w3.org/2000/svg"
        width="14"
        height="14"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="2"
        stroke-linecap="round"
        stroke-linejoin="round"
      >
        <path d="M18 6 6 18" />
        <path d="m6 6 12 12" />
      </svg>
    </ToastClose>
  </ToastRoot>
</template>
