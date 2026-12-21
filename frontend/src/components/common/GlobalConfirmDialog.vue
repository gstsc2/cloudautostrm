<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { nextTick, ref, watch } from 'vue'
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
</script>

<template>
  <BaseModal
      :open="Boolean(state.open)"
      hide-header
      width="max-w-md"
      z-class="z-[95]"
      content-class="overflow-y-auto p-5 sm:p-6"
      @close="cancelAction"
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
        </BaseModal>
</template>
