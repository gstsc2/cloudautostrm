import { onBeforeUnmount, shallowReactive, watch } from 'vue'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

type DirtyChecker = () => boolean
type DirtyDiscardHandler = () => void

interface DirtyEntry {
  isDirty: DirtyChecker
  onDiscard?: DirtyDiscardHandler
}

// Settings sections register after the page mounts, including on a direct URL load.
const activeCheckers = shallowReactive(new Map<symbol, DirtyEntry>())

export function registerSettingsDirtyChecker(checker: DirtyChecker, onDiscard?: DirtyDiscardHandler) {
  const token = Symbol('settings-dirty')
  activeCheckers.set(token, { isDirty: checker, onDiscard })
  onBeforeUnmount(() => {
    activeCheckers.delete(token)
  })
  return () => {
    activeCheckers.delete(token)
  }
}

export function hasAnyDirtySettings(): boolean {
  for (const entry of activeCheckers.values()) {
    try {
      if (entry.isDirty()) return true
    } catch {
      // ignore
    }
  }
  return false
}

export function discardAllDirtySettings(): void {
  for (const entry of activeCheckers.values()) {
    try {
      if (entry.isDirty()) {
        entry.onDiscard?.()
      }
    } catch {
      // ignore
    }
  }
}

// Reload only the current section and keep its draft until the request succeeds.
export function confirmSettingsReload(section: string, action: string) {
  return useConfirmDialog().confirm({
    title: `当前${section}还有未保存的修改`,
    description: `${action}将丢弃这些改动，确定继续吗？`,
    confirmText: `放弃修改并${action}`,
    cancelText: '继续编辑',
    variant: 'destructive',
  })
}

export function useSettingsDirtyGuard() {
  const { confirm } = useConfirmDialog()

  if (typeof window !== 'undefined') {
    watch(hasAnyDirtySettings, (dirty, _, onCleanup) => {
      if (!dirty) return
      const beforeUnload = (event: BeforeUnloadEvent) => {
        event.preventDefault()
        event.returnValue = ''
      }
      window.addEventListener('beforeunload', beforeUnload)
      onCleanup(() => window.removeEventListener('beforeunload', beforeUnload))
    }, { immediate: true, flush: 'sync' })
  }

  async function confirmLeaveIfDirty(customDesc?: string): Promise<boolean> {
    if (!hasAnyDirtySettings()) return true
    const ok = await confirm({
      title: '当前页面有未保存的配置改动',
      description: customDesc || '切换分区或离开页面将丢失尚未保存的修改，确认继续吗？',
      confirmText: '放弃改动并继续',
      cancelText: '留下继续编辑',
      variant: 'destructive',
    })
    if (ok) {
      discardAllDirtySettings()
    }
    return ok
  }

  return {
    hasAnyDirtySettings,
    discardAllDirtySettings,
    confirmLeaveIfDirty,
  }
}
