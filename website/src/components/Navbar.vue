<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount } from 'vue'
import { Menu, X, ArrowUpRight, Sun, Moon, Volume2, VolumeX, Send } from 'lucide-vue-next'
import { useSiteExperience } from '../composables/useSiteExperience'

const { theme, isAutoTheme, soundEnabled, toggleTheme, toggleSound, playTick } = useSiteExperience()

const scrolled = ref(false)
const scrollProgress = ref(0)
const mobileOpen = ref(false)

const navLinks = [
  { label: '界面演示', href: '#showcase' },
  { label: '堆叠精读', href: '#deck' },
  { label: '网盘支持', href: '#drives' },
  { label: 'Vibe AI', href: '#ai-agent' },
  { label: '三分钟部署', href: '#deploy' },
  { label: '详细 Wiki', href: '#wiki' },
]

function handleScroll() {
  const y = window.scrollY || document.documentElement.scrollTop
  scrolled.value = y > 36
  const docHeight = document.documentElement.scrollHeight - window.innerHeight
  scrollProgress.value = docHeight > 0 ? Math.min(100, Math.max(0, (y / docHeight) * 100)) : 0
}

function closeMobile() {
  mobileOpen.value = false
}

onMounted(() => {
  handleScroll()
  window.addEventListener('scroll', handleScroll, { passive: true })
})

onBeforeUnmount(() => {
  window.removeEventListener('scroll', handleScroll)
})
</script>

<template>
  <header class="fixed inset-x-0 top-0 z-50 px-3 pt-3 transition-all duration-500 sm:px-6 sm:pt-4">
    <div
      class="cinema-topbar relative mx-auto flex max-w-7xl items-center justify-between overflow-hidden rounded-full px-3 transition-all duration-500 sm:px-5"
      :class="scrolled ? 'h-[60px]' : 'h-[66px]'"
    >
      <!-- Brand -->
      <a href="#top" class="group flex items-center gap-3 focus:outline-none">
        <div class="t-border t-subbox-alt relative flex h-9 w-9 items-center justify-center overflow-hidden rounded-xl border shadow-sm transition-transform duration-300 group-hover:scale-105">
          <img src="/logo.png" alt="cloudautostrm logo" class="h-full w-full object-cover" />
        </div>
        <div class="flex items-center gap-2">
          <span class="t-ink text-base font-bold tracking-tight">cloudautostrm</span>
          <span class="t-badge-accent hidden rounded-full border px-2 py-0.5 text-[11px] font-semibold sm:inline-flex">
            v2.37.17
          </span>
        </div>
      </a>

      <!-- Center Nav Links -->
      <nav aria-label="主导航" class="hidden items-center gap-0.5 lg:flex">
        <a
          v-for="item in navLinks"
          :key="item.href"
          :href="item.href"
          class="t-body rounded-full px-3 py-1.5 text-[13px] font-medium transition-colors hover:bg-emerald-500/10 hover:t-ink"
          @click="playTick(560)"
        >
          {{ item.label }}
        </a>
      </nav>

      <!-- Right Actions: Community Group + Theme Circular Dial + Audio Toggle + Deploy CTA -->
      <div class="flex items-center gap-1.5 sm:gap-2">
        <a
          href="https://t.me/cloudautostrm"
          target="_blank"
          rel="noopener noreferrer"
          data-cursor="TELEGRAM"
          title="加入官方 Telegram 交流群 (t.me/cloudautostrm)"
          class="t-border t-subbox-alt t-ink hidden h-8 items-center gap-1.5 rounded-full border px-2.5 text-[11px] font-semibold transition hover:border-sky-500/45 sm:inline-flex"
          @click="playTick(620)"
        >
          <Send class="h-3.5 w-3.5 text-sky-500" />
          <span class="hidden xl:inline">交流群</span>
        </a>

        <button
          type="button"
          data-cursor="AUDIO FX"
          class="t-border t-subbox-alt t-body hidden h-8 items-center gap-1 rounded-full border px-2.5 text-[11px] font-medium transition hover:border-emerald-600/40 sm:inline-flex"
          :title="soundEnabled ? '关闭交互微音效' : '开启交互微音效'"
          @click="toggleSound"
        >
          <Volume2 v-if="soundEnabled" class="h-3.5 w-3.5 text-emerald-500" />
          <VolumeX v-else class="h-3.5 w-3.5 opacity-70" />
          <span class="hidden xl:inline">{{ soundEnabled ? '音效开' : '静音' }}</span>
        </button>

        <button
          type="button"
          data-cursor="SWITCH THEME"
          class="t-border t-subbox-alt t-ink inline-flex h-8 items-center gap-1.5 rounded-full border px-3 text-[11px] font-semibold transition hover:border-amber-500/45"
          :title="
            (theme === 'daylight' ? '当前晨曦模式 · ' : '当前影院模式 · ') +
            (isAutoTheme ? '已随系统外观与昼夜时间自动切换（点击可手动切换）' : '已手动锁定（8小时后恢复自动，或再次点击切回自动）')
          "
          @click="toggleTheme($event)"
        >
          <Sun v-if="theme === 'daylight'" class="h-3.5 w-3.5 text-amber-600" />
          <Moon v-else class="h-3.5 w-3.5 text-[#f3d999]" />
          <span>{{ theme === 'daylight' ? '晨曦' : '影院' }}</span>
        </button>

        <a
          href="#deploy"
          class="cinema-gold-btn hidden items-center gap-1.5 rounded-full px-4 py-1.5 text-xs font-semibold sm:inline-flex"
        >
          立即部署
          <ArrowUpRight class="h-3.5 w-3.5" />
        </a>

        <button
          type="button"
          class="t-border t-subbox-alt t-ink inline-flex h-9 w-9 items-center justify-center rounded-full border transition lg:hidden"
          aria-label="切换导航菜单"
          @click="mobileOpen = !mobileOpen"
        >
          <X v-if="mobileOpen" class="h-4 w-4" />
          <Menu v-else class="h-4 w-4" />
        </button>
      </div>

      <!-- Bottom Scroll Progress Line -->
      <div class="pointer-events-none absolute inset-x-4 bottom-0 h-[2px] bg-transparent">
        <div
          class="h-full bg-gradient-to-r from-[#e6bf73] via-emerald-500 to-amber-500 transition-[width] duration-75"
          :style="{ width: `${scrollProgress}%` }"
        />
      </div>
    </div>

    <!-- Mobile Dropdown Panel -->
    <Transition
      enter-active-class="transition duration-200 ease-out"
      enter-from-class="opacity-0 -translate-y-2"
      enter-to-class="opacity-100 translate-y-0"
      leave-active-class="transition duration-150 ease-in"
      leave-from-class="opacity-100 translate-y-0"
      leave-to-class="opacity-0 -translate-y-2"
    >
      <div
        v-if="mobileOpen"
        class="glass-card mx-auto mt-2.5 max-w-7xl rounded-3xl p-4 shadow-2xl lg:hidden"
      >
        <nav aria-label="移动端主导航" class="grid grid-cols-2 gap-2">
          <a
            v-for="item in navLinks"
            :key="item.href"
            :href="item.href"
            class="t-subbox t-ink rounded-2xl border px-3.5 py-2.5 text-sm font-medium transition hover:border-emerald-600/35"
            @click="closeMobile"
          >
            {{ item.label }}
          </a>
        </nav>
        <div class="t-border mt-3 flex items-center gap-2 border-t pt-3">
          <button
            type="button"
            class="t-subbox t-ink inline-flex items-center justify-center gap-1.5 rounded-2xl border px-4 py-2.5 text-xs font-semibold"
            @click="toggleSound"
          >
            <Volume2 v-if="soundEnabled" class="h-4 w-4 text-emerald-500" />
            <VolumeX v-else class="h-4 w-4" />
            {{ soundEnabled ? '音效开' : '静音' }}
          </button>
          <a
            href="https://t.me/cloudautostrm"
            target="_blank"
            rel="noopener noreferrer"
            class="t-subbox t-ink inline-flex items-center justify-center gap-1.5 rounded-2xl border px-3.5 py-2.5 text-xs font-semibold"
            @click="closeMobile"
          >
            <Send class="h-4 w-4 text-sky-500" />
            交流群
          </a>
          <a
            href="#deploy"
            class="cinema-gold-btn flex flex-1 items-center justify-center gap-1.5 rounded-2xl py-2.5 text-sm font-semibold"
            @click="closeMobile"
          >
            立即生成 Compose 命令
          </a>
        </div>
      </div>
    </Transition>
  </header>
</template>
