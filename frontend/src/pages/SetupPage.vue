<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import {
  AlertCircle, UserPlus, HardDrive, PartyPopper,
  ChevronRight, Check, SkipForward, Eye, EyeOff, Sun, Moon, Copy,
} from 'lucide-vue-next'

import { initAdmin } from '@/api/setup'
import { createDriveAccount, fetchDriveTypes } from '@/api/extensions'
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
  try {
    await navigator.clipboard.writeText(SETUP_TOKEN_LOG_CMD)
    setupLogCmdCopied.value = true
    window.setTimeout(() => {
      setupLogCmdCopied.value = false
    }, 2200)
  } catch {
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

const currentDriveType = computed(
  () => driveTypes.value.find((item) => item.code === selectedDriveType.value) || null,
)
const currentDriveFields = computed<ConfigFieldItem[]>(() => currentDriveType.value?.config_fields || [])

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

// Keep in sync with DriveAccountsSection: a new account needs at least one
// meaningful login parameter filled in.
function hasAnyConfigValue(config: Record<string, any>) {
  return Object.values(config || {}).some((value) => {
    if (typeof value === 'boolean') return value
    if (typeof value === 'number') return !Number.isNaN(value)
    return String(value ?? '').trim() !== ''
  })
}

const step2Valid = computed(() => Boolean(selectedDriveType.value) && hasAnyConfigValue(driveConfig.value))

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
  driveConfig.value = cloneConfig(target?.default_config || {})
  resetDriveSecretFields()
})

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
  { step: 3, label: '完成', icon: PartyPopper },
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

async function handleAddDriveAccount() {
  if (!step2Valid.value) return
  error.value = ''
  loading.value = true
  try {
    await createDriveAccount({
      name: driveAccountName.value.trim() || currentDriveType.value?.drive_name || selectedDriveType.value,
      drive_type: selectedDriveType.value,
      config: cloneConfig(driveConfig.value),
      enabled: true,
      is_default: true,
    })
    step2Added.value = true
    currentStep.value = 3
  } catch (e: any) {
    error.value = e?.response?.data?.detail || e?.message || '添加网盘账号失败'
  } finally {
    loading.value = false
  }
}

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

    <div class="relative z-10 w-full max-w-lg">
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
          <div class="flex items-center gap-2">
            <div
              class="flex h-8 w-8 items-center justify-center rounded-full text-xs font-bold transition-all"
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
              class="hidden text-xs font-semibold sm:inline"
              :class="currentStep >= item.step ? 'text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
            >
              {{ item.label }}
            </span>
          </div>
          <div
            v-if="idx < stepItems.length - 1"
            class="mx-3 h-0.5 w-8 rounded-full sm:w-12 transition-colors"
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
                <label class="field-label mb-0">账号名称（可选）</label>
                <Input
                  v-model="driveAccountName"
                  placeholder="给账号起个名字"
                  :disabled="loading"
                />
              </div>

              <!-- Dynamic login config fields (matches real add-account form) -->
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

            <div class="flex gap-3 pt-1">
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
                  添加中...
                </template>
                <template v-else>
                  添加并继续
                  <ChevronRight class="ml-1 h-4 w-4" />
                </template>
              </Button>
            </div>
          </div>

          <!-- Step 3: Complete -->
          <div v-if="currentStep === 3" class="space-y-6 py-2 text-center">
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
                {{ step2Added ? '管理员账号和网盘已配置完成。' : '管理员账号已创建，您可以稍后在设置中添加网盘账号。' }}
              </p>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                欢迎使用 cloudautostrm！
              </p>
            </div>

            <Button class="w-full" size="lg" @click="enterSystem">
              进入系统
              <ChevronRight class="ml-1 h-4 w-4" />
            </Button>
          </div>
        </div>
      </PageFrame>
    </div>
  </div>
</template>
