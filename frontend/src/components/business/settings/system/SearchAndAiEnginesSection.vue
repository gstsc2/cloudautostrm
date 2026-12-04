<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Bot, Clapperboard, Search } from 'lucide-vue-next'
import TmdbSection from '@/components/business/settings/system/TmdbSection.vue'
import AiConfigSection from '@/components/business/monitor/AiConfigSection.vue'
import ResourceSearchSection from '@/components/business/settings/system/ResourceSearchSection.vue'

type EngineTab = 'tmdb' | 'ai' | 'search'

const route = useRoute()
const router = useRouter()

function resolveSub(): EngineTab {
  const s = String(route.query.sub || route.query.section || '').toLowerCase()
  if (s === 'ai') return 'ai'
  if (s === 'search' || s === 'resource_search') return 'search'
  return 'tmdb'
}

const activeSub = ref<EngineTab>(resolveSub())

watch(
  () => [route.query.sub, route.query.section],
  () => {
    const s = String(route.query.sub || '').toLowerCase()
    if (s === 'tmdb' || s === 'ai' || s === 'search') {
      activeSub.value = s
    } else if (route.query.section === 'ai') {
      activeSub.value = 'ai'
    } else if (route.query.section === 'resource_search') {
      activeSub.value = 'search'
    } else if (route.query.section === 'tmdb') {
      activeSub.value = 'tmdb'
    }
  },
)

function selectSub(tab: EngineTab) {
  activeSub.value = tab
  void router.replace({ path: route.path, query: { ...route.query, section: 'engines', sub: tab } })
}
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">搜索与 AI 引擎</h2>
        <p class="text-xs text-[hsl(var(--muted-foreground))]">
          统一管理 TMDB 元数据刮削、大模型兜底识别/看图识片，以及网盘资源搜索源（聚影 / RE0 / HDHive）
        </p>
      </div>

      <div class="inline-flex flex-wrap items-center gap-1 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.5)] p-1 text-xs">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition cursor-pointer"
          :class="
            activeSub === 'tmdb'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('tmdb')"
        >
          <Clapperboard class="h-3.5 w-3.5" />
          TMDB 元数据
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition cursor-pointer"
          :class="
            activeSub === 'ai'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('ai')"
        >
          <Bot class="h-3.5 w-3.5" />
          AI 识别与大模型
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition cursor-pointer"
          :class="
            activeSub === 'search'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('search')"
        >
          <Search class="h-3.5 w-3.5" />
          资源搜索与 HDHive
        </button>
      </div>
    </div>

    <TmdbSection v-if="activeSub === 'tmdb'" />
    <AiConfigSection v-else-if="activeSub === 'ai'" />
    <ResourceSearchSection v-else />
  </div>
</template>
