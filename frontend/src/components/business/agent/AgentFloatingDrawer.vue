<script setup lang="ts">
import { onBeforeUnmount, onMounted, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useAgentDrawer } from '@/composables/useAgentDrawer'
import AgentWorkspace from './AgentWorkspace.vue'

const route = useRoute()
const { drawerOpen, closeDrawer, retainOverlayObserver, releaseOverlayObserver } = useAgentDrawer()

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && drawerOpen.value) {
    closeDrawer()
  }
}

watch(
  () => route.fullPath,
  () => {
    if (drawerOpen.value) {
      closeDrawer()
    }
  },
)

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  retainOverlayObserver()
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  releaseOverlayObserver()
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="drawerOpen && route.path !== '/agent'"
      data-agent-overlay="drawer"
      class="fixed inset-0 z-50 flex justify-end"
    >
      <div
        class="fixed inset-0 bg-black/40 backdrop-blur-[2px] transition-opacity"
        @click="closeDrawer"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label="AI 智能体助手"
        class="relative z-10 flex h-full w-full max-w-[500px] flex-col border-l border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.97)] shadow-2xl backdrop-blur-2xl"
      >
        <AgentWorkspace mode="drawer" @close-drawer="closeDrawer" />
      </div>
    </div>
  </Teleport>
</template>
