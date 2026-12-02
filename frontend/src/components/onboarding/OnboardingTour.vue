<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount, watch, nextTick, type Component } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import {
  Rocket,
  Home,
  Search,
  Clapperboard,
  FolderCog,
  Globe,
  Workflow,
  HardDrive,
  Settings,
  KeyRound,
  PartyPopper,
  ChevronLeft,
  ChevronRight,
  X,
  ArrowRight,
  Check,
  Sparkles,
} from 'lucide-vue-next'

import { useOnboarding } from '@/composables/useOnboarding'

const router = useRouter()
const route = useRoute()
const { isOpen, stepIndex, maybeAutoStart, next, prev, skip } = useOnboarding()

type TourStep = {
  key: string
  icon: Component
  badge: string
  title: string
  desc: string
  bullets?: string[]
  /** data-tour anchor of the real UI element to spotlight. */
  target?: string
  /** parent sidebar group id to auto-expand before spotlighting a sub-item. */
  navGroup?: string
  /** route to open when clicking "前往该页面". */
  to?: string
  /** route to open automatically when the step becomes active. */
  autoNavigate?: string
  tip?: string
}

// 100% 对齐当前悬浮影院顶栏界面结构：顶部悬浮 6 大分组胶囊导航 + 全局影视搜索 + 瑞士暖石白 / 影院暗房双主题
const steps: TourStep[] = [
  {
    key: 'welcome',
    icon: Rocket,
    badge: '概览',
    title: '欢迎使用 cloudautostrm',
    desc: '全新悬浮影院顶栏 + 瑞士暖石白 / 暗房香槟金一体化媒体中心：顶部收拢 6 大功能分组，释放全宽海报墙与数据画布。',
    bullets: [
      '追剧转存 + 多网盘同步 + AI 兜底监控整理',
      '全自动 STRM（支持全量/增量同步与扁平目录）+ 独立 NFO 刮削 + 302 播放遥测',
      '可视化 9 大模块工作流编排、运行日志中心与细粒度 RBAC 权限管理',
    ],
  },
  {
    key: 'home',
    icon: Home,
    badge: '首页',
    title: '首页大盘与海报墙',
    desc: '展示热门推荐影院海报墙、运行大盘 KPI、最近转存动态、网盘存储容量与追剧播出日历，悬停海报即可一键加入追剧。',
    target: 'nav-home',
    to: '/',
  },
  {
    key: 'global-search',
    icon: Search,
    badge: '快捷搜索',
    title: '全局影视搜索 (/) 与功能直达 (Ctrl+K)',
    desc: '按 / 键快速搜索 TMDB 影视并建追剧任务；按 Ctrl+K（或点顶栏 ⌘K）随时检索并秒跳任意功能页、Tab 或设置项。',
    target: 'global-search',
    to: '/discover',
    tip: '右上角还可一键切换浅色 / 暗房主题，说明文档与使用引导均收纳在右上角用户菜单中。',
  },
  {
    key: 'drama-tasks',
    icon: Clapperboard,
    badge: '追剧分组',
    title: '追剧：任务 · 发现 · 订阅 · TG',
    desc: '在顶部「追剧」下拉菜单下管理追剧任务、豆瓣/TMDB 影视发现、订阅中心（豆瓣 / 关键词 / RSS / MoviePilot / 求片审批）与 Telegram 频道监控，支持一键「执行全部」与实时流式日志。',
    target: 'nav-tasks',
    navGroup: 'group-drama',
    to: '/tasks',
  },
  {
    key: 'monitor-organize',
    icon: FolderCog,
    badge: '整理分组',
    title: '整理：监控整理 · 媒体库与刮削 · 工作流',
    desc: '在「整理」分组下管理监控整理（含指定文件夹三开关重整与存量综艺重编）、「媒体库与刮削」（NFO 刮削 + 库健康周报 + Emby 目标合一）以及可视化工作流。',
    target: 'nav-monitor-organize',
    navGroup: 'group-organize',
    to: '/tasks/monitor-organize',
    tip: '整理 apply 完成后，后处理链会自动刷新定向 lsdir 缓存并即时生成 .strm。',
  },
  {
    key: 'dl302',
    icon: Globe,
    badge: '播放与 302',
    title: '播放与 302：直链代理 · STRM · 播放统计',
    desc: '一级菜单「播放与 302」直达内置 dl302 反代/CAS/STRM（支持含账号目录或扁平 /strm/电影/... 布局），并集中查看播放统计、会话日志与播放质量。',
    target: 'nav-dl302',
    to: '/dl302',
  },
  {
    key: 'workflows',
    icon: Workflow,
    badge: '整理分组',
    title: '整理：可视化工作流',
    desc: '在「整理 → 工作流」里零 JSON 串联「追剧 → 监控整理 → STRM → NFO 刮削 → 刷库 → 通知」全链路，支持定时、追剧钩子与 Webhook 触发。AI 助手可随时从顶栏右侧 🤖 按钮呼出。',
    target: 'nav-workflows',
    navGroup: 'group-organize',
    to: '/workflows',
  },
  {
    key: 'drives',
    icon: HardDrive,
    badge: '网盘分组',
    title: '网盘：账号管理 · 跨盘/本地同步',
    desc: '在「网盘」分组下添加 115 / 夸克 / UC / 阿里云盘 / 天翼 / 移动 / 迅雷等账号（支持抽屉扫码与播放权重）以及配置跨盘/本地同步任务。',
    target: 'nav-drives',
    navGroup: 'group-drives',
    to: '/drives',
    tip: '夸克 / UC 的 TV 扫码模式不支持容量查询与 302，如需完整能力请在编辑抽屉粘贴网页 Cookie。',
  },
  {
    key: 'settings',
    icon: Settings,
    badge: '系统分组',
    title: '系统：运维与日志 · 用户 · 系统设置',
    desc: '「运维与日志」统一汇集运行日志、调度日历、配额、探针、备份与审计日志；「系统设置」按 4 大分组组织并支持顶部实时搜索过滤。',
    target: 'nav-settings',
    navGroup: 'group-system',
    to: '/settings',
  },
  {
    key: 'tmdb',
    icon: KeyRound,
    badge: '推荐配置',
    title: '第一步：填写 TMDB API Key',
    desc: '已为你打开「设置 → TMDB 设置」。影视发现、追剧进度与整理刮削均依赖 TMDB，请在高亮输入框填入 API Key 并保存。',
    target: 'tmdb-api-key',
    autoNavigate: '/settings?section=tmdb',
    to: '/settings?section=tmdb',
    tip: '如遇冷门片名或综艺，还可在「设置 → AI 识别配置」里启用 AI 兜底识别。',
  },
  {
    key: 'done',
    icon: PartyPopper,
    badge: '完成',
    title: '准备就绪，开始使用',
    desc: '三步快速跑通完整媒体自动化链路：',
    bullets: [
      '① 系统 → 设置 → TMDB 设置：填入 API Key（可选配 AI 兜底）',
      '② 系统 → 网盘账号：添加账号并配置缓存/STRM 扫描路径',
      '③ 追剧 / 整理 / 播放与 302：开启追更、监控整理与 STRM 生成（AI 助手在顶栏右侧 🤖 随时呼出）',
    ],
  },
]

const total = steps.length
const current = computed(() => steps[stepIndex.value] ?? steps[0])
const isFirst = computed(() => stepIndex.value === 0)
const isLast = computed(() => stepIndex.value === total - 1)

// --- Spotlight geometry ---
const PAD = 6
const GAP = 16
const tooltipEl = ref<HTMLElement | null>(null)
const currentRect = ref<DOMRect | null>(null)
const panelStyles = ref<Record<string, string>[]>([{ top: '0px', left: '0px', width: '100%', height: '100%' }])
const ringStyle = ref<Record<string, string> | null>(null)
const tooltipStyle = ref<Record<string, string>>({ top: '50%', left: '50%' })

function clamp(v: number, min: number, max: number) {
  return Math.min(Math.max(v, min), max)
}

function getTargetEl(): HTMLElement | null {
  const key = steps[stepIndex.value]?.target
  if (!key) return null
  const nodes = Array.from(document.querySelectorAll<HTMLElement>(`[data-tour="${key}"]`))
  return (
    nodes.find((el) => {
      const r = el.getBoundingClientRect()
      return r.width > 0 && r.height > 0
    }) || null
  )
}

function setCentered() {
  currentRect.value = null
  panelStyles.value = [{ top: '0px', left: '0px', width: '100%', height: '100%' }]
  ringStyle.value = null
  nextTick(() => positionTooltip(null))
}

function buildSpotlight(r: DOMRect) {
  const vw = window.innerWidth
  const vh = window.innerHeight
  const t = Math.max(0, r.top - PAD)
  const b = Math.min(vh, r.bottom + PAD)
  const l = Math.max(0, r.left - PAD)
  const rr = Math.min(vw, r.right + PAD)
  panelStyles.value = [
    { top: '0px', left: '0px', width: '100%', height: `${t}px` },
    { top: `${b}px`, left: '0px', width: '100%', height: `${Math.max(0, vh - b)}px` },
    { top: `${t}px`, left: '0px', width: `${l}px`, height: `${Math.max(0, b - t)}px` },
    { top: `${t}px`, left: `${rr}px`, width: `${Math.max(0, vw - rr)}px`, height: `${Math.max(0, b - t)}px` },
  ]
  ringStyle.value = {
    top: `${t}px`,
    left: `${l}px`,
    width: `${Math.max(0, rr - l)}px`,
    height: `${Math.max(0, b - t)}px`,
  }
  currentRect.value = r
}

function positionTooltip(r: DOMRect | null) {
  const el = tooltipEl.value
  if (!el) return
  const tw = el.offsetWidth
  const th = el.offsetHeight
  const vw = window.innerWidth
  const vh = window.innerHeight

  if (!r) {
    tooltipStyle.value = { top: `${Math.max(12, (vh - th) / 2)}px`, left: `${Math.max(12, (vw - tw) / 2)}px` }
    return
  }

  let top: number
  let left: number
  const spaceRight = vw - r.right
  const spaceLeft = r.left
  const spaceBottom = vh - r.bottom

  if (spaceRight >= tw + GAP + 8) {
    left = r.right + GAP
    top = clamp(r.top, 12, vh - th - 12)
  } else if (spaceLeft >= tw + GAP + 8) {
    left = r.left - GAP - tw
    top = clamp(r.top, 12, vh - th - 12)
  } else if (spaceBottom >= th + GAP + 8) {
    top = r.bottom + GAP
    left = clamp(r.left + r.width / 2 - tw / 2, 12, vw - tw - 12)
  } else {
    top = r.top - GAP - th
    left = clamp(r.left + r.width / 2 - tw / 2, 12, vw - tw - 12)
  }

  tooltipStyle.value = { top: `${Math.max(12, top)}px`, left: `${Math.max(12, left)}px` }
}

function applyLayout(el: HTMLElement | null) {
  if (!el) {
    setCentered()
    return
  }
  el.scrollIntoView({ block: 'nearest', inline: 'center' })
  requestAnimationFrame(() => {
    const r = el.getBoundingClientRect()
    buildSpotlight(r)
    nextTick(() => positionTooltip(r))
  })
}

let retryTimer: ReturnType<typeof setTimeout> | null = null

function updateLayout(attempt = 0) {
  if (retryTimer) {
    clearTimeout(retryTimer)
    retryTimer = null
  }
  if (!isOpen.value) return
  const step = steps[stepIndex.value]
  const el = getTargetEl()
  if (step?.target && !el && attempt < 25) {
    retryTimer = setTimeout(() => updateLayout(attempt + 1), 100)
    return
  }
  applyLayout(el)
}

function handleNext() {
  next(total)
}

function handleGoToPage() {
  const to = current.value.to
  if (to) router.push(to)
  nextTick(() => updateLayout(0))
}

function onKeydown(e: KeyboardEvent) {
  if (!isOpen.value) return
  if (e.key === 'Escape') skip()
  else if (e.key === 'ArrowRight') handleNext()
  else if (e.key === 'ArrowLeft') prev()
}

function onViewportChange() {
  if (isOpen.value) updateLayout(0)
}

async function tryAutoStart() {
  let userId: number | null = null
  try {
    const { useAuthStore } = await import('@/stores/auth')
    const authStore = useAuthStore()
    userId = authStore.user?.id ?? null
  } catch {
    // auth store not ready
  }
  maybeAutoStart(userId)
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  window.addEventListener('resize', onViewportChange)
  window.addEventListener('scroll', onViewportChange, true)
  tryAutoStart()
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  window.removeEventListener('resize', onViewportChange)
  window.removeEventListener('scroll', onViewportChange, true)
  if (retryTimer) clearTimeout(retryTimer)
  if (typeof document !== 'undefined') document.body.style.overflow = ''
})

// Expand sidebar group & auto-navigate before computing spotlight so collapsed sub-menus are always visible.
watch([isOpen, stepIndex], ([open]) => {
  if (typeof document !== 'undefined') document.body.style.overflow = open ? 'hidden' : ''
  if (!open) return
  const step = steps[stepIndex.value]
  if (step?.navGroup) {
    window.dispatchEvent(new CustomEvent('casx:expand-nav-group', { detail: { groupId: step.navGroup } }))
  }
  if (step?.autoNavigate && route.fullPath !== step.autoNavigate) {
    router.push(step.autoNavigate)
  }
  nextTick(() => requestAnimationFrame(() => updateLayout(0)))
})
</script>

<template>
  <Teleport to="body">
    <Transition name="onboarding-fade">
      <div v-if="isOpen" class="pointer-events-none fixed inset-0 z-[100]" role="dialog" aria-modal="true">
        <!-- Dark backdrop panels around the highlighted target -->
        <div
          v-for="(p, i) in panelStyles"
          :key="i"
          class="pointer-events-auto fixed bg-black/65 backdrop-blur-[1px]"
          :style="{ ...p, transition: 'all .22s ease' }"
          @click="skip"
        />

        <!-- Luminous MoviePilot spotlight ring -->
        <div
          v-if="ringStyle"
          class="pointer-events-none fixed rounded-xl"
          :style="{
            ...ringStyle,
            transition: 'all .22s ease',
            border: '2px solid hsl(var(--primary))',
            boxShadow: '0 0 0 4px hsl(var(--primary) / 0.28), 0 0 24px hsl(var(--primary) / 0.45)',
          }"
        />

        <!-- Glass tooltip card -->
        <div
          ref="tooltipEl"
          class="modal-surface pointer-events-auto fixed z-[102] w-[min(368px,calc(100vw-24px))] overflow-hidden"
          style="transition: top .22s ease, left .22s ease"
          :style="tooltipStyle"
        >
          <!-- Top accent gradient bar -->
          <div class="h-1 w-full bg-gradient-to-r from-[hsl(var(--primary))] via-[hsl(var(--cinema-gold))] to-[hsl(var(--primary-end))]" />

          <!-- Close -->
          <button
            type="button"
            class="absolute right-3 top-3.5 z-10 rounded-xl p-1.5 text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            aria-label="关闭引导"
            @click="skip"
          >
            <X class="h-4 w-4" />
          </button>

          <!-- Body -->
          <div class="px-5 pt-5 pb-4">
            <div class="mb-3 flex items-center gap-3 pr-7">
              <div class="mp-icon-badge h-10 w-10 shrink-0">
                <component :is="current.icon" class="h-5 w-5" />
              </div>
              <div class="min-w-0">
                <span class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--primary)/0.14)] px-2 py-0.5 text-[10px] font-semibold text-[hsl(var(--primary))]">
                  <Sparkles class="h-2.5 w-2.5" />
                  {{ current.badge }}
                </span>
                <h2 class="mt-0.5 truncate text-[15px] font-bold tracking-tight text-[hsl(var(--foreground))]">
                  {{ current.title }}
                </h2>
              </div>
            </div>

            <p class="text-[13px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              {{ current.desc }}
            </p>

            <ul v-if="current.bullets?.length" class="mt-3 space-y-1.5">
              <li
                v-for="(b, i) in current.bullets"
                :key="i"
                class="flex items-start gap-2 text-xs leading-relaxed text-[hsl(var(--foreground))]"
              >
                <Check class="mt-0.5 h-3.5 w-3.5 flex-shrink-0 text-[hsl(var(--primary))]" />
                <span>{{ b }}</span>
              </li>
            </ul>

            <div
              v-if="current.tip"
              class="mt-3 rounded-xl border border-[hsl(var(--primary)/0.25)] bg-[hsl(var(--primary)/0.08)] px-3 py-2 text-xs leading-relaxed text-[hsl(var(--foreground)/0.85)]"
            >
              提示：{{ current.tip }}
            </div>

            <button
              v-if="current.to"
              type="button"
              class="mt-3 inline-flex items-center gap-1 text-xs font-semibold text-[hsl(var(--primary))] transition-opacity hover:opacity-80 cursor-pointer"
              @click="handleGoToPage"
            >
              前往该页面
              <ArrowRight class="h-3.5 w-3.5" />
            </button>
          </div>

          <!-- Footer -->
          <div class="flex items-center justify-between gap-3 border-t border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] px-5 py-3">
            <span class="text-xs font-medium tabular-nums text-[hsl(var(--muted-foreground))]">
              {{ stepIndex + 1 }} / {{ total }}
            </span>

            <div class="flex items-center gap-2">
              <button
                v-if="!isFirst"
                type="button"
                class="inline-flex items-center gap-1 rounded-xl px-2.5 py-1.5 text-xs font-medium text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="prev"
              >
                <ChevronLeft class="h-3.5 w-3.5" />
                上一步
              </button>
              <button
                v-else
                type="button"
                class="rounded-xl px-2.5 py-1.5 text-xs font-medium text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="skip"
              >
                跳过
              </button>

              <button
                type="button"
                class="mp-gradient-btn inline-flex items-center gap-1 rounded-xl px-4 py-1.5 text-xs font-semibold text-[hsl(var(--primary-foreground))] transition cursor-pointer"
                @click="handleNext"
              >
                {{ isLast ? '完成' : '下一步' }}
                <ChevronRight v-if="!isLast" class="h-3.5 w-3.5" />
                <Check v-else class="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.onboarding-fade-enter-active,
.onboarding-fade-leave-active {
  transition: opacity 0.2s ease;
}
.onboarding-fade-enter-from,
.onboarding-fade-leave-to {
  opacity: 0;
}
</style>
