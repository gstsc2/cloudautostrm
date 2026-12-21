<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterView, useRoute } from 'vue-router'
import MobileNav from '@/components/layout/MobileNav.vue'
import Header from '@/components/layout/Header.vue'
import CommandPalette from '@/components/layout/CommandPalette.vue'
import OnboardingTour from '@/components/onboarding/OnboardingTour.vue'
import AgentFloatingDrawer from '@/components/business/agent/AgentFloatingDrawer.vue'
import FloatingAgentMascot from '@/components/business/agent/FloatingAgentMascot.vue'

const route = useRoute()
const mainScrollRef = ref<HTMLElement | null>(null)
const swUpdateAvailable = ref(false)

let focusOutTimer: number | null = null

function resetWindowScroll() {
  if (typeof window !== 'undefined' && (window.scrollY !== 0 || window.scrollX !== 0)) {
    window.scrollTo(0, 0)
  }
}

function onVisualViewportResize() {
  resetWindowScroll()
}

function onFocusOut() {
  if (focusOutTimer !== null) {
    window.clearTimeout(focusOutTimer)
  }
  focusOutTimer = window.setTimeout(() => {
    focusOutTimer = null
    resetWindowScroll()
  }, 120)
}

watch(
  () => route.path,
  () => {
    resetWindowScroll()
    if (!route.hash && mainScrollRef.value) {
      mainScrollRef.value.scrollTop = 0
    }
  },
)

function onSwUpdated() {
  swUpdateAvailable.value = true
}

function reloadApp() {
  window.location.reload()
}

onMounted(() => {
  window.addEventListener('cloudautostrm:sw-updated', onSwUpdated)
  window.addEventListener('focusout', onFocusOut)
  window.visualViewport?.addEventListener('resize', onVisualViewportResize)
  resetWindowScroll()
})

onUnmounted(() => {
  window.removeEventListener('cloudautostrm:sw-updated', onSwUpdated)
  window.removeEventListener('focusout', onFocusOut)
  window.visualViewport?.removeEventListener('resize', onVisualViewportResize)
  if (focusOutTimer !== null) {
    window.clearTimeout(focusOutTimer)
    focusOutTimer = null
  }
})
</script>

<template>
  <div class="mp-app-bg fixed inset-0 flex flex-col overflow-hidden text-[hsl(var(--foreground))]">
    <!-- F-052 PWA 新版本轻提示条 -->
    <div
      v-if="swUpdateAvailable"
      class="fixed bottom-[calc(82px+env(safe-area-inset-bottom,0px))] left-1/2 z-50 flex -translate-x-1/2 items-center gap-3 rounded-full border border-amber-400/40 bg-[#14141a]/95 px-4 py-2 text-xs text-amber-100 shadow-lg backdrop-blur md:bottom-5"
    >
      <button type="button" class="font-medium text-amber-300 hover:underline" @click="reloadApp">
        有新版本，点此刷新
      </button>
      <button
        type="button"
        class="text-[11px] text-neutral-400 hover:text-neutral-200"
        aria-label="忽略提示"
        @click="swUpdateAvailable = false"
      >
        ✕
      </button>
    </div>

    <!-- Full-width Cinema × Swiss Editorial shell (F-079: mobile uses bottom MobileNav exclusively) -->
    <Header />

    <!-- Main full-width gallery canvas (bottom padding clears floating mascot on desktop) -->
    <main ref="mainScrollRef" class="flex-1 overflow-auto overscroll-y-contain pb-[calc(86px+env(safe-area-inset-bottom,0px))] md:pb-16">
      <RouterView />
    </main>

    <!-- Mobile floating bottom nav -->
    <MobileNav />

    <!-- Global AI Agent Floating Drawer & Draggable Cartoon Robot Mascot -->
    <AgentFloatingDrawer />
    <FloatingAgentMascot />

    <!-- Global Ctrl+K Command Palette -->
    <CommandPalette />

    <!-- First-visit product tour (auto-shows once, replayable from top-right user menu) -->
    <OnboardingTour />
  </div>
</template>
