<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  AlertCircle,
  LogIn,
  Eye,
  EyeOff,
  Sun,
  Moon,
  Sparkles,
  Lock,
  User,
  Film,
  ChevronRight,
} from 'lucide-vue-next'

import { useAuthStore } from '@/stores/auth'
import { useTheme } from '@/composables/useTheme'
import { getHealth } from '@/api/health'
import { fetchPublicLoginBackground, type LoginBackgroundPublic } from '@/api/systemSettings'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import Button from '@/components/ui/button/Button.vue'
import Input from '@/components/ui/input/Input.vue'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const { theme, toggleTheme } = useTheme()

const username = ref('')
const password = ref('')
const showPassword = ref(false)
const loading = ref(false)
const error = ref('')

const bgConfig = ref<LoginBackgroundPublic | null>(null)
const activeIndex = ref(0)
const failedUrls = ref<Set<string>>(new Set())
const imageLoaded = ref(false)
let rotateTimer: ReturnType<typeof setInterval> | null = null
let disposed = false

const telegramGroupUrl = ref('')
const telegramGroupHandle = ref('')

function safeExternalHttpUrl(raw: string | null | undefined): string | undefined {
  const s = String(raw || '').trim()
  if (!s) return undefined
  try {
    const parsed = new URL(s)
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href
    }
  } catch {
    return undefined
  }
  return undefined
}

const safeTelegramGroupUrl = computed(() => safeExternalHttpUrl(telegramGroupUrl.value))

const validItems = computed(() => {
  const cfg = bgConfig.value
  if (!cfg || cfg.mode === 'solid') return []
  return (cfg.items || []).filter((it) => it.url && !failedUrls.value.has(it.url))
})

const activeBgItem = computed(() => {
  const list = validItems.value
  if (!list.length) return null
  return list[activeIndex.value % list.length] || null
})

const hasBackdropImage = computed(() => Boolean(activeBgItem.value && imageLoaded.value))

const backdropImageStyle = computed(() => {
  const blur = bgConfig.value?.blur_px ?? 0
  return {
    filter: blur > 0 ? `blur(${blur}px)` : undefined,
    transform: blur > 0 ? 'scale(1.06)' : undefined,
  }
})

const backdropOverlayStyle = computed(() => {
  const op = bgConfig.value?.overlay_opacity ?? 0.32
  return {
    background:
      theme.value === 'dark'
        ? `linear-gradient(180deg, rgba(10,12,18,${Math.min(0.9, op + 0.14)}) 0%, rgba(10,12,18,${Math.min(0.92, op + 0.22)}) 100%)`
        : `linear-gradient(180deg, rgba(15,18,26,${Math.max(0.12, op - 0.08)}) 0%, rgba(15,18,26,${Math.min(0.8, op + 0.12)}) 100%)`,
  }
})

function stopRotate() {
  if (rotateTimer) {
    clearInterval(rotateTimer)
    rotateTimer = null
  }
}

function startRotate() {
  stopRotate()
  const sec = bgConfig.value?.rotate_seconds ?? 12
  if (sec > 0 && validItems.value.length > 1) {
    rotateTimer = setInterval(() => {
      if (validItems.value.length > 1) {
        activeIndex.value = (activeIndex.value + 1) % validItems.value.length
      }
    }, sec * 1000)
  }
}

function nextPoster() {
  if (validItems.value.length <= 1) return
  activeIndex.value = (activeIndex.value + 1) % validItems.value.length
  startRotate()
}

function handleBgError(url: string) {
  const next = new Set(failedUrls.value)
  next.add(url)
  failedUrls.value = next
  imageLoaded.value = false
  if (validItems.value.length > 0) {
    activeIndex.value = activeIndex.value % validItems.value.length
  }
}

async function loadLoginBackground() {
  try {
    const res = await fetchPublicLoginBackground()
    bgConfig.value = res
    activeIndex.value = 0
    failedUrls.value = new Set()
    startRotate()
  } catch {
    bgConfig.value = null
  }
}

async function loadPublicCommunityInfo() {
  try {
    const health = await getHealth()
    if (disposed) return
    telegramGroupUrl.value = typeof health.telegram_group_url === 'string' ? health.telegram_group_url : ''
    telegramGroupHandle.value = typeof health.telegram_group_handle === 'string' ? health.telegram_group_handle : ''
  } catch {
    if (disposed) return
    telegramGroupUrl.value = ''
    telegramGroupHandle.value = ''
  }
}

onMounted(() => {
  void loadLoginBackground()
  void loadPublicCommunityInfo()
})

onBeforeUnmount(() => {
  disposed = true
  stopRotate()
})

async function handleLogin() {
  if (loading.value) return
  error.value = ''
  if (!username.value.trim()) {
    error.value = '请输入用户名'
    return
  }
  if (!password.value) {
    error.value = '请输入密码'
    return
  }

  loading.value = true
  try {
    await authStore.login(username.value.trim(), password.value)
    const rawRedirect = typeof route.query.redirect === 'string' ? route.query.redirect.trim() : ''
    const safeRedirect =
      rawRedirect.startsWith('/') && !rawRedirect.startsWith('//') && !rawRedirect.startsWith('/login')
        ? rawRedirect
        : '/'
    router.replace(safeRedirect)
  } catch (e: any) {
    error.value = e?.response?.data?.message || e?.response?.data?.detail || e?.message || '登录失败，请检查用户名或密码'
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="mp-app-bg relative flex min-h-[100dvh] items-center justify-center overflow-hidden p-4">
    <!-- Dynamic Douban / Custom cinematic backdrop -->
    <div v-if="activeBgItem" class="pointer-events-none fixed inset-0 z-0 overflow-hidden">
      <transition name="bg-fade" mode="out-in">
        <img
          :key="activeBgItem.url"
          :src="activeBgItem.url"
          :alt="activeBgItem.title || '登录页背景'"
          class="h-full w-full object-cover transition-opacity duration-700"
          :class="imageLoaded ? 'opacity-100' : 'opacity-0'"
          :style="backdropImageStyle"
          referrerpolicy="no-referrer"
          @load="imageLoaded = true"
          @error="handleBgError(activeBgItem.url)"
        />
      </transition>
      <div
        class="absolute inset-0 transition-opacity duration-500"
        :class="imageLoaded ? 'opacity-100' : 'opacity-0'"
        :style="backdropOverlayStyle"
      />
    </div>

    <!-- Subtle warm studio spotlight (fallback or solid mode) -->
    <template v-if="!hasBackdropImage">
      <div
        class="pointer-events-none absolute -top-28 -left-24 h-[400px] w-[400px] rounded-full bg-[hsl(var(--cinema-gold)/0.13)] blur-[120px]"
        style="animation: mp-float-slow 14s ease-in-out infinite"
      />
      <div
        class="pointer-events-none absolute -right-24 -bottom-28 h-[380px] w-[380px] rounded-full bg-[hsl(var(--cinema-gold)/0.09)] blur-[120px]"
        style="animation: mp-float-reverse 16s ease-in-out infinite"
      />
    </template>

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

    <!-- Bottom-left poster badge & manual switcher -->
    <div
      v-if="hasBackdropImage && activeBgItem"
      class="fixed bottom-4 left-4 z-20 flex max-w-[calc(100vw-2rem)] items-center gap-2 rounded-full border border-white/15 bg-black/45 px-3 py-1.5 text-[11px] text-white/90 backdrop-blur-md"
    >
      <Film class="h-3.5 w-3.5 shrink-0 text-amber-300" />
      <span class="truncate">
        <template v-if="activeBgItem.title">
          {{ activeBgItem.source ? `${activeBgItem.source} · ` : '' }}《{{ activeBgItem.title }}》<template v-if="activeBgItem.year"> ({{ activeBgItem.year }})</template><template v-if="activeBgItem.rating"> ★ {{ activeBgItem.rating.toFixed(1) }}</template>
        </template>
        <template v-else>
          {{ activeBgItem.source || '自定义背景' }}
        </template>
      </span>
      <button
        v-if="validItems.length > 1"
        type="button"
        class="ml-0.5 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-white/15 text-white transition hover:bg-white/25 cursor-pointer"
        title="切换下一张背景"
        @click="nextPoster"
      >
        <ChevronRight class="h-3.5 w-3.5" />
      </button>
    </div>

    <div class="relative z-10 w-full max-w-[408px]">
      <!-- Brand emblem -->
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
        <h1
          class="text-2xl font-bold tracking-tight transition-colors"
          :class="hasBackdropImage ? 'text-white drop-shadow-[0_2px_10px_rgba(0,0,0,0.55)]' : 'text-[hsl(var(--foreground))]'"
        >
          cloudautostrm
        </h1>
        <p
          class="mt-2 inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition-colors"
          :class="
            hasBackdropImage
              ? 'border-white/15 bg-black/35 text-white/90 backdrop-blur-md'
              : 'border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.75)] text-[hsl(var(--muted-foreground))] backdrop-blur-sm'
          "
        >
          <Sparkles :size="13" class="text-[hsl(var(--cinema-gold))]" />
          网盘自动转存与 STRM 私人影院中枢
        </p>
      </div>

      <!-- Studio login card (aligned with PageFrame 24px + specular top hairline + ambient sheen) -->
      <PageFrame
        padding="none"
        class="overflow-hidden transition-all"
        :class="hasBackdropImage ? 'login-card--backdrop' : ''"
      >
        <div class="p-6 pb-4 sm:p-7 sm:pb-5">
          <div class="mb-6 text-center">
            <h2 class="text-lg font-semibold tracking-tight text-[hsl(var(--foreground))]">
              欢迎回来
            </h2>
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
              登录以管理您的追剧任务、媒体整理与 302 播放
            </p>
          </div>

          <form class="space-y-4" @submit.prevent="handleLogin">
            <!-- Error -->
            <div
              v-if="error"
              class="flex items-start gap-2 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3.5 py-2.5 text-xs font-medium text-rose-600 dark:text-rose-300"
            >
              <AlertCircle class="mt-0.5 h-4 w-4 shrink-0 text-rose-500" />
              <span class="leading-relaxed">{{ error }}</span>
            </div>

            <!-- Username -->
            <div class="space-y-1.5">
              <label class="field-label mb-0">
                用户名
              </label>
              <div class="relative">
                <User class="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
                <Input
                  v-model="username"
                  placeholder="请输入用户名"
                  autocomplete="username"
                  class="h-11 pl-10"
                  :disabled="loading"
                />
              </div>
            </div>

            <!-- Password -->
            <div class="space-y-1.5">
              <div class="flex items-center justify-between">
                <label class="field-label mb-0">
                  密码
                </label>
                <span class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                  Enter 登录
                </span>
              </div>
              <div class="relative">
                <Lock class="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
                <Input
                  v-model="password"
                  :type="showPassword ? 'text' : 'password'"
                  placeholder="请输入密码"
                  autocomplete="current-password"
                  class="h-11 pl-10 pr-10"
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
            </div>

            <!-- Submit -->
            <Button
              type="submit"
              size="lg"
              class="mt-2 h-11 w-full text-sm font-semibold"
              :disabled="loading"
            >
              <LogIn v-if="!loading" class="mr-2 h-4 w-4" />
              <svg
                v-else
                class="mr-2 h-4 w-4 animate-spin"
                viewBox="0 0 24 24"
                fill="none"
              >
                <circle
                  class="opacity-25"
                  cx="12" cy="12" r="10"
                  stroke="currentColor"
                  stroke-width="4"
                />
                <path
                  class="opacity-75"
                  fill="currentColor"
                  d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"
                />
              </svg>
              {{ loading ? '正在验证...' : '立即登录' }}
            </Button>
          </form>
        </div>

        <div class="px-6 pb-5 pt-0.5 text-center">
          <p class="flex flex-wrap items-center justify-center gap-x-2 gap-y-1 text-[11px] font-medium text-[hsl(var(--muted-foreground)/0.85)]">
            <span>cloudautostrm · Self-Hosted Media Automation</span>
            <template v-if="safeTelegramGroupUrl">
              <span class="opacity-45">·</span>
              <a
                :href="safeTelegramGroupUrl"
                target="_blank"
                rel="noopener noreferrer"
                class="text-sky-600 transition hover:underline dark:text-[hsl(var(--cinema-gold))]"
              >
                TG 交流群{{ telegramGroupHandle ? ` ${telegramGroupHandle}` : '' }}
              </a>
            </template>
          </p>
        </div>
      </PageFrame>
    </div>
  </div>
</template>

<style scoped>
.bg-fade-enter-active,
.bg-fade-leave-active {
  transition: opacity 0.65s ease;
}
.bg-fade-enter-from,
.bg-fade-leave-to {
  opacity: 0;
}
</style>

<style>
.page-workspace-frame.login-card--backdrop {
  background: rgba(255, 255, 255, 0.86);
  border-color: rgba(255, 255, 255, 0.55);
  backdrop-filter: blur(28px) saturate(1.4);
  -webkit-backdrop-filter: blur(28px) saturate(1.4);
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.9),
    0 24px 60px -18px rgba(0, 0, 0, 0.36);
}

html.dark .page-workspace-frame.login-card--backdrop {
  background: rgba(19, 21, 27, 0.8);
  border-color: rgba(255, 255, 255, 0.13);
  backdrop-filter: blur(28px) saturate(1.4);
  -webkit-backdrop-filter: blur(28px) saturate(1.4);
  box-shadow:
    inset 0 1px 0 rgba(255, 245, 224, 0.1),
    0 28px 64px -18px rgba(0, 0, 0, 0.72),
    0 0 0 1px rgba(255, 255, 255, 0.04);
}
</style>
