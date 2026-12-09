<script setup lang="ts">
import { defineAsyncComponent, onMounted, onBeforeUnmount, ref } from 'vue'
import {
  Zap,
  BookOpen,
  Sparkles,
  ArrowRight,
  Layers,
  FolderSync,
  Cpu,
  ShieldCheck,
  Workflow,
  Search,
  FileCode2,
  Tv,
  Leaf,
  Coins,
  Gem,
  MousePointerClick,
  Send,
} from 'lucide-vue-next'
import Navbar from './components/Navbar.vue'
import type { VisualMode } from './components/HeroParticleCanvas.vue'
const HeroParticleCanvas = defineAsyncComponent(() => import('./components/HeroParticleCanvas.vue'))
import HeroInteractiveStage from './components/HeroInteractiveStage.vue'
import StrmXrayCompare from './components/StrmXrayCompare.vue'
import KineticCursor from './components/KineticCursor.vue'
import PipelineTelemetryArc from './components/PipelineTelemetryArc.vue'
import ScrollChapterRail from './components/ScrollChapterRail.vue'
import ShowcaseSection from './components/ShowcaseSection.vue'
import FeatureDeckSection from './components/FeatureDeckSection.vue'
import DriveMatrixSection from './components/DriveMatrixSection.vue'
import AiTelegramPluginSection from './components/AiTelegramPluginSection.vue'
import DeploymentSection from './components/DeploymentSection.vue'
import TutorialsSection from './components/TutorialsSection.vue'
import WikiDocsSection from './components/WikiDocsSection.vue'
import ChangelogSection from './components/ChangelogSection.vue'
import { useSiteExperience } from './composables/useSiteExperience'
import {
  HERO_HIGHLIGHTS,
  PIPELINE_STEPS,
  BENTO_FEATURES,
} from './data/siteData'

const { theme, playTick } = useSiteExperience()

const bentoIcons = [Search, FolderSync, Zap, Workflow, ShieldCheck, Cpu]
const pipelineIcons = [Search, Sparkles, FolderSync, FileCode2, Tv]

const visualMode = ref<VisualMode>('moss')
const cursorEnabled = ref(true)
const heroScroll = ref(0)
const activeRatio = ref(0)
const show3DCanvas = ref(false)

const visualModes: Array<{ id: VisualMode; label: string; tag: string; icon: typeof Leaf }> = [
  { id: 'moss', label: '自然生苔', tag: 'GEO // MOSS', icon: Leaf },
  { id: 'gold', label: '秋金蕨苔', tag: 'GEO // AMBER', icon: Coins },
  { id: 'crystal', label: '晨露双色', tag: 'GEO // DEW', icon: Gem },
]

const accentMap: Record<string, { badge: string; glow: string; icon: string }> = {
  violet: {
    badge: 'border-emerald-500/30 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300',
    glow: 'from-emerald-500/12 via-transparent to-transparent',
    icon: 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300 border-emerald-500/25',
  },
  cyan: {
    badge: 'border-teal-500/30 bg-teal-500/12 text-teal-700 dark:text-teal-300',
    glow: 'from-teal-500/12 via-transparent to-transparent',
    icon: 'bg-teal-500/12 text-teal-700 dark:text-teal-300 border-teal-500/25',
  },
  gold: {
    badge: 'border-amber-500/30 bg-amber-500/12 text-amber-700 dark:text-[#f3d999]',
    glow: 'from-amber-500/14 via-transparent to-transparent',
    icon: 'bg-amber-500/12 text-amber-700 dark:text-[#f3d999] border-amber-500/25',
  },
  emerald: {
    badge: 'border-green-500/30 bg-green-500/12 text-green-700 dark:text-green-300',
    glow: 'from-green-500/12 via-transparent to-transparent',
    icon: 'bg-green-500/12 text-green-700 dark:text-green-300 border-green-500/25',
  },
  blue: {
    badge: 'border-sky-500/30 bg-sky-500/12 text-sky-700 dark:text-sky-300',
    glow: 'from-sky-500/12 via-transparent to-transparent',
    icon: 'bg-sky-500/12 text-sky-700 dark:text-sky-300 border-sky-500/25',
  },
  rose: {
    badge: 'border-slate-500/30 bg-slate-500/12 text-slate-700 dark:text-stone-300',
    glow: 'from-slate-400/12 via-transparent to-transparent',
    icon: 'bg-slate-500/12 text-slate-700 dark:text-stone-200 border-slate-500/25',
  },
}

function onHeroScroll() {
  const vh = window.innerHeight || 900
  heroScroll.value = Math.min(1, Math.max(0, (window.scrollY || 0) / vh))
}

function onBurst(payload: { activeRatio: number }) {
  activeRatio.value = payload.activeRatio
}

let sweepPending: (() => void) | null = null

onMounted(() => {
  const els = Array.from(document.querySelectorAll('.reveal-up'))
  const sweepReveal = () => {
    const vh = (window.innerHeight || 900) + 450
    for (const el of els) {
      if (!el.classList.contains('is-visible') && el.getBoundingClientRect().top <= vh) {
        el.classList.add('is-visible')
      }
    }
  }
  sweepPending = sweepReveal

  const io = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-visible')
          io.unobserve(entry.target)
        }
      }
    },
    { threshold: 0, rootMargin: '450px 0px 450px 0px' },
  )
  els.forEach((el) => io.observe(el))
  sweepReveal()

  window.addEventListener('scroll', onHeroScroll, { passive: true })
  window.addEventListener('scroll', sweepReveal, { passive: true })
  onHeroScroll()
  // Paint Hero UI cleanly first (<0.3s), then asynchronously mount the Three.js scene
  window.requestAnimationFrame(() => {
    window.setTimeout(() => {
      show3DCanvas.value = true
    }, 60)
  })
})

onBeforeUnmount(() => {
  window.removeEventListener('scroll', onHeroScroll)
  if (sweepPending) window.removeEventListener('scroll', sweepPending)
})
</script>

<template>
  <div id="top" class="t-ink relative min-h-screen overflow-x-hidden bg-transparent">
    <!-- Fixed Full-Screen Three.js PBR Sculpture (Async-loaded after first paint) -->
    <HeroParticleCanvas v-if="show3DCanvas" :visual-mode="visualMode" @burst="onBurst" />

    <!-- Fixed Blueprint Dot Grid + Subtle Studio Mist Halo (desktop only for 120Hz mobile scroll) -->
    <div class="studio-dot-grid pointer-events-none fixed inset-0 z-[1] opacity-35" aria-hidden="true" />
    <div
      class="pointer-events-none fixed top-1/2 -right-32 z-[1] hidden h-[540px] w-[540px] rounded-full blur-[140px] md:block"
      :class="theme === 'cinema' ? 'bg-emerald-500/8' : 'bg-emerald-600/6'"
      :style="{ opacity: Math.min(1, heroScroll * 0.95) }"
      aria-hidden="true"
    />
    <div
      class="pointer-events-none fixed -bottom-32 left-10 z-[1] hidden h-[520px] w-[520px] rounded-full blur-[140px] md:block"
      :class="theme === 'cinema' ? 'bg-[#e6bf73]/9' : 'bg-amber-600/5'"
      :style="{ opacity: Math.min(1, heroScroll * 0.95) }"
      aria-hidden="true"
    />

    <!-- Crisp Theme-Aware Reticle Cursor -->
    <KineticCursor :enabled="cursorEnabled" />
    <Navbar />
    <ScrollChapterRail />

    <main class="relative z-10">
      <!-- ================= 100VH EDITORIAL + PHOTOREAL MOSSY TREE HERO ================= -->
      <section class="relative flex min-h-screen flex-col justify-between px-4 pt-22 pb-20 sm:px-6 sm:pb-6 lg:px-8 lg:pt-28">
        <div class="hero-grid-bg pointer-events-none absolute inset-0 opacity-60" />
        <div
          class="pointer-events-none absolute inset-0"
          :style="{
            background:
              theme === 'cinema'
                ? 'radial-gradient(ellipse 56% 36% at 50% 30%, rgba(9, 9, 11, 0.84) 0%, rgba(9, 9, 11, 0.35) 58%, transparent 100%)'
                : 'radial-gradient(ellipse 56% 36% at 50% 30%, rgba(236, 239, 242, 0.86) 0%, rgba(236, 239, 242, 0.38) 56%, transparent 100%)',
          }"
        />

        <!-- Upper Editorial Lockup (Uncluttered Breathing Space) -->
        <div
          class="relative mx-auto mt-14 flex w-full max-w-4xl flex-col items-center text-center transition-transform duration-150 ease-out sm:mt-20"
          :style="{
            transform: `translate3d(0, ${-heroScroll * 24}px, 0)`,
            opacity: Math.max(0.2, 1 - heroScroll * 1.05),
          }"
        >
          <h1 class="editorial-serif t-ink text-[2.05rem] leading-[1.12] font-bold tracking-tight sm:text-5xl lg:text-[4.65rem] lg:leading-[1.06]">
            把片子留在网盘，<br />
            <span class="apple-gradient-text">在家里直接点开就看。</span>
          </h1>

          <p class="t-body mx-auto mt-5 max-w-2xl text-sm leading-relaxed sm:text-base lg:text-[17px]">
            不用买几十 TB 硬盘下回本地。贴个分享链接、或者丢进 TG 群和监控目录，
            <strong class="t-ink font-semibold">cloudautostrm</strong> 会自己转存、按 TMDB 改好片名、在本地生成几十字节的
            <strong class="t-accent-text font-semibold">.strm</strong>，直接刷进 Emby 就能播。
          </p>

          <!-- High-Contrast CTAs -->
          <div class="mt-6 flex flex-wrap items-center justify-center gap-3">
            <a
              href="#deploy"
              data-cursor="DEPLOY NOW"
              class="cinema-gold-btn inline-flex items-center gap-2 rounded-full px-6 py-3 text-sm font-semibold"
            >
              <Zap class="h-4 w-4" />
              3 分钟跑起来
            </a>
            <a
              href="#wiki"
              data-cursor="DETAILED WIKI"
              class="t-subbox-alt t-ink t-border inline-flex items-center gap-2 rounded-full border px-6 py-3 text-sm font-semibold shadow-xs backdrop-blur-md transition hover:border-emerald-600/45"
            >
              <BookOpen class="t-accent-text h-4 w-4" />
              详细功能 Wiki
            </a>
            <a
              href="#deck"
              data-cursor="CARD STACK"
              class="t-subbox t-body t-border inline-flex items-center gap-2 rounded-full border px-5 py-3 text-sm font-medium backdrop-blur-md transition hover:t-ink"
            >
              <Layers class="h-4 w-4 text-amber-600 dark:text-[#e6bf73]" />
              堆叠精读 · 10 盘
            </a>
            <a
              href="https://t.me/cloudautostrm"
              target="_blank"
              rel="noopener noreferrer"
              data-cursor="TG GROUP"
              class="t-subbox t-ink t-border inline-flex items-center gap-2 rounded-full border px-5 py-3 text-sm font-medium backdrop-blur-md transition hover:border-sky-500/45"
            >
              <Send class="h-4 w-4 text-sky-500" />
              Telegram 交流群
            </a>
          </div>

          <a
            href="#live-simulator"
            data-cursor="SCROLL"
            class="t-muted mt-6 inline-flex flex-col items-center gap-1.5 text-[11px] font-medium transition hover:t-ink"
          >
            <span class="t-border inline-flex h-7 w-[1px] border-l" />
            <span class="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-bounce" />
          </a>
        </div>

        <!-- Minimal Compact Bottom Control Dock (Clears Safari bottom pill on mobile) -->
        <div class="relative mx-auto flex w-full max-w-5xl items-center justify-center pt-10 sm:pt-40">
          <div class="t-subbox-alt t-border inline-flex flex-wrap items-center justify-center gap-1.5 rounded-full border px-2 py-1 shadow-sm backdrop-blur-md">
            <span class="t-muted hidden items-center gap-1.5 px-2 text-[11px] font-medium md:inline-flex">
              <span class="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse" />
              轻拂树皮生苔 · 点击散播孢子
              <span class="t-accent-text font-mono text-[10px]">({{ activeRatio }}%)</span>
            </span>
            <span class="t-border hidden h-3.5 w-[1px] border-l md:inline-block" />
            <button
              v-for="m in visualModes"
              :key="m.id"
              type="button"
              :data-cursor="m.tag"
              class="inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-[11px] font-semibold transition"
              :class="
                visualMode === m.id
                  ? 'cinema-gold-btn'
                  : 't-muted hover:t-ink'
              "
              @click="visualMode = m.id; playTick(660)"
            >
              <component :is="m.icon" class="h-3 w-3" />
              {{ m.label }}
            </button>
            <span class="t-border hidden h-3.5 w-[1px] border-l sm:inline-block" />
            <button
              type="button"
              data-cursor="TOGGLE RETICLE"
              class="hidden items-center gap-1 rounded-full px-2.5 py-1 text-[11px] font-semibold transition sm:inline-flex"
              :class="cursorEnabled ? 't-accent-text hover:bg-emerald-500/10' : 't-muted hover:t-ink'"
              @click="cursorEnabled = !cursorEnabled"
            >
              <MousePointerClick class="h-3 w-3" />
              {{ cursorEnabled ? '准星' : '标准' }}
            </button>
          </div>
        </div>
      </section>

      <!-- ================= LIVE PIPELINE SIMULATOR, HIGHLIGHTS & SHOWCASE ================= -->
      <section id="live-simulator" class="relative scroll-mt-24 pt-14 pb-24">
        <div class="mx-auto mb-10 max-w-7xl px-4 sm:px-6 lg:px-8">
          <HeroInteractiveStage />
        </div>

        <div class="mx-auto mb-12 max-w-6xl px-4 sm:px-6 lg:px-8">
          <div class="grid gap-3 text-left sm:grid-cols-2 lg:grid-cols-4">
            <div
              v-for="item in HERO_HIGHLIGHTS"
              :key="item.title"
              class="glass-card glass-card-hover rounded-2xl p-4"
            >
              <div class="t-ink text-sm font-bold">{{ item.title }}</div>
              <p class="t-muted mt-1 text-xs leading-relaxed">{{ item.desc }}</p>
            </div>
          </div>
        </div>

        <ShowcaseSection />
      </section>

      <!-- ================= STACKED LIQUID GLASS CARD DECK ================= -->
      <FeatureDeckSection />

      <!-- ================= 5-STEP PIPELINE & STRM X-RAY SLIDER ================= -->
      <section id="pipeline" class="t-border theme-band-soft relative scroll-mt-20 border-t py-24 lg:py-28">
        <div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
          <div class="mx-auto max-w-3xl text-center">
            <div class="t-subbox-alt t-border t-body mb-4 inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-medium uppercase tracking-wider shadow-2xs">
              <span class="h-1.5 w-1.5 rounded-full bg-emerald-500" />
              WORKFLOW · 从拿到链接到电视点播
            </div>
            <h2 class="apple-display t-ink text-3xl sm:text-5xl">
              从一条分享链接到客厅大屏<br />
              <span class="apple-gradient-text">一共五步，全自动跑完</span>
            </h2>
          </div>

          <PipelineTelemetryArc />

          <div class="mt-8 grid gap-4 md:grid-cols-3 lg:grid-cols-5">
            <div
              v-for="(step, idx) in PIPELINE_STEPS"
              :key="step.step"
              class="reveal-up glass-card glass-card-hover flex flex-col justify-between rounded-2xl p-5"
            >
              <div>
                <div class="flex items-center justify-between">
                  <div class="t-badge-accent flex h-10 w-10 items-center justify-center rounded-xl border">
                    <component :is="pipelineIcons[idx]" class="h-5 w-5" />
                  </div>
                  <span class="t-muted font-mono text-2xl font-bold opacity-30">{{ step.step }}</span>
                </div>
                <div class="t-accent-text mt-4 text-[10px] font-bold uppercase tracking-widest">
                  {{ step.enTitle }}
                </div>
                <h3 class="t-ink mt-1 text-lg font-bold">{{ step.title }}</h3>
                <p class="t-muted mt-2 text-xs leading-relaxed">{{ step.desc }}</p>
              </div>
              <div class="t-border t-accent-text mt-4 border-t pt-3 text-[11px] font-semibold">
                {{ step.badge }}
              </div>
            </div>
          </div>

          <!-- Interactive STRM X-Ray Comparison Slider -->
          <StrmXrayCompare />
        </div>
      </section>

      <!-- ================= 10 DRIVES & /dl2/ MATRIX ================= -->
      <DriveMatrixSection />

      <!-- ================= CORE CAPABILITIES BENTO ================= -->
      <section id="features" class="relative scroll-mt-20 py-24 lg:py-32">
        <div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
          <div class="mx-auto max-w-3xl text-center">
            <div class="t-subbox-alt t-border t-body mb-4 inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-medium uppercase tracking-wider shadow-2xs">
              <span class="h-1.5 w-1.5 rounded-full bg-emerald-500" />
              FEATURES · 日常用得上的功能
            </div>
            <h2 class="apple-display t-ink text-3xl sm:text-5xl">
              不只是一个转存脚本<br />
              <span class="apple-gradient-text">入库、播放、排障都在一个容器里</span>
            </h2>
          </div>

          <div class="mt-12 grid gap-5 md:grid-cols-2 lg:grid-cols-3">
            <div
              v-for="(feat, idx) in BENTO_FEATURES"
              :key="feat.title"
              class="reveal-up glass-card glass-card-hover relative flex flex-col justify-between overflow-hidden rounded-3xl p-6"
            >
              <div
                class="pointer-events-none absolute inset-x-0 top-0 h-32 bg-gradient-to-b opacity-85"
                :class="accentMap[feat.accent].glow"
              />

              <div class="relative">
                <div class="flex items-center justify-between gap-2">
                  <div
                    class="flex h-10 w-10 items-center justify-center rounded-xl border"
                    :class="accentMap[feat.accent].icon"
                  >
                    <component :is="bentoIcons[idx]" class="h-5 w-5" />
                  </div>
                  <span
                    class="rounded-full border px-3 py-1 text-[11px] font-semibold"
                    :class="accentMap[feat.accent].badge"
                  >
                    {{ feat.category }}
                  </span>
                </div>

                <h3 class="t-ink mt-5 text-lg font-bold tracking-tight">
                  {{ feat.title }}
                </h3>
                <p class="t-muted mt-2.5 text-sm leading-relaxed">
                  {{ feat.desc }}
                </p>
              </div>

              <div class="t-border relative mt-6 flex flex-wrap gap-1.5 border-t pt-4">
                <span
                  v-for="tag in feat.tags"
                  :key="tag"
                  class="t-subbox t-border t-body rounded-full border px-2.5 py-1 text-[11px] font-medium"
                >
                  {{ tag }}
                </span>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- ================= AI AGENT, TELEGRAM, PLUGINS ================= -->
      <AiTelegramPluginSection />

      <!-- ================= QUICK DEPLOYMENT ================= -->
      <DeploymentSection />

      <!-- ================= NEW USER TUTORIALS & PLAYBOOKS ================= -->
      <TutorialsSection />

      <!-- ================= FULL DETAILED WIKI DOCUMENTATION ================= -->
      <WikiDocsSection />

      <!-- ================= RELEASE TIMELINE & ENV REFERENCE ================= -->
      <ChangelogSection />

      <!-- ================= PRE-FOOTER CTA BANNER ================= -->
      <section class="py-20 lg:py-28">
        <div class="mx-auto max-w-6xl px-4 sm:px-6 lg:px-8">
          <div class="glass-card relative overflow-hidden rounded-[2rem] px-6 py-16 text-center sm:px-12 lg:py-20">
            <div class="pointer-events-none absolute -top-24 left-1/2 h-80 w-[560px] -translate-x-1/2 rounded-full bg-gradient-to-r from-emerald-500/14 via-teal-400/10 to-amber-500/14 blur-[90px]" />
            <div class="relative mx-auto max-w-2xl">
              <div class="t-badge-accent inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-semibold">
                Docker / Compose 单容器起服务
              </div>
              <h2 class="apple-display t-ink mt-5 text-3xl sm:text-5xl">
                现在就试试 <span class="apple-gold-text">cloudautostrm</span>
              </h2>
              <p class="t-body mt-4 text-sm leading-relaxed sm:text-base">
                拉个镜像几分钟就能跑起来，照着教程绑好网盘和 Emby，以后追剧基本不用再手动折腾。
              </p>
              <div class="mt-8 flex flex-wrap items-center justify-center gap-3">
                <a
                  href="#deploy"
                  class="cinema-gold-btn inline-flex items-center gap-2 rounded-full px-6 py-3 text-sm font-semibold"
                >
                  看部署命令
                  <ArrowRight class="h-4 w-4" />
                </a>
                <a
                  href="#tutorials"
                  class="t-subbox-alt t-ink t-border inline-flex items-center gap-2 rounded-full border px-6 py-3 text-sm font-semibold shadow-xs transition hover:border-emerald-600/40"
                >
                  看新手上手教程
                </a>
              </div>
            </div>
          </div>
        </div>
      </section>
    </main>

    <!-- ================= FOOTER ================= -->
    <footer class="t-footer relative z-10 border-t pt-16 pb-12 backdrop-blur-xl">
      <div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
        <div class="grid gap-10 md:grid-cols-12">
          <div class="md:col-span-5">
            <div class="flex items-center gap-3">
              <img src="/logo.png" alt="cloudautostrm" class="t-border h-9 w-9 rounded-xl border shadow-xs" />
              <div>
                <div class="t-ink text-base font-bold">cloudautostrm</div>
                <div class="t-muted text-xs font-medium">v2.60.2 · 网盘自动追剧、整理与 302 播放</div>
              </div>
            </div>
            <p class="t-muted mt-4 max-w-md text-xs leading-relaxed">
              基于 FastAPI + Vue 3 独立重构自研的开源个人媒体库系统（仅历史起点源自 OzoO0/cloud-auto-save-x 的 AGPL-3.0 归档前基线，现核心播放引擎、全 10 盘协议调度底座与前端 UI 已历 177+ 版本彻底重写脱离上游）。仅供个人学习与家庭影音整理使用，请遵守各网盘服务条款。
            </p>
            <div class="mt-4 flex flex-wrap items-center gap-2.5 text-xs">
              <a
                href="https://t.me/cloudautostrm"
                target="_blank"
                rel="noopener noreferrer"
                class="t-subbox-alt t-border t-ink inline-flex items-center gap-1.5 rounded-full border px-3.5 py-1.5 font-medium transition hover:border-sky-500/45"
              >
                <Send class="h-3.5 w-3.5 text-sky-500" />
                官方交流群：t.me/cloudautostrm
              </a>
              <a
                href="https://github.com/hufangchao123/cloudautostrm"
                target="_blank"
                rel="noopener noreferrer"
                class="t-subbox-alt t-border t-body inline-flex items-center gap-1.5 rounded-full border px-3.5 py-1.5 font-medium transition hover:t-ink"
              >
                GitHub 源码仓 ↗
              </a>
            </div>
          </div>

          <div class="grid grid-cols-2 gap-8 sm:grid-cols-3 md:col-span-7">
            <div>
              <div class="t-ink text-xs font-bold uppercase tracking-wider">功能导览</div>
              <ul class="t-muted mt-3 space-y-2 text-xs">
                <li><a href="#showcase" class="transition hover:t-accent-text">界面长什么样</a></li>
                <li><a href="#deck" class="transition hover:t-accent-text">堆叠换卡精读</a></li>
                <li><a href="#pipeline" class="transition hover:t-accent-text">五步跑通流程</a></li>
                <li><a href="#drives" class="transition hover:t-accent-text">10 家网盘支持表</a></li>
                <li><a href="#ai-agent" class="transition hover:t-accent-text">Vibe AI 与插件</a></li>
              </ul>
            </div>

            <div>
              <div class="t-ink text-xs font-bold uppercase tracking-wider">部署与百科</div>
              <ul class="t-muted mt-3 space-y-2 text-xs">
                <li><a href="#deploy" class="transition hover:t-accent-text">Docker Compose 部署</a></li>
                <li><a href="#deploy" class="transition hover:t-accent-text">MySQL 8.0 版配置</a></li>
                <li><a href="#tutorials" class="transition hover:t-accent-text">新手五步上手</a></li>
                <li><a href="#wiki" class="transition hover:t-accent-text">详细功能指南 Wiki</a></li>
                <li><a href="#tutorials" class="transition hover:t-accent-text">避坑 FAQ &amp; 排查</a></li>
                <li>
                  <a
                    href="https://t.me/cloudautostrm"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="transition hover:text-sky-500"
                  >
                    Telegram 官方交流群 ↗
                  </a>
                </li>
              </ul>
            </div>

            <div>
              <div class="t-ink text-xs font-bold uppercase tracking-wider">技术底子</div>
              <ul class="t-muted mt-3 space-y-2 text-xs">
                <li>FastAPI + Uvicorn + Nginx</li>
                <li>SQLite / MySQL 8.0 双库</li>
                <li>自研 /dl2/ &amp; Native CAS</li>
                <li>12 表 Fernet 凭据加密</li>
                <li>OpenAPI 511 条接口</li>
              </ul>
            </div>
          </div>
        </div>

        <div class="t-border t-muted mt-12 flex flex-col items-center justify-between gap-4 border-t pt-8 text-xs sm:flex-row">
          <div>© 2026 cloudautostrm · AGPL-3.0 开源 · 仅供个人学习研究与家庭影音整理</div>
          <div class="t-body font-mono text-[11px] font-medium">Liquid Glass × Vibe Docs · v2.60.2</div>
        </div>
      </div>
    </footer>
  </div>
</template>
