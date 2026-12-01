<script setup lang="ts">
import { ref, computed } from 'vue'
import {
  ChevronLeft,
  ChevronRight,
  Layers,
  CheckCircle2,
  Terminal,
  Sparkles,
  Hand,
} from 'lucide-vue-next'
import { STACKED_DECK_CARDS, type DeckCardItem } from '../data/wikiData'
import { useSiteExperience } from '../composables/useSiteExperience'

const { playTick } = useSiteExperience()

const activeIndex = ref(0)
const glareX = ref(50)
const glareY = ref(25)
const touchStartX = ref<number | null>(null)

const total = STACKED_DECK_CARDS.length

const accentStyles: Record<
  DeckCardItem['accent'],
  { pill: string; bar: string; dot: string; code: string }
> = {
  emerald: {
    pill: 'border-emerald-500/35 bg-emerald-500/14 text-emerald-700 dark:text-emerald-300',
    bar: 'from-emerald-500/80 via-teal-400/70 to-emerald-600/80',
    dot: 'bg-emerald-500',
    code: 'text-emerald-300',
  },
  amber: {
    pill: 'border-amber-500/35 bg-amber-500/14 text-amber-800 dark:text-[#f3d999]',
    bar: 'from-amber-400/85 via-[#e6bf73]/80 to-orange-500/75',
    dot: 'bg-amber-500',
    code: 'text-[#f3d999]',
  },
  teal: {
    pill: 'border-teal-500/35 bg-teal-500/14 text-teal-700 dark:text-teal-300',
    bar: 'from-teal-400/85 via-emerald-400/75 to-cyan-500/75',
    dot: 'bg-teal-500',
    code: 'text-teal-300',
  },
  sky: {
    pill: 'border-sky-500/35 bg-sky-500/14 text-sky-700 dark:text-sky-300',
    bar: 'from-sky-400/85 via-cyan-400/75 to-emerald-400/75',
    dot: 'bg-sky-400',
    code: 'text-sky-300',
  },
}

const activeCard = computed(() => STACKED_DECK_CARDS[activeIndex.value])

function goTo(idx: number) {
  activeIndex.value = (idx + total) % total
  playTick(620)
}

function nextCard() {
  goTo(activeIndex.value + 1)
}

function prevCard() {
  goTo(activeIndex.value - 1)
}

function relOffset(idx: number): number {
  return (idx - activeIndex.value + total) % total
}

function cardStyle(idx: number): Record<string, string> {
  const offset = relOffset(idx)
  if (offset === 0) {
    return {
      transform: 'translate3d(0px, 0px, 0px) scale(1) rotate(0deg)',
      opacity: '1',
      zIndex: '40',
      pointerEvents: 'auto',
    }
  }
  if (offset === 1) {
    return {
      transform: 'translate3d(0px, 24px, -40px) scale(0.958) rotate(0.75deg)',
      opacity: '0.88',
      zIndex: '30',
      pointerEvents: 'auto',
    }
  }
  if (offset === 2) {
    return {
      transform: 'translate3d(0px, 46px, -80px) scale(0.916) rotate(-0.75deg)',
      opacity: '0.68',
      zIndex: '20',
      pointerEvents: 'auto',
    }
  }
  if (offset === total - 1) {
    return {
      transform: 'translate3d(-36px, -10px, 0px) scale(0.94) rotate(-2deg)',
      opacity: '0',
      zIndex: '10',
      pointerEvents: 'none',
    }
  }
  return {
    transform: 'translate3d(0px, 62px, -120px) scale(0.88)',
    opacity: '0',
    zIndex: '5',
    pointerEvents: 'none',
  }
}

function onCardMouseMove(e: MouseEvent) {
  const rect = (e.currentTarget as HTMLElement).getBoundingClientRect()
  if (!rect.width || !rect.height) return
  glareX.value = Math.round(((e.clientX - rect.left) / rect.width) * 100)
  glareY.value = Math.round(((e.clientY - rect.top) / rect.height) * 100)
}

function onTouchStart(e: TouchEvent) {
  if (e.touches.length > 0) {
    touchStartX.value = e.touches[0].clientX
  }
}

function onTouchEnd(e: TouchEvent) {
  if (touchStartX.value === null || e.changedTouches.length === 0) return
  const dx = e.changedTouches[0].clientX - touchStartX.value
  touchStartX.value = null
  if (Math.abs(dx) > 42) {
    if (dx < 0) nextCard()
    else prevCard()
  }
}
</script>

<template>
  <section id="deck" class="relative scroll-mt-24 overflow-x-clip py-20 lg:py-28">
    <div class="mx-auto max-w-6xl px-4 sm:px-6 lg:px-8">
      <!-- Header -->
      <div class="flex flex-col items-start justify-between gap-6 lg:flex-row lg:items-end">
        <div class="max-w-2xl">
          <div class="t-subbox-alt t-border t-body mb-3 inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-medium uppercase tracking-wider shadow-2xs">
            <Layers class="t-accent-text h-3.5 w-3.5" />
            LIQUID GLASS STACK · 堆叠换卡精读
          </div>
          <h2 class="apple-display t-ink text-3xl sm:text-5xl">
            六大核心引擎，<br />
            <span class="apple-gradient-text">像翻卡片一样一页页看透</span>
          </h2>
          <p class="t-muted mt-3 text-sm leading-relaxed sm:text-base">
            点击底层露出的玻璃卡边缘、左右滑动卡片，或按上方序号胶囊自由抽换；每张卡片拆解一个关键模块的真实工作原理。
          </p>
        </div>

        <!-- Deck Navigation Controls -->
        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="t-subbox-alt t-border t-ink inline-flex h-10 w-10 items-center justify-center rounded-full border transition hover:border-emerald-500/45"
            aria-label="上一张功能卡片"
            @click="prevCard"
          >
            <ChevronLeft class="h-4 w-4" />
          </button>
          <span class="t-subbox-alt t-border t-ink inline-flex h-10 items-center rounded-full border px-4 font-mono text-xs font-semibold">
            0{{ activeIndex + 1 }} / 0{{ total }}
          </span>
          <button
            type="button"
            class="cinema-gold-btn inline-flex h-10 items-center gap-1.5 rounded-full px-4 text-xs font-semibold"
            @click="nextCard"
          >
            <span>抽换下一张</span>
            <ChevronRight class="h-4 w-4" />
          </button>
        </div>
      </div>

      <!-- Top Quick Card Pills -->
      <div class="mt-8 flex flex-wrap gap-2">
        <button
          v-for="(card, idx) in STACKED_DECK_CARDS"
          :key="card.id"
          type="button"
          class="inline-flex items-center gap-2 rounded-full border px-3.5 py-1.5 text-xs font-medium transition-all duration-200"
          :class="
            activeIndex === idx
              ? 'cinema-gold-btn border-transparent font-semibold'
              : 't-subbox-alt t-border t-body hover:border-emerald-600/35 hover:t-ink'
          "
          @click="goTo(idx)"
        >
          <span class="font-mono text-[10px] opacity-75">0{{ idx + 1 }}</span>
          <span>{{ card.badge.replace(/^\d+\s*·\s*/, '') }}</span>
        </button>
      </div>

      <!-- 3D Liquid Glass Stacked Card Stage -->
      <div
        class="relative mt-8 pb-8 sm:pb-12"
        style="perspective: 1600px"
        @touchstart.passive="onTouchStart"
        @touchend.passive="onTouchEnd"
      >
        <div class="relative min-h-[675px] sm:min-h-[455px] lg:min-h-[395px]">
          <article
            v-for="(card, idx) in STACKED_DECK_CARDS"
            :key="card.id"
            class="liquid-glass-panel absolute inset-x-0 top-0 overflow-hidden rounded-[2rem] p-4 transition-all duration-500 ease-[cubic-bezier(0.22,1,0.36,1)] sm:p-8"
            :class="relOffset(idx) === 0 ? 'cursor-default' : 'cursor-pointer'"
            :style="{ position: 'absolute', ...cardStyle(idx) }"
            @click="relOffset(idx) !== 0 && goTo(idx)"
            @mousemove="relOffset(idx) === 0 && onCardMouseMove($event)"
          >
            <!-- Top liquid refraction specular glow -->
            <div
              v-if="relOffset(idx) === 0"
              class="pointer-events-none absolute inset-0 transition-opacity duration-300"
              :style="{
                background: `radial-gradient(520px circle at ${glareX}% ${glareY}%, rgba(255, 255, 255, 0.22), rgba(21, 128, 61, 0.06) 42%, transparent 72%)`,
              }"
            />
            <div
              class="pointer-events-none absolute inset-x-0 top-0 h-1 bg-gradient-to-r opacity-90"
              :class="accentStyles[card.accent].bar"
            />

            <div
              class="relative grid gap-5 transition-opacity duration-200 lg:grid-cols-12 lg:items-center lg:gap-6"
              :class="relOffset(idx) === 0 ? 'opacity-100' : 'opacity-0 pointer-events-none select-none'"
            >
              <!-- Left Main Copy -->
              <div class="min-w-0 lg:col-span-7">
                <div class="flex flex-wrap items-center gap-2">
                  <span
                    class="rounded-full border px-3 py-1 text-[11px] font-semibold"
                    :class="accentStyles[card.accent].pill"
                  >
                    {{ card.badge }}
                  </span>
                  <span class="t-muted font-mono text-[11px] font-medium">
                    {{ card.codeTag }}
                  </span>
                </div>

                <h3 class="t-ink mt-4 text-xl font-bold leading-snug tracking-tight sm:text-3xl">
                  {{ card.title }}
                </h3>

                <p class="t-body mt-3 text-xs leading-relaxed sm:text-sm">
                  {{ card.subtitle }}
                </p>

                <!-- Command / Spec Strip -->
                <div class="vibe-terminal mt-5 flex items-center gap-2.5 overflow-x-auto rounded-2xl px-4 py-3 font-mono text-[11px]">
                  <Terminal class="h-3.5 w-3.5 shrink-0 text-emerald-400" />
                  <span class="whitespace-nowrap" :class="accentStyles[card.accent].code">
                    {{ card.commandOrSnippet }}
                  </span>
                </div>
              </div>

              <!-- Right Highlights & Live Metric Card -->
              <div class="min-w-0 space-y-3 lg:col-span-5">
                <div class="t-subbox t-border rounded-2xl border p-4">
                  <div class="flex items-center justify-between text-[11px]">
                    <span class="t-muted font-medium">{{ card.metricLabel }}</span>
                    <span class="t-accent-text inline-flex items-center gap-1 font-semibold">
                      <Sparkles class="h-3 w-3" />
                      {{ activeCard.id === card.id ? 'Active Card' : '点击切到前台' }}
                    </span>
                  </div>
                  <div class="t-ink mt-1 font-mono text-lg font-bold sm:text-xl">
                    {{ card.metricValue }}
                  </div>
                </div>

                <div class="t-subbox-alt t-border space-y-2 rounded-2xl border p-4">
                  <div
                    v-for="point in card.highlights"
                    :key="point"
                    class="t-body flex items-start gap-2 text-xs leading-relaxed"
                  >
                    <CheckCircle2 class="t-accent-text mt-0.5 h-3.5 w-3.5 shrink-0" />
                    <span>{{ point }}</span>
                  </div>
                </div>
              </div>
            </div>
          </article>
        </div>

        <div class="t-muted mt-3 flex items-center justify-center gap-2 text-[11px] sm:justify-end">
          <Hand class="h-3.5 w-3.5 text-emerald-500" />
          <span>手机可左右滑动切卡 · 桌面点击下方叠层卡片即可抽换到最前</span>
        </div>
      </div>
    </div>
  </section>
</template>
