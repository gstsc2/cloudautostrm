<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Bot, Clapperboard, Search } from 'lucide-vue-next'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import TmdbSection from '@/components/business/settings/system/TmdbSection.vue'
import AiConfigSection from '@/components/business/monitor/AiConfigSection.vue'
import ResourceSearchSection from '@/components/business/settings/system/ResourceSearchSection.vue'

type EngineTab = 'tmdb' | 'ai' | 'search'

const ENGINE_TABS: SettingsSubRailItem[] = [
  { key: 'tmdb', label: 'TMDB 元数据', description: 'API Key、语言与刮削参数', icon: Clapperboard },
  { key: 'ai', label: 'AI 识别与大模型', description: '兜底识别、看图识片与模型', icon: Bot },
  { key: 'search', label: '资源搜索与 HDHive', description: '聚影、RE0、盘搜、TG 与 HDHive', icon: Search },
]

const route = useRoute()
const router = useRouter()

function resolveSub(): EngineTab {
  const s = String(route.query.sub || route.query.section || '').toLowerCase()
  if (s === 'ai') return 'ai'
  if (s === 'search' || s === 'resource_search' || s === 'hdhive') return 'search'
  return 'tmdb'
}

const activeSub = ref<EngineTab>(resolveSub())

watch(
  () => [route.query.sub, route.query.section],
  () => {
    const s = String(route.query.sub || '').toLowerCase()
    if (s === 'tmdb' || s === 'ai' || s === 'search') {
      activeSub.value = s
    } else if (s === 'hdhive') {
      activeSub.value = 'search'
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
  <div class="space-y-5">
    <div>
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">TMDB、搜源与 AI</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        统一管理 TMDB 元数据参数、大模型兜底识别/看图识片，以及网盘资源搜索源（聚影 / RE0 / 盘搜 / TG / HDHive）
      </p>
    </div>

    <SettingsSubRail
      :items="ENGINE_TABS"
      :model-value="activeSub"
      aria-label="TMDB、搜源与 AI 子设置"
      @update:model-value="selectSub($event as EngineTab)"
    >
      <TmdbSection v-if="activeSub === 'tmdb'" />
      <AiConfigSection v-else-if="activeSub === 'ai'" />
      <ResourceSearchSection v-else />
    </SettingsSubRail>
  </div>
</template>
