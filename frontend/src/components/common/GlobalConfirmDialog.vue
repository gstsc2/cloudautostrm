<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useConfirmDialogState } from '@/composables/useConfirmDialog'

const { state, confirmAction, cancelAction } = useConfirmDialogState()
const inputRef = ref<InstanceType<typeof Input> | null>(null)
const dialogSurfaceRef = ref<HTMLElement | null>(null)

watch(
  () => [state.open, state.openSeq] as const,
  async ([open]) => {
    if (!open) return
    await nextTick()
    if (state.mode === 'prompt') {
      const el = (inputRef.value as any)?.$el as HTMLInputElement | undefined
      if (el && typeof el.focus === 'function') {
        el.focus()
        if (typeof el.select === 'function') el.select()
        return
      }
    }
    dialogSurfaceRef.value?.focus()
  },
)

function onWindowKeydown(e: KeyboardEvent) {
  if (!state.open) return
  if (e.key === 'Escape') {
    e.preventDefault()
    e.stopPropagation()
    cancelAction()
  }
}

onMounted(() => {
  window.addEventListener('keydown', onWindowKeydown, true)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onWindowKeydown, true)
})
</script>

<template>
  <Teleport to="body">
    <Transition name="fade">
      <div
        v-if="state.open"
        class="fixed inset-0 z-[110] flex items-center justify-center bg-black/45 p-4 backdrop-blur-sm"
        @click.self="cancelAction"
      >
        <div
          ref="dialogSurfaceRef"
          tabindex="-1"
          class="modal-surface w-full max-w-md max-h-[90dvh] overflow-y-auto rounded-[24px] p-5 shadow-2xl outline-none sm:rounded-[28px] sm:p-6"
          role="dialog"
          aria-modal="true"
          :aria-label="state.title"
        >
          <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
            {{ state.title }}
          </h3>
          <p
            v-if="state.description"
            class="mt-2 whitespace-pre-line text-xs leading-relaxed text-[hsl(var(--muted-foreground))]"
          >
            {{ state.description }}
          </p>

          <form v-if="state.mode === 'prompt'" class="mt-4 space-y-4" @submit.prevent="confirmAction">
            <Input
              ref="inputRef"
              v-model="state.value"
              :placeholder="state.placeholder"
              class="h-10 text-sm"
            />
            <div class="flex items-center justify-end gap-2">
              <Button type="button" variant="outline" size="sm" @click="cancelAction">
                {{ state.cancelText }}
              </Button>
              <Button
                type="submit"
                size="sm"
                :variant="state.variant === 'destructive' ? 'destructive' : 'default'"
                :disabled="state.required && !state.value.trim()"
              >
                {{ state.confirmText }}
              </Button>
            </div>
          </form>

          <div v-else class="mt-5 flex items-center justify-end gap-2">
            <Button type="button" variant="outline" size="sm" @click="cancelAction">
              {{ state.cancelText }}
            </Button>
            <Button
              type="button"
              size="sm"
              :variant="state.variant === 'destructive' ? 'destructive' : 'default'"
              @click="confirmAction"
            >
              {{ state.confirmText }}
            </Button>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>
