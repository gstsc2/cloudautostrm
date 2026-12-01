<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { LogIn, Eye, EyeOff, Sun, Moon, Sparkles, Lock, User } from 'lucide-vue-next'

import { useAuthStore } from '@/stores/auth'
import { useTheme } from '@/composables/useTheme'
import Button from '@/components/ui/button/Button.vue'
import Input from '@/components/ui/input/Input.vue'

const router = useRouter()
const authStore = useAuthStore()
const { theme, toggleTheme } = useTheme()

const username = ref('')
const password = ref('')
const showPassword = ref(false)
const loading = ref(false)
const error = ref('')

async function handleLogin() {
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
    router.replace('/')
  } catch (e: any) {
    error.value = e?.response?.data?.detail || e?.message || '登录失败，请检查用户名或密码'
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="mp-app-bg relative flex min-h-screen items-center justify-center overflow-hidden p-4">
    <!-- Subtle warm studio spotlight -->
    <div
      class="pointer-events-none absolute -top-28 -left-24 h-[400px] w-[400px] rounded-full bg-[hsl(var(--cinema-gold)/0.13)] blur-[120px]"
      style="animation: mp-float-slow 14s ease-in-out infinite"
    />
    <div
      class="pointer-events-none absolute -right-24 -bottom-28 h-[380px] w-[380px] rounded-full bg-[hsl(var(--cinema-gold)/0.09)] blur-[120px]"
      style="animation: mp-float-reverse 16s ease-in-out infinite"
    />

    <!-- Top-right theme switcher -->
    <button
      type="button"
      class="fixed right-5 top-5 z-20 inline-flex h-10 w-10 items-center justify-center rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card)/0.9)] text-[hsl(var(--muted-foreground))] backdrop-blur-xl transition hover:border-[hsl(var(--cinema-gold)/0.5)] hover:text-[hsl(var(--foreground))] cursor-pointer"
      :title="theme === 'dark' ? '切换瑞士暖石浅色模式' : '切换影院暗房深色模式'"
      @click="toggleTheme"
    >
      <Sun v-if="theme === 'dark'" :size="17" class="text-[hsl(var(--cinema-gold))]" />
      <Moon v-else :size="16" />
    </button>

    <div class="relative z-10 w-full max-w-[404px]">
      <!-- Brand emblem -->
      <div class="mb-7 text-center">
        <div
          class="mx-auto mb-4 flex h-18 w-18 items-center justify-center rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-2 shadow-[var(--mp-card-shadow)]"
        >
          <img
            src="/icon-512x512.png"
            alt="cloudautostrm"
            class="h-full w-full rounded-xl object-cover"
          />
        </div>
        <h1 class="text-2xl font-bold tracking-tight text-[hsl(var(--foreground))]">
          cloudautostrm
        </h1>
        <p class="mt-1.5 inline-flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--muted-foreground))]">
          <Sparkles :size="13" class="text-[hsl(var(--cinema-gold))]" />
          网盘自动转存与 STRM 私人影院中枢
        </p>
      </div>

      <!-- Studio login card -->
      <div class="glass-panel overflow-hidden">
        <!-- Refined champagne-ink accent hairline -->
        <div class="h-1 w-full bg-gradient-to-r from-[hsl(var(--primary))] via-[hsl(var(--cinema-gold))] to-[hsl(var(--primary-end))]" />

        <div class="p-7">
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
              class="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3.5 py-2.5 text-xs font-medium text-rose-500 dark:text-rose-300"
            >
              {{ error }}
            </div>

            <!-- Username -->
            <div class="space-y-1.5">
              <label class="text-xs font-semibold text-[hsl(var(--foreground)/0.85)]">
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
              <label class="text-xs font-semibold text-[hsl(var(--foreground)/0.85)]">
                密码
              </label>
              <div class="relative">
                <Lock class="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
                <Input
                  v-model="password"
                  :type="showPassword ? 'text' : 'password'"
                  placeholder="请输入密码"
                  autocomplete="current-password"
                  class="h-11 pl-10 pr-10"
                  :disabled="loading"
                  @keyup.enter="handleLogin"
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

        <div class="border-t border-[hsl(var(--border)/0.65)] bg-[hsl(var(--muted)/0.3)] py-3 text-center">
          <p class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
            cloudautostrm &copy; {{ new Date().getFullYear() }} · Self-Hosted Media Automation
          </p>
        </div>
      </div>
    </div>
  </div>
</template>
