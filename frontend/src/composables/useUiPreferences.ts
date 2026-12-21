import { computed, reactive, ref } from 'vue'
import { http } from '@/api/http'
import { useAuthStore } from '@/stores/auth'

export interface UserUiPreferences {
  home_layout: Record<string, any> | null
  guide_dismissed: boolean
  guide_player_copied: boolean
  onboarding_probe_passed: boolean
  notify_banner_dismissed: boolean
  dl302_scene_guide_collapsed: boolean
  drive_view_mode: string
  drama_savepath_mode: 'transfer' | 'library' | null
  task_view_prefs: Record<string, any>
  organize_view_prefs: Record<string, any>
}

const STORAGE_KEY = 'cloudautostrm:ui_preferences_v1'
const LEGACY_GUIDE_DISMISSED_KEY = 'cloudautostrm:home_guide_dismissed'
const LEGACY_GUIDE_COPIED_KEY = 'cloudautostrm:home_guide_player_copied'
const LEGACY_NOTIFY_DISMISSED_KEY = 'notifyBannerDismissed'

function defaultPreferences(): UserUiPreferences {
  return {
    home_layout: null,
    guide_dismissed: false,
    guide_player_copied: false,
    onboarding_probe_passed: false,
    notify_banner_dismissed: false,
    dl302_scene_guide_collapsed: false,
    drive_view_mode: 'cards',
    drama_savepath_mode: null,
    task_view_prefs: {},
    organize_view_prefs: {},
  }
}

function hydrateFromLocalStorage(): UserUiPreferences {
  const base = defaultPreferences()
  if (typeof window === 'undefined') return base
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw)
      if (parsed && typeof parsed === 'object') {
        Object.assign(base, parsed)
      }
    }
    if (window.localStorage.getItem(LEGACY_GUIDE_DISMISSED_KEY) === '1') {
      base.guide_dismissed = true
    }
    if (window.localStorage.getItem(LEGACY_GUIDE_COPIED_KEY) === '1') {
      base.guide_player_copied = true
    }
    if (window.localStorage.getItem(LEGACY_NOTIFY_DISMISSED_KEY) === '1') {
      base.notify_banner_dismissed = true
    }
  } catch {
    // 忽略隐私模式或无效本地缓存
  }
  return base
}

function persistLocalStorage(state: UserUiPreferences): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state))
    if (state.guide_dismissed) window.localStorage.setItem(LEGACY_GUIDE_DISMISSED_KEY, '1')
    else window.localStorage.removeItem(LEGACY_GUIDE_DISMISSED_KEY)
    if (state.guide_player_copied) window.localStorage.setItem(LEGACY_GUIDE_COPIED_KEY, '1')
    if (state.notify_banner_dismissed) window.localStorage.setItem(LEGACY_NOTIFY_DISMISSED_KEY, '1')
  } catch {
    // ignore storage errors
  }
}

const prefs = reactive<UserUiPreferences>(hydrateFromLocalStorage())
const syncedUserId = ref<number | null>(null)
const syncedFromServer = computed(() => {
  const uid = useAuthStore().user?.id ?? null
  return uid !== null && syncedUserId.value === uid
})
let syncInFlight: Promise<void> | null = null
let syncInFlightUserId: number | null = null

export async function syncUiPreferencesFromServer(force = false): Promise<void> {
  const authStore = useAuthStore()
  const uid = authStore.user?.id ?? null
  if (!authStore.isAuthenticated || uid === null) {
    if (syncedUserId.value !== null) {
      Object.assign(prefs, defaultPreferences())
      syncedUserId.value = null
    }
    return
  }
  if (syncedUserId.value !== null && syncedUserId.value !== uid) {
    Object.assign(prefs, defaultPreferences())
    syncedUserId.value = null
  }
  if (syncedUserId.value === uid && !force) return
  if (syncInFlight && syncInFlightUserId === uid) return syncInFlight
  const targetUid = uid
  syncInFlightUserId = targetUid
  const req = http
    .get<Partial<UserUiPreferences>>('/system-settings/ui-preferences', {
      headers: { 'X-Silent-Toast': '1' },
    })
    .then(({ data }) => {
      if ((useAuthStore().user?.id ?? null) !== targetUid) return
      if (data && typeof data === 'object') {
        Object.assign(prefs, defaultPreferences(), data)
        persistLocalStorage(prefs)
      }
      syncedUserId.value = targetUid
    })
    .catch(() => {
      // 后端同步失败时静默保留 localStorage 乐观态，不阻塞首屏
    })
    .finally(() => {
      if (syncInFlight === req) {
        syncInFlight = null
        syncInFlightUserId = null
      }
    })
  syncInFlight = req
  return req
}

export async function patchUiPreferences(patch: Partial<UserUiPreferences>): Promise<void> {
  const authStore = useAuthStore()
  const uid = authStore.user?.id ?? null
  if (uid !== null && syncedUserId.value !== null && syncedUserId.value !== uid) {
    Object.assign(prefs, defaultPreferences())
    syncedUserId.value = null
  }
  Object.assign(prefs, patch)
  persistLocalStorage(prefs)
  if (!authStore.isAuthenticated || uid === null) return
  try {
    const { data } = await http.patch<Partial<UserUiPreferences>>('/system-settings/ui-preferences', patch, {
      headers: { 'X-Silent-Toast': '1' },
    })
    if ((useAuthStore().user?.id ?? null) !== uid) return
    if (data && typeof data === 'object') {
      Object.assign(prefs, defaultPreferences(), data)
      persistLocalStorage(prefs)
    }
    syncedUserId.value = uid
  } catch {
    // 静默降级至本地乐观存储，不中断用户交互
  }
}

export function resetUiPreferencesForTests(): void {
  Object.assign(prefs, defaultPreferences())
  syncedUserId.value = null
  syncInFlight = null
  syncInFlightUserId = null
}

export function useUiPreferences() {
  void syncUiPreferencesFromServer(false)
  return {
    prefs,
    syncedFromServer,
    syncFromServer: syncUiPreferencesFromServer,
    patchPrefs: patchUiPreferences,
  }
}
