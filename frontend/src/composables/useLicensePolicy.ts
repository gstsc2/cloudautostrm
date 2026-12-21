import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import { fetchLicenseStatus, type LicenseAndRulesStatus } from '@/api/license'

const snapshot = shallowRef<LicenseAndRulesStatus | null>(null)
const status = computed(() => snapshot.value)
const isPro = computed(() => status.value?.tier === 'pro')
const state = computed(() => status.value?.state ?? 'none')
const loading = ref(false)
const loadFailed = ref(false)
let reqSeq = 0
let controller: AbortController | undefined
let subscribers = 0

function cancelRead() {
  reqSeq++
  controller?.abort()
  controller = undefined
  loading.value = false
}

// 激活和解绑会直接返回新状态，旧的查询结果不能覆盖它。
function applyLicenseStatus(data: LicenseAndRulesStatus) {
  cancelRead()
  snapshot.value = data
  loadFailed.value = false
}

async function refreshLicensePolicy() {
  cancelRead()
  const seq = reqSeq
  controller = new AbortController()
  loading.value = true
  loadFailed.value = false
  try {
    const data = await fetchLicenseStatus(controller.signal)
    if (seq !== reqSeq) return
    snapshot.value = data
    return data
  } catch {
    if (seq === reqSeq) loadFailed.value = true
  } finally {
    if (seq === reqSeq) {
      controller = undefined
      loading.value = false
    }
  }
}

// 从授权页返回仍有草稿的工作台时，只更新授权快照。
function refreshOnReturn() {
  if (document.visibilityState === 'visible' && !controller) void refreshLicensePolicy()
}

export function useLicensePolicy() {
  onMounted(() => {
    subscribers++
    if (subscribers === 1 && typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', refreshOnReturn)
    }
    if (!controller && !snapshot.value) void refreshLicensePolicy()
  })

  onBeforeUnmount(() => {
    if (--subscribers !== 0) return
    if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', refreshOnReturn)
    cancelRead()
    snapshot.value = null
    loadFailed.value = false
  })

  return { isPro, state, status, loading, loadFailed, refreshLicensePolicy, applyLicenseStatus }
}
