<script setup lang="ts">
import { ref, computed } from 'vue'
import {
  BookOpen,
  Search,
  ChevronLeft,
  ChevronRight,
  CheckCircle2,
  Lightbulb,
  AlertTriangle,
  Code2,
  X,
} from 'lucide-vue-next'
import { WIKI_SECTIONS } from '../data/wikiData'
import { useSiteExperience } from '../composables/useSiteExperience'

const { playTick } = useSiteExperience()

const activeSectionId = ref(WIKI_SECTIONS[0].id)
const searchQuery = ref('')

const filteredSections = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  if (!q) return WIKI_SECTIONS
  return WIKI_SECTIONS.filter((sec) => {
    const hay = [
      sec.title,
      sec.group,
      sec.summary,
      ...sec.bullets,
      ...(sec.tableRows?.flatMap((r) => [r.key, r.meaning, r.defaultOrExample, r.note]) ?? []),
      ...(sec.callouts?.flatMap((c) => [c.title, c.body]) ?? []),
    ]
      .join(' ')
      .toLowerCase()
    return hay.includes(q)
  })
})

const currentSection = computed(() => {
  const inFiltered = filteredSections.value.find((s) => s.id === activeSectionId.value)
  return inFiltered ?? filteredSections.value[0] ?? WIKI_SECTIONS[0]
})

const currentIdxInFiltered = computed(() =>
  Math.max(
    0,
    filteredSections.value.findIndex((s) => s.id === currentSection.value.id),
  ),
)

function selectSection(id: string) {
  activeSectionId.value = id
  playTick(580)
}

function stepSection(delta: number) {
  const list = filteredSections.value
  if (list.length === 0) return
  const nextIdx = (currentIdxInFiltered.value + delta + list.length) % list.length
  selectSection(list[nextIdx].id)
}
</script>

<template>
  <section id="wiki" class="relative scroll-mt-20 py-24 lg:py-32">
    <div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
      <!-- Header + Inline Live Wiki Filter -->
      <div class="flex flex-col justify-between gap-6 lg:flex-row lg:items-end">
        <div class="max-w-3xl">
          <div class="t-subbox-alt t-border t-body mb-4 inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-medium uppercase tracking-wider shadow-2xs">
            <BookOpen class="t-accent-text h-3.5 w-3.5" />
            OFFICIAL WIKI · 全功能详细参数与机制说明书
          </div>
          <h2 class="apple-display t-ink text-3xl sm:text-5xl">
            官网详细功能文档（Wiki）<br />
            <span class="apple-gradient-text">每一项开关、路径、规则都讲清楚</span>
          </h2>
          <p class="t-muted mt-3 text-sm leading-relaxed sm:text-base">
            涵盖 <code class="t-accent-text font-mono font-semibold">v2.37.6</code> 全部八大功能域的真实参数口径、<code class="t-accent-text font-mono font-semibold">/dl2/</code> 与 CAS 原理解析、以及网盘回收站与路径配置细则，支持按关键词秒搜定位。
          </p>
        </div>

        <!-- Instant Search Box -->
        <div class="w-full lg:w-80">
          <div class="liquid-glass-panel flex items-center gap-2 rounded-full px-4 py-2.5">
            <Search class="t-muted h-4 w-4 shrink-0" />
            <input
              v-model="searchQuery"
              type="text"
              placeholder="搜索：302 / CAS / 115 / dry_run / NFO..."
              class="t-ink w-full bg-transparent text-xs placeholder:opacity-60 focus:outline-none sm:text-sm"
            />
            <button
              v-if="searchQuery"
              type="button"
              class="t-muted hover:t-ink"
              aria-label="清空搜索"
              @click="searchQuery = ''"
            >
              <X class="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      </div>

      <!-- Mobile Horizontal Chapter Pills -->
      <div class="mt-8 flex gap-2 overflow-x-auto pb-2 lg:hidden">
        <button
          v-for="sec in filteredSections"
          :key="sec.id"
          type="button"
          class="inline-flex shrink-0 items-center gap-1.5 rounded-full border px-3.5 py-1.5 text-xs font-medium transition"
          :class="
            currentSection.id === sec.id
              ? 'cinema-gold-btn border-transparent font-semibold'
              : 't-subbox-alt t-border t-body'
          "
          @click="selectSection(sec.id)"
        >
          <span class="font-mono text-[10px] opacity-75">{{ sec.stepNo }}</span>
          <span>{{ sec.title.split('与')[0].split('（')[0] }}</span>
        </button>
      </div>

      <!-- Main Wiki Layout: Left Glass Rail + Right Liquid Glass Doc Card -->
      <div class="mt-6 grid gap-6 lg:mt-10 lg:grid-cols-12 lg:items-start">
        <!-- Desktop Sidebar -->
        <aside class="liquid-glass-panel hidden rounded-3xl p-4 lg:sticky lg:top-24 lg:col-span-4 lg:block">
          <div class="t-border t-muted mb-3 flex items-center justify-between border-b pb-2.5 text-[11px] font-semibold uppercase tracking-wider">
            <span>文档章节（{{ filteredSections.length }} / {{ WIKI_SECTIONS.length }}）</span>
            <span class="t-accent-text font-mono">v2.37.6</span>
          </div>

          <div v-if="filteredSections.length === 0" class="t-muted py-8 text-center text-xs">
            没有匹配「{{ searchQuery }}」的章节，请换个关键词试试。
          </div>

          <nav aria-label="Wiki 章节目录" class="space-y-1.5">
            <button
              v-for="sec in filteredSections"
              :key="sec.id"
              type="button"
              class="w-full rounded-2xl border px-3.5 py-3 text-left transition-all duration-200"
              :class="
                currentSection.id === sec.id
                  ? 't-badge-accent shadow-sm'
                  : 't-border border-transparent hover:border-emerald-600/25 hover:bg-white/40 dark:hover:bg-white/[0.04]'
              "
              @click="selectSection(sec.id)"
            >
              <div class="flex items-center justify-between text-[10px] font-semibold opacity-80">
                <span>{{ sec.group }}</span>
                <span class="font-mono">{{ sec.stepNo }}</span>
              </div>
              <div class="t-ink mt-1 text-xs font-bold leading-snug">
                {{ sec.title }}
              </div>
            </button>
          </nav>
        </aside>

        <!-- Right Detailed Document Card -->
        <div class="min-w-0 lg:col-span-8">
          <article class="liquid-glass-panel overflow-hidden rounded-3xl p-5 sm:p-8">
            <div class="t-border flex flex-wrap items-center justify-between gap-2 border-b pb-4">
              <div class="flex flex-wrap items-center gap-2">
                <span class="t-badge-accent rounded-full border px-3 py-1 font-mono text-[11px] font-bold">
                  WIKI {{ currentSection.stepNo }}
                </span>
                <span class="t-muted text-xs font-semibold">{{ currentSection.group }}</span>
              </div>

              <div class="flex items-center gap-1.5">
                <button
                  type="button"
                  class="t-subbox-alt t-border t-ink inline-flex h-8 w-8 items-center justify-center rounded-full border transition hover:border-emerald-500/40"
                  aria-label="上一章"
                  @click="stepSection(-1)"
                >
                  <ChevronLeft class="h-4 w-4" />
                </button>
                <span class="t-muted px-1 font-mono text-xs">
                  {{ currentIdxInFiltered + 1 }}/{{ filteredSections.length || 1 }}
                </span>
                <button
                  type="button"
                  class="t-subbox-alt t-border t-ink inline-flex h-8 w-8 items-center justify-center rounded-full border transition hover:border-emerald-500/40"
                  aria-label="下一章"
                  @click="stepSection(1)"
                >
                  <ChevronRight class="h-4 w-4" />
                </button>
              </div>
            </div>

            <h3 class="t-ink mt-5 text-2xl font-bold leading-tight sm:text-3xl">
              {{ currentSection.title }}
            </h3>
            <p class="t-body mt-3 text-sm leading-relaxed sm:text-base">
              {{ currentSection.summary }}
            </p>

            <!-- Core Mechanisms List -->
            <div class="mt-6 space-y-3">
              <div
                v-for="item in currentSection.bullets"
                :key="item"
                class="t-subbox t-border flex items-start gap-3 rounded-2xl border p-4"
              >
                <CheckCircle2 class="t-accent-text mt-0.5 h-4 w-4 shrink-0" />
                <p class="t-body text-xs leading-relaxed sm:text-sm">{{ item }}</p>
              </div>
            </div>

            <!-- Parameter Table -->
            <div v-if="currentSection.tableRows && currentSection.tableRows.length" class="mt-8">
              <div class="t-ink mb-3 text-sm font-bold">{{ currentSection.tableTitle }}</div>
              <div class="t-border overflow-x-auto rounded-2xl border">
                <table class="w-full min-w-[560px] text-left text-xs">
                  <thead class="t-subbox t-ink">
                    <tr>
                      <th v-for="col in currentSection.tableHeaders" :key="col" class="px-4 py-3 font-semibold">
                        {{ col }}
                      </th>
                    </tr>
                  </thead>
                  <tbody class="t-subbox-alt t-border t-body divide-y">
                    <tr v-for="row in currentSection.tableRows" :key="row.key">
                      <td class="t-accent-text px-4 py-3 font-mono font-semibold">{{ row.key }}</td>
                      <td class="t-ink px-4 py-3 font-medium">{{ row.meaning }}</td>
                      <td class="px-4 py-3 font-mono text-[11px]">{{ row.defaultOrExample }}</td>
                      <td class="t-muted px-4 py-3">{{ row.note }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            <!-- Callouts -->
            <div v-if="currentSection.callouts && currentSection.callouts.length" class="mt-6 space-y-3">
              <div
                v-for="callout in currentSection.callouts"
                :key="callout.title"
                class="rounded-2xl border p-4 text-xs leading-relaxed"
                :class="
                  callout.tone === 'warn'
                    ? 'border-amber-500/35 bg-amber-500/10 text-amber-800 dark:text-[#f3d999]'
                    : callout.tone === 'code'
                      ? 'vibe-terminal border-white/10 text-emerald-300'
                      : 't-badge-accent'
                "
              >
                <div class="flex items-center gap-2 font-bold">
                  <AlertTriangle v-if="callout.tone === 'warn'" class="h-4 w-4 shrink-0" />
                  <Code2 v-else-if="callout.tone === 'code'" class="h-4 w-4 shrink-0 text-amber-300" />
                  <Lightbulb v-else class="h-4 w-4 shrink-0" />
                  <span>{{ callout.title }}</span>
                </div>
                <pre
                  v-if="callout.tone === 'code'"
                  class="mt-2 overflow-x-auto font-mono text-[11px] leading-relaxed text-[#f3d999]"
                ><code>{{ callout.body }}</code></pre>
                <p v-else class="mt-1.5">{{ callout.body }}</p>
              </div>
            </div>

            <!-- Chapter Footer Controls -->
            <div class="t-border mt-8 flex items-center justify-between border-t pt-5">
              <button
                type="button"
                class="t-subbox-alt t-border t-ink inline-flex items-center gap-1.5 rounded-full border px-4 py-2 text-xs font-semibold transition hover:border-emerald-500/40"
                @click="stepSection(-1)"
              >
                <ChevronLeft class="h-3.5 w-3.5" />
                上一章
              </button>
              <button
                type="button"
                class="cinema-gold-btn inline-flex items-center gap-1.5 rounded-full px-5 py-2 text-xs font-semibold"
                @click="stepSection(1)"
              >
                下一章
                <ChevronRight class="h-3.5 w-3.5" />
              </button>
            </div>
          </article>
        </div>
      </div>
    </div>
  </section>
</template>
