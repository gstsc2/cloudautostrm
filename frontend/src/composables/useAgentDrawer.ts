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
const mascotCustomizerOpen = ref(false)
const activeSessionId = ref<number | null>(readStoredSessionId())
const pendingPrompt = ref<string | null>(null)
const hasForeignOverlay = ref(false)

let overlayObserver: MutationObserver | null = null
let overlayObserverRefs = 0
let knownForeignOverlays = new Set<Element>()

function isForeignOverlayElement(node: Element): boolean {
  if (!(node instanceof HTMLElement)) return false
  if (node.id === 'app') return false
  if (node.hasAttribute('data-agent-overlay')) return false
  const tag = node.tagName
  if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'LINK' || tag === 'NOSCRIPT') return false
  if (node.style.display === 'none') return false
  const cls = typeof node.className === 'string' ? node.className : ''
  const isFullscreenFixed = /\bfixed\b/.test(cls) && /\binset-0\b/.test(cls)
  const role = node.getAttribute('role')
  const isDialog = role === 'dialog' || role === 'alertdialog'
  return isFullscreenFixed || isDialog
}

function scanForeignOverlays() {
  if (typeof document === 'undefined' || !document.body) return
  const current = new Set<Element>()
  for (const child of Array.from(document.body.children)) {
    if (isForeignOverlayElement(child)) {
      current.add(child)
    }
  }
  const hasNewForeign = Array.from(current).some((el) => !knownForeignOverlays.has(el))
  knownForeignOverlays = current
  hasForeignOverlay.value = current.size > 0
  // 当页面弹出新的业务抽屉/弹窗（如编辑追剧任务、手动整理等）时，自动收起 Agent 快捷抽屉，避免双右侧抽屉重叠
  if (drawerOpen.value && hasNewForeign) {
    drawerOpen.value = false
  }
}

function retainOverlayObserver() {
  if (typeof window === 'undefined' || typeof document === 'undefined' || !document.body) return
  overlayObserverRefs += 1
  if (overlayObserver) {
    scanForeignOverlays()
    return
  }
  scanForeignOverlays()
  overlayObserver = new MutationObserver(() => {
    scanForeignOverlays()
  })
  overlayObserver.observe(document.body, { childList: true })
}

function releaseOverlayObserver() {
  overlayObserverRefs = Math.max(0, overlayObserverRefs - 1)
  if (overlayObserverRefs === 0 && overlayObserver) {
    overlayObserver.disconnect()
    overlayObserver = null
    knownForeignOverlays.clear()
    hasForeignOverlay.value = false
  }
}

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

  function openMascotCustomizer() {
    mascotCustomizerOpen.value = true
  }

  function closeMascotCustomizer() {
    mascotCustomizerOpen.value = false
  }

  function consumePendingPrompt(): string | null {
    const val = pendingPrompt.value
    pendingPrompt.value = null
    return val
  }

  return {
    drawerOpen,
    mascotCustomizerOpen,
    activeSessionId,
    hasForeignOverlay,
    openDrawer,
    closeDrawer,
    toggleDrawer,
    openMascotCustomizer,
    closeMascotCustomizer,
    consumePendingPrompt,
    retainOverlayObserver,
    releaseOverlayObserver,
  }
}
