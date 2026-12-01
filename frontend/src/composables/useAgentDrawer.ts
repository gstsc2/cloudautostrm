import { ref } from 'vue'

const drawerOpen = ref(false)
const activeSessionId = ref<number | null>(null)
const pendingPrompt = ref<string | null>(null)

export function useAgentDrawer() {
  function openDrawer(initialPrompt?: string) {
    if (initialPrompt && initialPrompt.trim()) {
      pendingPrompt.value = initialPrompt.trim()
    }
    drawerOpen.value = true
  }

  function closeDrawer() {
    drawerOpen.value = false
  }

  function toggleDrawer() {
    drawerOpen.value = !drawerOpen.value
  }

  function consumePendingPrompt(): string | null {
    const val = pendingPrompt.value
    pendingPrompt.value = null
    return val
  }

  return {
    drawerOpen,
    activeSessionId,
    openDrawer,
    closeDrawer,
    toggleDrawer,
    consumePendingPrompt,
  }
}
