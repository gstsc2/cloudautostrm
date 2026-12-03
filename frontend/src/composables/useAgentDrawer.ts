import { ref, watch } from 'vue'

const ACTIVE_SESSION_STORAGE_KEY = 'cloudautostrm_agent_active_session_id'

function readStoredSessionId(): number | null {
  try {
    const raw = localStorage.getItem(ACTIVE_SESSION_STORAGE_KEY)
    if (!raw) return null
    const parsed = Number(raw)
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null
  } catch {
    return null
  }
}

const drawerOpen = ref(false)
const activeSessionId = ref<number | null>(readStoredSessionId())
const pendingPrompt = ref<string | null>(null)

watch(activeSessionId, (val) => {
  try {
    if (val && val > 0) {
      localStorage.setItem(ACTIVE_SESSION_STORAGE_KEY, String(val))
    } else {
      localStorage.removeItem(ACTIVE_SESSION_STORAGE_KEY)
    }
  } catch {
    // 忽略隐私模式存储异常
  }
})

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
