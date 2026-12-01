<script setup lang="ts">
import { computed, onBeforeUnmount, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    open: boolean
    onClose: () => void
    side?: 'left' | 'right'
    widthClass?: string
  }>(),
  {
    side: 'left',
    widthClass: 'w-[288px]',
  },
)

const transitionName = computed(() => (props.side === 'right' ? 'sheet-right' : 'sheet'))

watch(
  () => props.open,
  (value) => {
    if (value) {
      document.body.style.overflow = 'hidden'
    } else {
      document.body.style.overflow = ''
    }
  },
)

onBeforeUnmount(() => {
  document.body.style.overflow = ''
})
</script>

<template>
  <Teleport to="body">
    <Transition :name="transitionName">
      <div
        v-if="open"
        class="fixed inset-0 flex"
        :class="side === 'right' ? 'z-[60] justify-end' : 'z-50 justify-start'"
      >
        <!-- Overlay -->
        <div
          class="absolute inset-0 bg-black/55 backdrop-blur-sm transition-opacity"
          @click="onClose"
        />
        <!-- Panel -->
        <div
          class="relative z-10 flex h-full flex-col bg-[hsl(var(--card)/0.96)] backdrop-blur-2xl shadow-2xl transition-transform"
          :class="[
            widthClass,
            side === 'right'
              ? 'border-l border-[hsl(var(--border)/0.8)]'
              : 'border-r border-[hsl(var(--border)/0.8)]',
          ]"
        >
          <slot />
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.sheet-enter-active,
.sheet-leave-active,
.sheet-right-enter-active,
.sheet-right-leave-active {
  transition: opacity 0.22s ease;
}
.sheet-enter-active > div:last-child,
.sheet-leave-active > div:last-child,
.sheet-right-enter-active > div:last-child,
.sheet-right-leave-active > div:last-child {
  transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1);
}
.sheet-enter-from,
.sheet-leave-to,
.sheet-right-enter-from,
.sheet-right-leave-to {
  opacity: 0;
}
.sheet-enter-from > div:last-child,
.sheet-leave-to > div:last-child {
  transform: translateX(-100%);
}
.sheet-right-enter-from > div:last-child,
.sheet-right-leave-to > div:last-child {
  transform: translateX(100%);
}
</style>
