<script setup lang="ts">
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { copyToClipboard } from '@/lib/clipboard'
import { useRouter } from 'vue-router'
import {
  AlertCircle, UserPlus, HardDrive, PartyPopper, Clapperboard,
  ChevronRight, ChevronDown, Check, SkipForward, Eye, EyeOff, Sun, Moon, Copy,
  Loader2, PlugZap, CheckCircle2, FolderOpen, ArrowLeft, Globe, RefreshCw,
} from 'lucide-vue-next'

import { patchDL302Config } from '@/api/dl302'
import { submitStrmSyncJob } from '@/api/opsCenter'
import { initAdmin } from '@/api/setup'
import {
  createDriveAccount,
  fetchDriveTypes,
  previewBrowseDriveAccountDirs,
  probeDriveAccount,
  updateDriveAccount,
} from '@/api/extensions'
import { patchTMDBConfig, testTMDBConnectivity } from '@/api/tmdb'
import SetupDriveAuthBox from '@/components/business/setup/SetupDriveAuthBox.vue'
import BaseModal from '@/components/ui/BaseModal.vue'
import { buildNewDriveAccountConfig, supportsQrcodeAuth, supportsSmsLoginAuth } from '@/lib/driveAuth'
import type { ConfigFieldItem, DriveTypeItem } from '@/types/extensions'
import { useAuthStore } from '@/stores/auth'
import { useSetupStore } from '@/stores/setup'
import { useTheme } from '@/composables/useTheme'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import Button from '@/components/ui/button/Button.vue'
import Input from '@/components/ui/input/Input.vue'

const router = useRouter()
const authStore = useAuthStore()
const setupStore = useSetupStore()
const { theme, toggleTheme } = useTheme()

const currentStep = ref(1)

// Step 1 state
const adminUsername = ref('')
const adminPassword = ref('')
const adminConfirmPassword = ref('')
const setupToken = ref('')
const showPassword = ref(false)
const showConfirmPassword = ref(false)
const setupLogCmdCopied = ref(false)
const SETUP_TOKEN_LOG_CMD = 'docker logs cloudautostrm 2>&1 | grep -i setup_token'

async function copySetupLogCmd() {
  const ok = await copyToClipboard(SETUP_TOKEN_LOG_CMD)
  if (ok) {
    setupLogCmdCopied.value = true
    window.setTimeout(() => {
      setupLogCmdCopied.value = false
    }, 2200)
  } else {
    error.value = `请手动执行命令查看令牌：${SETUP_TOKEN_LOG_CMD}`
  }
}

// Step 2 state — drive types & their config fields come from the backend,
// so the wizard always matches the real "add account" form (Cookie / TV
// credentials / account-password / toggles, etc.), not a hardcoded subset.
const driveTypes = ref<DriveTypeItem[]>([])
const driveTypesLoading = ref(false)
const selectedDriveType = ref('')
const driveConfig = ref<Record<string, any>>({})
const driveAccountName = ref('')
const revealedDriveSecretFields = ref<Record<string, boolean>>({})
const manualDriveFieldsOpen = ref(false)
const driveAuthConfirmed = ref(false)

const currentDriveType = computed(
  () => driveTypes.value.find((item) => item.code === selectedDriveType.value) || null,
)
const currentDriveFields = computed<ConfigFieldItem[]>(() => currentDriveType.value?.config_fields || [])
const currentDriveSupportsQuickAuth = computed(
  () => supportsQrcodeAuth(selectedDriveType.value) || supportsSmsLoginAuth(selectedDriveType.value),
)

const CREDENTIAL_FIELD_KEYS = new Set([
  'cookie',
  'ssoncookie',
  'refresh_token',
  'access_token',
  'open_access_token',
  'open_refresh_token',
  'authorization',
  'token',
  'password',
  'username',
  'phone_number',
  'passport',
  'client_id',
  'client_secret',
  'app_id',
  'app_secret',
])

const NON_CREDENTIAL_PATH_KEYS = new Set([
  'lsdir_cache_path',
  'strm_scan_path',
  'static_lsdir_cache_path',
  'strm_output_subdir',
  '302_path',
  'recycle_password',
])

function cloneConfig<T>(value: T): T {
  return JSON.parse(JSON.stringify(value ?? {}))
}

function resetDriveSecretFields() {
  revealedDriveSecretFields.value = {}
}

function isDriveSecretFieldRevealed(key: string) {
  return Boolean(revealedDriveSecretFields.value[key])
}

function toggleDriveSecretField(key: string) {
  revealedDriveSecretFields.value = {
    ...revealedDriveSecretFields.value,
    [key]: !revealedDriveSecretFields.value[key],
  }
}

// 仅判断真实登录凭据字段是否已填写（忽略默认数值/开关/路径项），避免未登录时按钮误亮。
function hasAnyConfigValue(config: Record<string, any>) {
  if (!config || typeof config !== 'object') return false
  for (const field of currentDriveFields.value) {
    const key = String(field.key || '').trim()
    if (!key || field.input_type === 'switch' || NON_CREDENTIAL_PATH_KEYS.has(key)) continue
    if (!field.secret && !CREDENTIAL_FIELD_KEYS.has(key.toLowerCase())) continue
    const raw = config[key]
    if (typeof raw === 'string' && raw.trim() !== '') return true
  }
  for (const key of CREDENTIAL_FIELD_KEYS) {
    const raw = config[key]
    if (typeof raw === 'string' && raw.trim() !== '') return true
  }
  return false
}

const step2Valid = computed(
  () => Boolean(selectedDriveType.value) && (driveAuthConfirmed.value || hasAnyConfigValue(driveConfig.value)),
)

async function loadDriveTypes() {
  if (driveTypes.value.length || driveTypesLoading.value) return
  driveTypesLoading.value = true
  try {
    driveTypes.value = await fetchDriveTypes()
  } catch {
    // ignore — the user can still finish setup and add drives later in settings
  } finally {
    driveTypesLoading.value = false
  }
}

watch(selectedDriveType, (value) => {
  const target = driveTypes.value.find((item) => item.code === value)
  driveConfig.value = buildNewDriveAccountConfig(value, target?.default_config)
  resetDriveSecretFields()
  driveAuthConfirmed.value = false
  manualDriveFieldsOpen.value = Boolean(value) && !supportsQrcodeAuth(value) && !supportsSmsLoginAuth(value)
  if (value && !driveAccountName.value.trim()) {
    driveAccountName.value = target?.drive_name || value
  }
})

function handleDriveAuthPatch(patch: Record<string, any>) {
  driveConfig.value = { ...driveConfig.value, ...patch }
}

function handleDriveAuthConfirmed() {
  driveAuthConfirmed.value = true
  error.value = ''
  if (!driveAccountName.value.trim()) {
    driveAccountName.value = currentDriveType.value?.drive_name || selectedDriveType.value
  }
}

// Step 3 state — Optional TMDB API Key
const tmdbApiKey = ref('')
const showTmdbApiKey = ref(false)
const tmdbTesting = ref(false)
const tmdbTestResult = ref<{ ok: boolean; message: string; latencyMs: number } | null>(null)
const step3Added = ref(false)

async function handleTestTmdb() {
  const key = tmdbApiKey.value.trim()
  if (!key) {
    tmdbTestResult.value = { ok: false, message: '请先输入 TMDB API Key（v3，32 位字符）', latencyMs: 0 }
    return
  }
  tmdbTesting.value = true
  tmdbTestResult.value = null
  error.value = ''
  try {
    const res = await testTMDBConnectivity({ api_key: key })
    tmdbTestResult.value = { ok: Boolean(res.ok), message: res.message || (res.ok ? '连接正常' : '连接失败'), latencyMs: Number(res.latency_ms || 0) }
  } catch (e: any) {
    tmdbTestResult.value = { ok: false, message: e?.response?.data?.message || e?.message || '连通性测试失败', latencyMs: 0 }
  } finally {
    tmdbTesting.value = false
  }
}

async function handleSaveTmdbStep() {
  const key = tmdbApiKey.value.trim()
  if (!key) return
  error.value = ''
  loading.value = true
  try {
    await patchTMDBConfig({ api_key: key })
    step3Added.value = true
    currentStep.value = 4
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '保存 TMDB API Key 失败'
  } finally {
    loading.value = false
  }
}

function skipStep3() {
  error.value = ''
  currentStep.value = 4
}

// shared state
const loading = ref(false)
const error = ref('')
const step2Added = ref(false)

const step1Valid = computed(() => {
  const tokenOk = !setupStore.setupTokenRequired || setupToken.value.trim().length > 0
  return (
    adminUsername.value.trim().length > 0 &&
    isPasswordValid(adminPassword.value) &&
    adminPassword.value === adminConfirmPassword.value &&
    tokenOk
  )
})

// Keep in sync with backend `ensure_password_policy`:
// at least 8 chars and contains a special (non-alphanumeric) character.
function isPasswordValid(pwd: string) {
  return pwd.length >= 8 && /[^a-zA-Z0-9]/.test(pwd)
}

const passwordHasMinLen = computed(() => adminPassword.value.length >= 8)
const passwordHasSpecial = computed(() => /[^a-zA-Z0-9]/.test(adminPassword.value))

const step1Error = computed(() => {
  if (!adminUsername.value.trim() && !adminPassword.value) return ''
  if (adminPassword.value && !isPasswordValid(adminPassword.value))
    return '密码至少 8 位，且需包含特殊字符'
  if (adminConfirmPassword.value && adminPassword.value !== adminConfirmPassword.value)
    return '两次输入的密码不一致'
  return ''
})

const stepItems = computed(() => [
  { step: 1, label: '创建管理员', icon: UserPlus },
  { step: 2, label: '添加网盘', icon: HardDrive },
  { step: 3, label: 'TMDB 刮削', icon: Clapperboard },
  { step: 4, label: '完成', icon: PartyPopper },
])

async function handleStep1Next() {
  if (!step1Valid.value) return
  error.value = ''
  loading.value = true
  try {
    const data = await initAdmin(
      {
        username: adminUsername.value.trim(),
        password: adminPassword.value,
      },
      setupToken.value.trim() || undefined,
    )
    await authStore.afterLogin(data)
    setupStore.markInitialized()
    await loadDriveTypes()
    currentStep.value = 2
  } catch (e: any) {
    error.value = e?.response?.data?.detail || e?.message || '创建管理员失败'
  } finally {
    loading.value = false
  }
}

// Step 2b: 已落库实号一次配置默认业务目录（媒体库根目录 + 可选转存目录，绝不互相兜底双写）
const createdAccountId = ref<number | null>(null)
const createdAccountName = ref('')
const createdAccountConfig = ref<Record<string, any>>({})
const createdAccountTvOnly = ref(false)
const libraryRootInput = ref('')
const transferDirInput = ref('')
const libraryInitKind = ref<'existing' | 'empty'>('existing')
const defaultBrowserOrigin =
  typeof window !== 'undefined' && /^https?:\/\//i.test(window.location.origin)
    ? window.location.origin.replace(/\/+$/, '')
    : ''
const strmPrefixUrlInput = ref(defaultBrowserOrigin)
const strmRootDirInput = ref('/strm')
const strmConfigSaved = ref(false)
const startingFullStrmSync = ref(false)
const savingLibraryRoot = ref(false)
const dirPickerOpen = ref(false)
const dirPickerTarget = ref<'library' | 'transfer'>('library')
const dirPickerPath = ref('/')
const dirPickerItems = ref<Array<{ name: string; path: string }>>([])
const dirPickerLoading = ref(false)
const dirPickerError = ref('')
let dirPickerReqSeq = 0
let setupUnmounted = false

const STAGING_PATH_RE = /(?:^|\/)(?:待整理|转存|临时|下载|staging|temp|tmp|download|downloads|inbox)(?:\/|$)/i
const HOST_LOCAL_PATH_RE = /^(?:\/(?:vol\d+|mnt|media|data|home|root|Users|var|opt|srv)(?:\/|$)|[A-Za-z]:[\\/])/i

function normalizePosixDir(raw: string): string {
  const cleaned = String(raw || '').trim().replace(/\\/g, '/').replace(/\/{2,}/g, '/')
  if (!cleaned) return ''
  const prefixed = cleaned.startsWith('/') ? cleaned : `/${cleaned}`
  return prefixed.length > 1 ? prefixed.replace(/\/+$/, '') : '/'
}

const libraryRootWarning = computed(() => {
  const p = libraryRootInput.value.trim()
  if (!p) return ''
  if (HOST_LOCAL_PATH_RE.test(p)) {
    return '检测到类似 NAS 宿主机本地路径，此处应填写网盘内部的媒体库目录（例如 /影视 或 /媒体库）。'
  }
  if (normalizePosixDir(p) === '/') {
    return '不建议直接填写网盘根目录 /（易把家庭照片等个人文件混入 STRM），请指定影视库子目录（如 /影视 或 /媒体库）。'
  }
  if (STAGING_PATH_RE.test(p)) {
    return '该目录名疑似中转/转存目录，建议填写正式媒体库根目录（如 /媒体库），转存目录请填在下方「默认转存目录」。'
  }
  return ''
})

const transferDirWarning = computed(() => {
  const p = transferDirInput.value.trim()
  if (!p) return ''
  if (HOST_LOCAL_PATH_RE.test(p)) {
    return '检测到类似 NAS 宿主机本地路径，此处应填写网盘内部的转存目录（例如 /转存目录 或 /待整理）。'
  }
  const normTransfer = normalizePosixDir(p)
  if (normTransfer === '/') {
    return '不建议直接填写网盘根目录 /，建议指定独立转存子目录（如 /转存目录），便于动静分离。'
  }
  const normLib = normalizePosixDir(libraryRootInput.value)
  if (normLib && normTransfer === normLib) {
    return '转存目录与媒体库根目录相同，建议分开设置（例如转存用 /转存目录、媒体库用 /媒体库），避免待整理文件与正式库混放。'
  }
  return ''
})

const hasAnyBusinessDirInput = computed(
  () => Boolean(libraryRootInput.value.trim() || transferDirInput.value.trim() || strmPrefixUrlInput.value.trim()),
)

const strmPrefixWarning = computed(() => {
  const raw = strmPrefixUrlInput.value.trim()
  if (!raw) return ''
  if (!/^https?:\/\/[^/\s]+/i.test(raw)) {
    return 'STRM 前缀地址需以 http:// 或 https:// 开头（例如 http://192.168.1.10:5116）。'
  }
  if (/^https?:\/\/(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])(?::\d+)?(?:\/|$)/i.test(raw)) {
    return '当前为本机回环地址，仅限本机播放器可访问；若手机/电视上的 Emby 或 Infuse 播放，建议改为 NAS 局域网 IP 或访问域名。'
  }
  return ''
})

function fillCurrentOriginToStrmPrefix() {
  if (typeof window !== 'undefined' && /^https?:\/\//i.test(window.location.origin)) {
    strmPrefixUrlInput.value = window.location.origin.replace(/\/+$/, '')
  }
}

async function loadDirPicker(path: string) {
  if (!createdAccountId.value || setupUnmounted) return
  const reqSeq = ++dirPickerReqSeq
  dirPickerLoading.value = true
  dirPickerError.value = ''
  try {
    const res = await previewBrowseDriveAccountDirs({
      drive_type: selectedDriveType.value,
      account_id: createdAccountId.value,
      path: path || '/',
    })
    if (setupUnmounted || reqSeq !== dirPickerReqSeq) return
    dirPickerPath.value = res.path || path || '/'
    dirPickerItems.value = (res.items || [])
      .filter((it: any) => it?.is_dir !== false)
      .map((it: any) => ({
        name: String(it.name || ''),
        path: String(it.path || `${(dirPickerPath.value === '/' ? '' : dirPickerPath.value)}/${it.name}`),
      }))
  } catch (e: any) {
    if (setupUnmounted || reqSeq !== dirPickerReqSeq) return
    const msg = e?.response?.data?.message || e?.message || '浏览网盘目录失败'
    dirPickerError.value = msg
    if (selectedDriveType.value === 'uc' && /cookie|tv/i.test(msg)) {
      createdAccountTvOnly.value = true
    }
  } finally {
    if (!setupUnmounted && reqSeq === dirPickerReqSeq) {
      dirPickerLoading.value = false
    }
  }
}

function openDirPicker(target: 'library' | 'transfer' = 'library') {
  if (!createdAccountId.value || createdAccountTvOnly.value) return
  dirPickerTarget.value = target
  dirPickerOpen.value = true
  const initial = target === 'transfer' ? transferDirInput.value.trim() : libraryRootInput.value.trim()
  void loadDirPicker(initial || '/')
}

function goParentDir() {
  const cur = dirPickerPath.value.replace(/\/+$/, '') || '/'
  if (cur === '/') return
  const idx = cur.lastIndexOf('/')
  const parent = idx <= 0 ? '/' : cur.slice(0, idx)
  void loadDirPicker(parent)
}

function confirmDirPickerPath(path?: string) {
  const chosen = (path ?? dirPickerPath.value).trim()
  if (chosen) {
    if (dirPickerTarget.value === 'transfer') transferDirInput.value = chosen
    else libraryRootInput.value = chosen
  }
  dirPickerOpen.value = false
}

async function handleAddDriveAccount() {
  if (!step2Valid.value) return
  error.value = ''
  loading.value = true
  try {
    const submitConfig = cloneConfig(driveConfig.value)
    if (
      selectedDriveType.value.trim().toLowerCase() === '115'
      && !String(submitConfig.cookie || '').trim()
      && submitConfig.life_delta_enabled
      && !submitConfig.life_realtime_enabled
    ) {
      submitConfig.life_delta_enabled = false
    }
    const created = await createDriveAccount({
      name: driveAccountName.value.trim() || currentDriveType.value?.drive_name || selectedDriveType.value,
      drive_type: selectedDriveType.value,
      config: submitConfig,
      enabled: true,
      is_default: true,
    })
    step2Added.value = true
    createdAccountId.value = created.id
    createdAccountName.value = created.name
    createdAccountConfig.value = cloneConfig(created.config || driveConfig.value || {})
    // 静默探活转实号在线态，保护阿里云等旋转 refresh_token 且避免首页误亮红灯
    try {
      const probed = await probeDriveAccount(created.id, { silentToast: true })
      createdAccountConfig.value = cloneConfig(probed.config || createdAccountConfig.value)
      createdAccountTvOnly.value = Boolean(
        probed.profile?.raw?.tv_only
        || (selectedDriveType.value === 'uc' && !String(createdAccountConfig.value?.cookie || '').trim()),
      )
    } catch {
      createdAccountTvOnly.value = Boolean(
        selectedDriveType.value === 'uc' && !String(createdAccountConfig.value?.cookie || '').trim(),
      )
    }
  } catch (e: any) {
    error.value = e?.response?.data?.detail || e?.response?.data?.message || e?.message || '添加网盘账号失败'
  } finally {
    loading.value = false
  }
}

async function handleSaveLibraryRootAndContinue() {
  if (!createdAccountId.value) {
    currentStep.value = 3
    return
  }
  const normRoot = normalizePosixDir(libraryRootInput.value)
  const normTransfer = normalizePosixDir(transferDirInput.value)
  const rawPrefix = strmPrefixUrlInput.value.trim().replace(/\/+$/, '')
  const rawStrmDir = strmRootDirInput.value.trim() || '/strm'
  if (rawPrefix && !/^https?:\/\/[^/\s]+/i.test(rawPrefix)) {
    error.value = 'STRM 前缀地址格式不正确，请以 http:// 或 https:// 开头'
    return
  }
  if (!normRoot && !normTransfer && !rawPrefix) {
    currentStep.value = 3
    return
  }
  savingLibraryRoot.value = true
  error.value = ''
  try {
    // 仅写入用户显式填写的业务目录（两字段严格独立，绝不把媒体库兜底双写到转存目录或反向覆盖）
    if (normRoot || normTransfer) {
      const nextConfig: Record<string, any> = { ...createdAccountConfig.value }
      if (normRoot) nextConfig.default_library_root = normRoot
      if (normTransfer) nextConfig.default_transfer_dir = normTransfer
      await updateDriveAccount(createdAccountId.value, { config: nextConfig })
      createdAccountConfig.value = cloneConfig(nextConfig)
    }
    // 提前落库 STRM 推荐模式（按账号分目录）与前缀/生成目录，避免进入 STRM 页二次手填
    if (rawPrefix || normRoot) {
      await patchDL302Config({
        strm_mode: 'independent',
        strm_layout: 'account',
        strm_root_dir: rawStrmDir,
        ...(rawPrefix ? { strm_prefix_url: rawPrefix } : {}),
      })
      strmConfigSaved.value = true
    }
    currentStep.value = 3
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '保存业务目录与 STRM 配置失败'
  } finally {
    savingLibraryRoot.value = false
  }
}

async function handleStartFullStrmSyncAndEnter() {
  if (!createdAccountId.value || startingFullStrmSync.value) {
    router.replace('/drives/strm')
    return
  }
  startingFullStrmSync.value = true
  error.value = ''
  try {
    const job = await submitStrmSyncJob({
      mode: 'full',
      account_ids: [createdAccountId.value],
      prune_orphans: false,
      refresh_first: true,
    })
    if (!job.ok) {
      error.value = job.message || '启动首次 STRM 全量同步失败，可进入 STRM 同步页手动启动'
      return
    }
    router.replace('/drives/strm')
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.message || '启动首次 STRM 全量同步失败，可进入 STRM 同步页手动启动'
  } finally {
    startingFullStrmSync.value = false
  }
}

onBeforeUnmount(() => {
  setupUnmounted = true
  dirPickerReqSeq += 1
})

function skipStep2() {
  currentStep.value = 3
}

function enterSystem() {
  router.replace('/')
}

// Defense in depth: if the system is already initialized, the wizard must not
// be usable. Redirect away immediately (the router guard also enforces this).
onMounted(async () => {
  try {
    await setupStore.refreshStatus(true)
    if (setupStore.initialized) {
      router.replace('/')
    }
  } catch {
    // ignore — guard will handle redirects
  }
})
</script>

<template>
  <div class="mp-app-bg relative flex min-h-[100dvh] items-center justify-center overflow-hidden p-4">
    <div
      class="pointer-events-none absolute -top-28 -left-24 h-[400px] w-[400px] rounded-full bg-[hsl(var(--cinema-gold)/0.13)] blur-[120px]"
    />
    <div
      class="pointer-events-none absolute -right-24 -bottom-28 h-[380px] w-[380px] rounded-full bg-[hsl(var(--cinema-gold)/0.09)] blur-[120px]"
    />

    <!-- Top-right theme switcher -->
    <button
      type="button"
      class="fixed right-5 top-5 z-20 inline-flex h-10 w-10 items-center justify-center rounded-full border border-[hsl(var(--border)/0.9)] bg-[hsl(var(--card)/0.82)] text-[hsl(var(--muted-foreground))] shadow-sm backdrop-blur-xl transition-all duration-200 hover:scale-105 hover:border-[hsl(var(--cinema-gold)/0.55)] hover:text-[hsl(var(--foreground))] cursor-pointer"
      :title="theme === 'dark' ? '切换清透雪白浅色模式' : '切换深曜石暗房模式'"
      @click="toggleTheme"
    >
      <Sun v-if="theme === 'dark'" :size="17" class="text-[hsl(var(--cinema-gold))]" />
      <Moon v-else :size="16" />
    </button>

    <div class="relative z-10 w-full max-w-xl">
      <!-- Logo -->
      <div class="mb-6 text-center">
        <div
          class="mx-auto mb-3.5 flex h-16 w-16 items-center justify-center rounded-2xl border border-[hsl(var(--border)/0.9)] bg-[hsl(var(--card)/0.94)] p-2 shadow-[var(--mp-card-shadow)] backdrop-blur-md"
        >
          <img
            src="/icon-512x512.png"
            alt="cloudautostrm"
            class="h-full w-full rounded-xl object-cover"
          />
        </div>
        <h1 class="text-xl font-bold tracking-tight text-[hsl(var(--foreground))]">
          cloudautostrm
        </h1>
        <p class="mt-1 text-xs font-medium text-[hsl(var(--muted-foreground))]">首次启动初始化向导</p>
      </div>

      <!-- Step Indicator -->
      <div class="mb-6 flex items-center justify-center gap-0">
        <template v-for="(item, idx) in stepItems" :key="item.step">
          <div class="flex shrink-0 items-center gap-2">
            <div
              class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-bold transition-all"
              :class="[
                currentStep >= item.step
                  ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))]'
                  : 'border border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))]',
                currentStep === item.step ? 'ring-4 ring-[hsl(var(--cinema-gold)/0.16)]' : '',
              ]"
            >
              <Check v-if="currentStep > item.step" class="h-4 w-4" />
              <span v-else>{{ item.step }}</span>
            </div>
            <span
              class="hidden whitespace-nowrap text-xs font-semibold sm:inline"
              :class="currentStep >= item.step ? 'text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
            >
              {{ item.label }}
            </span>
          </div>
          <div
            v-if="idx < stepItems.length - 1"
            class="mx-2 h-0.5 w-6 shrink-0 rounded-full sm:mx-2.5 sm:w-8 transition-colors"
            :class="currentStep > item.step ? 'bg-gradient-to-r from-[hsl(var(--primary))] to-[hsl(var(--cinema-gold))]' : 'bg-[hsl(var(--border))]'"
          />
        </template>
      </div>

      <!-- Content Card (PageFrame unified workspace) -->
      <PageFrame padding="none">
        <div class="p-6 sm:p-7">
          <!-- Error -->
          <div
            v-if="error"
            class="mb-4 flex items-start gap-2 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3.5 py-2.5 text-xs font-medium text-rose-600 dark:text-rose-300"
          >
            <AlertCircle class="mt-0.5 h-4 w-4 shrink-0 text-rose-500" />
            <span class="leading-relaxed">{{ error }}</span>
          </div>

          <!-- Step 1: Create Admin -->
          <div v-if="currentStep === 1" class="space-y-4">
            <div class="flex items-center gap-3.5 border-b border-[hsl(var(--border)/0.75)] pb-4">
              <div class="mp-icon-badge h-10 w-10 shrink-0">
                <UserPlus class="h-5 w-5" />
              </div>
              <div class="min-w-0">
                <h2 class="text-base font-bold tracking-tight text-[hsl(var(--foreground))]">
                  创建管理员账号
                </h2>
                <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                  设置您的初始管理员用户名与安全密码
                </p>
              </div>
            </div>

            <div class="space-y-1.5">
              <label class="field-label mb-0">用户名</label>
              <Input v-model="adminUsername" placeholder="请输入管理员用户名" :disabled="loading" />
            </div>

            <div class="space-y-1.5">
              <label class="field-label mb-0">密码</label>
              <div class="relative">
                <Input
                  v-model="adminPassword"
                  :type="showPassword ? 'text' : 'password'"
                  placeholder="请输入密码（至少 8 位，含特殊字符）"
                  class="pr-10"
                  :disabled="loading"
                />
                <button
                  type="button"
                  class="absolute right-3 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))] cursor-pointer"
                  tabindex="-1"
                  @click="showPassword = !showPassword"
                >
                  <Eye v-if="!showPassword" class="h-4 w-4" />
                  <EyeOff v-else class="h-4 w-4" />
                </button>
              </div>
              <!-- Real-time password policy pills -->
              <div class="flex flex-wrap gap-2 pt-1 text-[11px]">
                <span
                  class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 font-medium transition-colors"
                  :class="
                    passwordHasMinLen
                      ? 'border-emerald-500/35 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300'
                      : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.5)] text-[hsl(var(--muted-foreground))]'
                  "
                >
                  <Check v-if="passwordHasMinLen" class="h-3 w-3" />
                  <span v-else class="h-1.5 w-1.5 rounded-full bg-current opacity-60" />
                  至少 8 位字符
                </span>
                <span
                  class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 font-medium transition-colors"
                  :class="
                    passwordHasSpecial
                      ? 'border-emerald-500/35 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300'
                      : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.5)] text-[hsl(var(--muted-foreground))]'
                  "
                >
                  <Check v-if="passwordHasSpecial" class="h-3 w-3" />
                  <span v-else class="h-1.5 w-1.5 rounded-full bg-current opacity-60" />
                  含特殊字符（如 !@#）
                </span>
              </div>
            </div>

            <div class="space-y-1.5">
              <label class="field-label mb-0">确认密码</label>
              <div class="relative">
                <Input
                  v-model="adminConfirmPassword"
                  :type="showConfirmPassword ? 'text' : 'password'"
                  placeholder="请再次输入密码"
                  class="pr-10"
                  :disabled="loading"
                  @keyup.enter="handleStep1Next"
                />
                <button
                  type="button"
                  class="absolute right-3 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))] cursor-pointer"
                  tabindex="-1"
                  @click="showConfirmPassword = !showConfirmPassword"
                >
                  <Eye v-if="!showConfirmPassword" class="h-4 w-4" />
                  <EyeOff v-else class="h-4 w-4" />
                </button>
              </div>
            </div>

            <div v-if="setupStore.setupTokenRequired" class="space-y-1.5">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <label class="field-label mb-0">初始化令牌（X-Setup-Token）</label>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.55)] px-2.5 py-0.5 text-[11px] font-medium text-[hsl(var(--foreground))] transition-colors hover:border-[hsl(var(--cinema-gold)/0.55)] hover:text-[hsl(var(--primary))] cursor-pointer"
                  :title="SETUP_TOKEN_LOG_CMD"
                  @click="copySetupLogCmd"
                >
                  <Check v-if="setupLogCmdCopied" class="h-3 w-3 text-emerald-500" />
                  <Copy v-else class="h-3 w-3" />
                  {{ setupLogCmdCopied ? '已复制查日志命令' : '一键复制查日志命令' }}
                </button>
              </div>
              <Input
                v-model="setupToken"
                placeholder="请从容器日志或 data/.setup_token 中复制初始化令牌"
                :disabled="loading"
                @keyup.enter="handleStep1Next"
              />
              <p class="text-xs text-[hsl(var(--muted-foreground))]">
                为防止局域网抢注，远程初始化需提供 SETUP_TOKEN 或容器首次启动生成的一次性令牌；在宿主机终端运行
                <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-[11px]">{{ SETUP_TOKEN_LOG_CMD }}</code>
                即可查看。
              </p>
            </div>

            <p
              v-if="step1Error"
              class="text-xs font-medium text-rose-600 dark:text-rose-400"
            >
              {{ step1Error }}
            </p>

            <Button
              size="lg"
              class="w-full"
              :disabled="!step1Valid || loading"
              @click="handleStep1Next"
            >
              <template v-if="loading">
                <svg class="mr-2 h-4 w-4 animate-spin" viewBox="0 0 24 24" fill="none">
                  <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
                  <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z" />
                </svg>
                创建中...
              </template>
              <template v-else>
                下一步
                <ChevronRight class="ml-1 h-4 w-4" />
              </template>
            </Button>
          </div>

          <!-- Step 2: Add Drive Account -->
          <div v-if="currentStep === 2" class="space-y-4">
            <div class="flex items-center gap-3.5 border-b border-[hsl(var(--border)/0.75)] pb-4">
              <div class="mp-icon-badge h-10 w-10 shrink-0">
                <HardDrive class="h-5 w-5" />
              </div>
              <div class="min-w-0">
                <h2 class="text-base font-bold tracking-tight text-[hsl(var(--foreground))]">
                  添加网盘账号
                </h2>
                <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                  选择网盘类型并填写凭证，您也可以稍后配置
                </p>
              </div>
            </div>

            <!-- Drive type selection -->
            <div class="space-y-1.5">
              <label class="field-label mb-0">网盘类型</label>
              <div v-if="driveTypesLoading" class="text-xs text-[hsl(var(--muted-foreground))]">
                加载网盘类型中...
              </div>
              <div
                v-else-if="!driveTypes.length"
                class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.55)] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))]"
              >
                未获取到网盘类型，可跳过此步，稍后在“网盘账号”页面添加。
              </div>
              <select
                v-else
                v-model="selectedDriveType"
                :disabled="loading"
                class="field-input h-10"
              >
                <option value="" disabled>请选择网盘类型</option>
                <option v-for="dt in driveTypes" :key="dt.code" :value="dt.code">{{ dt.drive_name }}</option>
              </select>
            </div>

            <div v-if="selectedDriveType" class="space-y-4">
              <div class="space-y-1.5">
                <label class="field-label mb-0">账号名称（可修改）</label>
                <Input
                  v-model="driveAccountName"
                  placeholder="给账号起个名字"
                  :disabled="loading"
                />
              </div>

              <!-- 预创建扫码 / 短信快捷登录 -->
              <SetupDriveAuthBox
                :drive-type="selectedDriveType"
                :config="driveConfig"
                :disabled="loading"
                @patch-config="handleDriveAuthPatch"
                @auth-confirmed="handleDriveAuthConfirmed"
                @error="(msg: string) => { error = msg }"
              />

              <!-- 手动填写 Cookie 与高级字段（支持扫码/短信时默认折叠） -->
              <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] overflow-hidden">
                <button
                  type="button"
                  class="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted)/0.35)] transition-colors cursor-pointer"
                  @click="manualDriveFieldsOpen = !manualDriveFieldsOpen"
                >
                  <span>
                    {{ currentDriveSupportsQuickAuth ? '手动填写 / 高级选项（如手动粘贴 Cookie）' : '填写登录凭证与选项' }}
                  </span>
                  <ChevronDown
                    class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition-transform duration-200"
                    :class="manualDriveFieldsOpen ? 'rotate-180' : ''"
                  />
                </button>

                <div v-if="manualDriveFieldsOpen" class="space-y-3.5 border-t border-[hsl(var(--border)/0.7)] px-3.5 py-3.5">
                  <div v-for="field in currentDriveFields" :key="field.key" class="space-y-1.5">
                    <label class="field-label mb-0">
                      {{ field.label || field.key }}
                    </label>

                    <!-- Switch -->
                    <label
                      v-if="field.input_type === 'switch'"
                      class="flex items-center gap-2 text-sm text-[hsl(var(--foreground))] cursor-pointer"
                    >
                      <input
                        v-model="driveConfig[field.key]"
                        type="checkbox"
                        class="h-4 w-4 rounded border-[hsl(var(--border))] accent-[hsl(var(--primary))]"
                        :disabled="loading"
                      />
                      <span>{{ driveConfig[field.key] ? '开启' : '关闭' }}</span>
                    </label>

                    <!-- Number -->
                    <Input
                      v-else-if="field.input_type === 'number'"
                      v-model="driveConfig[field.key]"
                      type="number"
                      :placeholder="field.placeholder || ''"
                      :disabled="loading"
                    />

                    <!-- Textarea -->
                    <textarea
                      v-else-if="field.input_type === 'textarea'"
                      v-model="driveConfig[field.key]"
                      :rows="field.secret ? 4 : 3"
                      class="field-input min-h-[84px] h-auto resize-none py-2.5"
                      :placeholder="field.placeholder || ''"
                      :disabled="loading"
                    />

                    <!-- Password / Text -->
                    <div v-else class="relative">
                      <Input
                        v-model="driveConfig[field.key]"
                        :type="field.input_type === 'password' && !isDriveSecretFieldRevealed(field.key) ? 'password' : 'text'"
                        :placeholder="field.placeholder || ''"
                        :disabled="loading"
                        :class="field.input_type === 'password' ? 'pr-10' : ''"
                      />
                      <button
                        v-if="field.input_type === 'password'"
                        type="button"
                        class="absolute right-3 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))] cursor-pointer"
                        :aria-label="isDriveSecretFieldRevealed(field.key) ? '隐藏' : '显示'"
                        @click="toggleDriveSecretField(field.key)"
                      >
                        <EyeOff v-if="isDriveSecretFieldRevealed(field.key)" class="h-4 w-4" />
                        <Eye v-else class="h-4 w-4" />
                      </button>
                    </div>

                    <p v-if="field.description" class="text-xs text-[hsl(var(--muted-foreground))]">
                      {{ field.description }}
                    </p>
                  </div>
                </div>
              </div>
            </div>

            <!-- Step 2b: 已落库实号后原地一次配置媒体库根目录与默认转存目录 -->
            <div
              v-if="createdAccountId"
              data-testid="setup-library-root-card"
              class="space-y-3.5 rounded-2xl border border-emerald-500/35 bg-emerald-500/[0.06] p-4"
            >
              <div class="flex items-start gap-2.5">
                <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-emerald-500" />
                <div class="min-w-0">
                  <div class="text-xs font-semibold text-[hsl(var(--foreground))]">
                    账号「{{ createdAccountName }}」已连接成功！一次配好媒体库与转存目录（推荐）
                  </div>
                  <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                    均填写网盘内路径，保存后静态大库 / STRM 扫描与追剧动态缓存自动生效，进首页无需二次补充。
                  </p>
                  <p
                    v-if="selectedDriveType === '115' && createdAccountConfig.life_delta_enabled"
                    data-testid="setup-115-life-delta-badge"
                    class="mt-1 text-[11px] font-medium text-emerald-700 dark:text-emerald-300"
                  >
                    ✓ 已默认开启 115 生活事件「标准定时增量（每 5 分钟）」监听站外操作（站内操作 0 秒自动同步），后续可在「网盘账号 → 编辑」随时调整。
                  </p>
                </div>
              </div>

              <div class="space-y-1.5">
                <label class="field-label mb-0 text-[11px]">默认媒体库根目录（静态大库 · STRM 扫描，防误扫个人照片）</label>
                <div class="flex flex-wrap items-center gap-2">
                  <Input
                    v-model="libraryRootInput"
                    placeholder="例如：/影视 或 /媒体库（留空则稍后配置）"
                    class="h-9 flex-1 font-mono text-xs"
                    :disabled="savingLibraryRoot"
                  />
                  <Button
                    v-if="!createdAccountTvOnly"
                    type="button"
                    variant="outline"
                    size="sm"
                    class="h-9 shrink-0 text-xs"
                    :disabled="savingLibraryRoot"
                    @click="openDirPicker('library')"
                  >
                    <FolderOpen class="mr-1.5 h-3.5 w-3.5" />
                    浏览目录
                  </Button>
                </div>
                <div
                  v-if="libraryRootWarning"
                  class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
                >
                  {{ libraryRootWarning }}
                </div>
              </div>

              <div class="space-y-1.5">
                <label class="field-label mb-0 text-[11px]">默认转存目录（动态区 · 追剧落盘与监控源，可选）</label>
                <div class="flex flex-wrap items-center gap-2">
                  <Input
                    v-model="transferDirInput"
                    placeholder="例如：/转存目录 或 /待整理（留空则稍后配置）"
                    class="h-9 flex-1 font-mono text-xs"
                    :disabled="savingLibraryRoot"
                  />
                  <Button
                    v-if="!createdAccountTvOnly"
                    type="button"
                    variant="outline"
                    size="sm"
                    class="h-9 shrink-0 text-xs"
                    :disabled="savingLibraryRoot"
                    @click="openDirPicker('transfer')"
                  >
                    <FolderOpen class="mr-1.5 h-3.5 w-3.5" />
                    浏览目录
                  </Button>
                </div>
                <div
                  v-if="transferDirWarning"
                  class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
                >
                  {{ transferDirWarning }}
                </div>
              </div>

              <div
                v-if="libraryRootInput.trim()"
                data-testid="setup-library-init-kind"
                class="space-y-2 rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.75)] p-3"
              >
                <div class="text-[11px] font-semibold text-[hsl(var(--foreground))]">
                  该媒体库目录当前状态（决定完成后是否执行首次 STRM 全量同步）
                </div>
                <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <button
                    type="button"
                    class="rounded-xl border p-2.5 text-left transition-all cursor-pointer"
                    :class="
                      libraryInitKind === 'existing'
                        ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                        : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:border-[hsl(var(--primary)/0.45)]'
                    "
                    @click="libraryInitKind = 'existing'"
                  >
                    <div class="flex items-center justify-between gap-1.5 text-xs font-semibold text-[hsl(var(--foreground))]">
                      <span>已有整理好的影视大库</span>
                      <span
                        v-if="libraryInitKind === 'existing'"
                        class="rounded-full bg-[hsl(var(--primary)/0.16)] px-1.5 py-0.5 text-[10px] text-[hsl(var(--primary))]"
                      >
                        已选
                      </span>
                    </div>
                    <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      目录里已有影片，向导完成后一键执行首次 STRM 全量同步，立刻生成播放索引。
                    </p>
                  </button>
                  <button
                    type="button"
                    class="rounded-xl border p-2.5 text-left transition-all cursor-pointer"
                    :class="
                      libraryInitKind === 'empty'
                        ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                        : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:border-[hsl(var(--primary)/0.45)]'
                    "
                    @click="libraryInitKind = 'empty'"
                  >
                    <div class="flex items-center justify-between gap-1.5 text-xs font-semibold text-[hsl(var(--foreground))]">
                      <span>全新空媒体库（从零开始）</span>
                      <span
                        v-if="libraryInitKind === 'empty'"
                        class="rounded-full bg-[hsl(var(--primary)/0.16)] px-1.5 py-0.5 text-[10px] text-[hsl(var(--primary))]"
                      >
                        已选
                      </span>
                    </div>
                    <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      目录目前为空，无需跑全量同步；后续追剧或监控整理入库后自动增量生成 .strm。
                    </p>
                  </button>
                </div>
              </div>

              <div class="space-y-2 rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.75)] p-3">
                <div class="flex flex-wrap items-center justify-between gap-1.5">
                  <label class="field-label mb-0 text-[11px]">STRM 播放前缀地址（写进 .strm 的 302 入口，提前填好免漏配）</label>
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.5)] px-2 py-0.5 text-[10px] font-medium text-[hsl(var(--foreground))] hover:border-[hsl(var(--cinema-gold)/0.55)] cursor-pointer"
                    @click="fillCurrentOriginToStrmPrefix"
                  >
                    <Globe class="h-3 w-3" />
                    填入当前地址
                  </button>
                </div>
                <div class="grid grid-cols-1 gap-2 sm:grid-cols-[1fr_9rem]">
                  <Input
                    v-model="strmPrefixUrlInput"
                    placeholder="例如：http://192.168.1.10:5116"
                    class="h-9 font-mono text-xs"
                    :disabled="savingLibraryRoot"
                  />
                  <Input
                    v-model="strmRootDirInput"
                    placeholder="本地 STRM 根目录 /strm"
                    class="h-9 font-mono text-xs"
                    :disabled="savingLibraryRoot"
                  />
                </div>
                <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                  默认采用 <strong>按账号分目录（推荐）</strong> 布局并自动生成文件编号防篡改锚点，保存后即就绪。
                </p>
                <div
                  v-if="strmPrefixWarning"
                  class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
                >
                  {{ strmPrefixWarning }}
                </div>
              </div>

              <div
                v-if="createdAccountTvOnly"
                class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
              >
                当前 UC 账号为 TV 扫码模式（无网页 Cookie），暂不支持在线浏览目录树；可直接手动填写网盘内路径（如 <code>/媒体库</code>、<code>/转存目录</code>）或点击下方稍后配置。
              </div>

              <div class="flex gap-2.5 pt-1">
                <Button variant="outline" class="flex-1 text-xs" :disabled="savingLibraryRoot" @click="currentStep = 3">
                  稍后在网盘页配置
                </Button>
                <Button class="flex-1 text-xs" :disabled="savingLibraryRoot" @click="handleSaveLibraryRootAndContinue">
                  <Loader2 v-if="savingLibraryRoot" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                  {{ hasAnyBusinessDirInput ? '保存目录与地址并继续' : '直接下一步' }}
                  <ChevronRight class="ml-1 h-3.5 w-3.5" />
                </Button>
              </div>
            </div>

            <div v-else class="flex gap-3 pt-1">
              <Button variant="outline" class="flex-1" @click="skipStep2">
                <SkipForward class="mr-1.5 h-4 w-4" />
                跳过此步
              </Button>
              <Button
                class="flex-1"
                :disabled="!step2Valid || loading"
                @click="handleAddDriveAccount"
              >
                <template v-if="loading">
                  <svg class="mr-2 h-4 w-4 animate-spin" viewBox="0 0 24 24" fill="none">
                    <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
                    <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z" />
                  </svg>
                  添加并检测中...
                </template>
                <template v-else>
                  添加并配置目录
                  <ChevronRight class="ml-1 h-4 w-4" />
                </template>
              </Button>
            </div>
          </div>

          <!-- 居中网盘目录选择器 -->
          <BaseModal
            :open="dirPickerOpen"
            :title="dirPickerTarget === 'transfer' ? '选择网盘内默认转存目录' : '选择网盘内媒体库根目录'"
            :subtitle="`当前路径：${dirPickerPath}`"
            size="md"
            @close="dirPickerOpen = false"
          >
            <div class="space-y-3 text-xs">
              <div class="flex items-center justify-between gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  class="h-7 px-2.5 text-xs"
                  :disabled="dirPickerPath === '/' || dirPickerLoading"
                  @click="goParentDir"
                >
                  <ArrowLeft class="mr-1 h-3 w-3" />
                  上一级
                </Button>
                <Button
                  type="button"
                  size="sm"
                  class="h-7 px-3 text-xs"
                  @click="confirmDirPickerPath(dirPickerPath)"
                >
                  选择当前目录（{{ dirPickerPath }}）
                </Button>
              </div>

              <div v-if="dirPickerError" class="rounded-lg border border-rose-500/30 bg-rose-500/10 p-2.5 text-rose-600 dark:text-rose-300">
                {{ dirPickerError }}
              </div>
              <div v-else-if="dirPickerLoading" class="flex items-center justify-center gap-2 py-8 text-[hsl(var(--muted-foreground))]">
                <Loader2 class="h-4 w-4 animate-spin" />
                正在读取网盘目录...
              </div>
              <div v-else-if="!dirPickerItems.length" class="py-6 text-center text-[hsl(var(--muted-foreground))]">
                当前目录下没有子文件夹，可直接点击上方「选择当前目录」。
              </div>
              <div v-else class="max-h-64 space-y-1 overflow-y-auto">
                <div
                  v-for="item in dirPickerItems"
                  :key="item.path"
                  class="flex items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.7)] px-3 py-2 hover:bg-[hsl(var(--muted)/0.45)]"
                >
                  <button
                    type="button"
                    class="flex min-w-0 flex-1 items-center gap-2 text-left font-medium text-[hsl(var(--foreground))] cursor-pointer"
                    @click="loadDirPicker(item.path)"
                  >
                    <FolderOpen class="h-4 w-4 shrink-0 text-[hsl(var(--cinema-gold))]" />
                    <span class="truncate">{{ item.name }}</span>
                  </button>
                  <Button size="sm" variant="ghost" class="h-7 px-2 text-[11px]" @click="confirmDirPickerPath(item.path)">
                    选中
                  </Button>
                </div>
              </div>
            </div>
          </BaseModal>

          <!-- Step 3: Optional TMDB API Key -->
          <div v-if="currentStep === 3" class="space-y-4">
            <div class="flex items-center gap-3.5 border-b border-[hsl(var(--border)/0.75)] pb-4">
              <div class="mp-icon-badge h-10 w-10 shrink-0">
                <Clapperboard class="h-5 w-5" />
              </div>
              <div class="min-w-0">
                <h2 class="text-base font-bold tracking-tight text-[hsl(var(--foreground))]">
                  配置 TMDB API Key（可选）
                </h2>
                <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                  用于影视元数据识别、中文海报与智能重命名，也可跳过稍后再配置
                </p>
              </div>
            </div>

            <div class="space-y-2">
              <label class="field-label mb-0">TMDB API Key（v3，32 位字符）</label>
              <div class="relative">
                <Input
                  v-model="tmdbApiKey"
                  :type="showTmdbApiKey ? 'text' : 'password'"
                  placeholder="粘贴 32 位 TMDB v3 API Key"
                  class="pr-10 font-mono text-xs"
                  :disabled="loading || tmdbTesting"
                />
                <button
                  type="button"
                  class="absolute right-3 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))] cursor-pointer"
                  :aria-label="showTmdbApiKey ? '隐藏' : '显示'"
                  @click="showTmdbApiKey = !showTmdbApiKey"
                >
                  <EyeOff v-if="showTmdbApiKey" class="h-4 w-4" />
                  <Eye v-else class="h-4 w-4" />
                </button>
              </div>
              <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                格式提示：请填写 TMDB 后台「设置 → API」里的 <strong>API 密钥（v3，32 位字母数字）</strong>，不要填写以 <code>eyJ</code> 开头的超长 v4 读取令牌。
              </p>
            </div>

            <div class="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                :disabled="!tmdbApiKey.trim() || tmdbTesting || loading"
                @click="handleTestTmdb"
              >
                <Loader2 v-if="tmdbTesting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                <PlugZap v-else class="mr-1.5 h-3.5 w-3.5" />
                {{ tmdbTesting ? '测试中...' : '测试 TMDB 连通性' }}
              </Button>
              <span
                v-if="tmdbTestResult"
                class="inline-flex items-center gap-1 text-xs font-medium"
                :class="tmdbTestResult.ok ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'"
              >
                <CheckCircle2 v-if="tmdbTestResult.ok" class="h-3.5 w-3.5 shrink-0" />
                <AlertCircle v-else class="h-3.5 w-3.5 shrink-0" />
                <span>{{ tmdbTestResult.message }}{{ tmdbTestResult.ok && tmdbTestResult.latencyMs ? `（${tmdbTestResult.latencyMs}ms）` : '' }}</span>
              </span>
            </div>

            <div class="flex gap-3 pt-1">
              <Button variant="outline" class="flex-1" :disabled="loading" @click="skipStep3">
                <SkipForward class="mr-1.5 h-4 w-4" />
                跳过此步
              </Button>
              <Button
                class="flex-1"
                :disabled="!tmdbApiKey.trim() || loading"
                @click="handleSaveTmdbStep"
              >
                <Loader2 v-if="loading" class="mr-2 h-4 w-4 animate-spin" />
                <template v-else>
                  保存并继续
                  <ChevronRight class="ml-1 h-4 w-4" />
                </template>
              </Button>
            </div>
          </div>

          <!-- Step 4: Complete -->
          <div v-if="currentStep === 4" class="space-y-5 py-2 text-center">
            <div
              class="mx-auto flex h-18 w-18 items-center justify-center rounded-2xl border border-[hsl(var(--cinema-gold)/0.35)] bg-[hsl(var(--cinema-gold)/0.12)] text-[hsl(var(--cinema-gold))] shadow-sm"
            >
              <PartyPopper class="h-9 w-9" />
            </div>

            <div>
              <h2 class="text-xl font-bold tracking-tight text-[hsl(var(--foreground))]">
                初始化完成
              </h2>
              <p class="mt-2 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] sm:text-sm">
                {{
                  step2Added && step3Added
                    ? '管理员账号、网盘与 TMDB 已全部配置完成。'
                    : step2Added
                      ? '管理员账号和网盘已配置完成，TMDB 可稍后在系统设置中补充。'
                      : step3Added
                        ? '管理员账号和 TMDB 已配置完成，网盘账号可稍后在设置中添加。'
                        : '管理员账号已创建，您可以稍后在设置中添加网盘账号与 TMDB 密钥。'
                }}
              </p>
            </div>

            <div
              v-if="step2Added && (libraryRootInput.trim() || transferDirInput.trim() || strmConfigSaved)"
              class="space-y-1.5 rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-4 py-3 text-left text-xs"
            >
              <div class="font-semibold text-[hsl(var(--foreground))]">已完成配置摘要</div>
              <div v-if="libraryRootInput.trim()" class="text-[hsl(var(--muted-foreground))]">
                媒体库根目录：<code class="font-mono text-[hsl(var(--foreground))]">{{ normalizePosixDir(libraryRootInput) }}</code>
                <span class="ml-1.5 rounded-full border border-[hsl(var(--border))] px-1.5 py-0.5 text-[10px]">
                  {{ libraryInitKind === 'existing' ? '已有整理好的影视大库' : '全新空媒体库' }}
                </span>
              </div>
              <div v-if="transferDirInput.trim()" class="text-[hsl(var(--muted-foreground))]">
                默认转存目录：<code class="font-mono text-[hsl(var(--foreground))]">{{ normalizePosixDir(transferDirInput) }}</code>
              </div>
              <div v-if="strmPrefixUrlInput.trim()" class="text-[hsl(var(--muted-foreground))]">
                STRM 前缀与模式：<code class="font-mono text-[hsl(var(--foreground))]">{{ strmPrefixUrlInput.trim() }}</code> · 按账号分目录（推荐）
              </div>
            </div>

            <div
              v-if="step2Added && libraryRootInput.trim() && libraryInitKind === 'existing'"
              data-testid="setup-step4-full-sync-cta"
              class="space-y-3 rounded-2xl border border-emerald-500/35 bg-emerald-500/[0.06] p-4 text-left"
            >
              <p class="text-xs leading-relaxed text-[hsl(var(--foreground))]">
                您选择了<strong>「已有整理好的影视大库」</strong>，建议立即执行一次 <strong>STRM 全量同步</strong>，后台将自动扫盘并生成本地 <code class="font-mono">.strm</code> 文件（支持断点续扫，可随时切页）。
              </p>
              <div class="flex flex-col gap-2 sm:flex-row">
                <Button
                  class="flex-1"
                  size="lg"
                  :disabled="startingFullStrmSync"
                  @click="handleStartFullStrmSyncAndEnter"
                >
                  <Loader2 v-if="startingFullStrmSync" class="mr-2 h-4 w-4 animate-spin" />
                  <RefreshCw v-else class="mr-2 h-4 w-4" />
                  {{ startingFullStrmSync ? '正在启动全量同步...' : '立即执行首次 STRM 全量同步' }}
                </Button>
                <Button
                  variant="outline"
                  size="lg"
                  class="sm:w-40"
                  :disabled="startingFullStrmSync"
                  @click="enterSystem"
                >
                  稍后同步，进首页
                </Button>
              </div>
            </div>

            <template v-else>
              <p
                v-if="step2Added && libraryRootInput.trim() && libraryInitKind === 'empty'"
                class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.35)] px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]"
              >
                已按<strong>「全新空媒体库」</strong>就绪，无需预先跑 STRM 全量同步；后续追剧转存或监控整理入库后将自动增量生成 <code class="font-mono">.strm</code> 并局部刷新媒体库。
              </p>
              <Button class="w-full" size="lg" @click="enterSystem">
                进入系统
                <ChevronRight class="ml-1 h-4 w-4" />
              </Button>
            </template>
          </div>
        </div>
      </PageFrame>
    </div>
  </div>
</template>
